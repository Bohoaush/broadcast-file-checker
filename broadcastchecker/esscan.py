"""Scanning an MPEG-2 video elementary stream (as copied out of the container by ffmpeg).

The scanner reads headers only - nothing is decoded - and collects what a broadcast
QC needs from the bitstream itself:

- sequence header / extension: size, frame rate, profile & level, chroma format, bit rate
- picture coding extension: frame / field pictures, field order (top field first)
- GOP headers: the GOP time code, closed GOP / broken link flags, GOP length

The GOP time codes are checked for continuity: every GOP must start exactly where
the previous one ended (previous time code + number of frames in the previous GOP).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .timecode import Timecode

# start codes we parse: picture (00), sequence header (B3), extension (B5), GOP (B8)
_START_RE = re.compile(rb"\x00\x00\x01[\x00\xb3\xb5\xb8]")
_NEED = 12  # bytes after the start of a start code needed to parse any of the headers
MAX_DISCONTINUITIES = 200  # discontinuities kept in the result (all are counted)

FRAME_RATES = {1: "24000/1001", 2: "24/1", 3: "25/1", 4: "30000/1001", 5: "30/1", 6: "50/1",
               7: "60000/1001", 8: "60/1"}
ASPECT_RATIOS = {1: "1:1 (square pixels)", 2: "4:3", 3: "16:9", 4: "2.21:1"}
CHROMA_FORMATS = {1: "4:2:0", 2: "4:2:2", 3: "4:4:4"}
PROFILES = {1: "High", 2: "Spatially scalable", 3: "SNR scalable", 4: "Main", 5: "Simple"}
LEVELS = {4: "High", 6: "High 1440", 8: "Main", 10: "Low"}
ESCAPE_PROFILE_LEVELS = {0x82: "4:2:2@High", 0x85: "4:2:2@Main", 0x8A: "Multi-view@High",
                         0x8B: "Multi-view@High 1440", 0x8D: "Multi-view@Main", 0x8E: "Multi-view@Low"}


def profile_level_name(pli: int) -> str:
    if pli & 0x80:
        return ESCAPE_PROFILE_LEVELS.get(pli, f"escape 0x{pli:02x}")
    return f"{PROFILES.get((pli >> 4) & 7, '?')}@{LEVELS.get(pli & 0xF, '?')}"


@dataclass
class GopTimecodeError:
    frame: int  # frame number (stream order) where the GOP starts
    expected: str
    found: str


@dataclass
class EsScanResult:
    bytes: int = 0
    frames: int = 0
    field_pictures: int = 0
    sequence_headers: int = 0
    # from the first sequence header / extension
    width: int = 0
    height: int = 0
    aspect_ratio_code: int = 0
    frame_rate_code: int = 0
    bit_rate: int = 0  # declared, bit/s
    profile_level: int = 0
    progressive_sequence: Optional[bool] = None
    chroma_format: int = 0
    sequence_changes: list[str] = field(default_factory=list)
    # pictures
    picture_types: dict[str, int] = field(default_factory=dict)
    top_field_first: int = 0  # interlaced frame pictures coded top field first
    bottom_field_first: int = 0
    progressive_frames: int = 0
    repeat_first_field: int = 0
    # GOPs
    gops: int = 0
    closed_gops: int = 0
    broken_links: int = 0
    gop_lengths: dict[int, int] = field(default_factory=dict)  # length -> count
    first_timecode: str = ""
    last_timecode: str = ""
    drop_frame: Optional[bool] = None
    timecode_discontinuities: int = 0
    discontinuities: list[GopTimecodeError] = field(default_factory=list)
    gops_without_timecode: int = 0  # GOP headers whose time code is 00:00:00:00 after a non-zero start

    @property
    def frame_rate(self) -> str:
        return FRAME_RATES.get(self.frame_rate_code, "")

    @property
    def profile_level_name(self) -> str:
        return profile_level_name(self.profile_level) if self.profile_level else ""

    @property
    def chroma_name(self) -> str:
        return CHROMA_FORMATS.get(self.chroma_format, "")

    @property
    def aspect_name(self) -> str:
        return ASPECT_RATIOS.get(self.aspect_ratio_code, "")

    @property
    def field_order(self) -> str:
        """'tff', 'bff', 'progressive', 'mixed' or '' (no pictures)."""
        kinds = [(self.top_field_first, "tff"), (self.bottom_field_first, "bff"),
                 (self.progressive_frames, "progressive")]
        present = [k for n, k in kinds if n]
        if not present:
            return ""
        return present[0] if len(present) == 1 else "mixed"

    @property
    def gop_length(self) -> int:
        """The most common GOP length (frames)."""
        if not self.gop_lengths:
            return 0
        return max(self.gop_lengths.items(), key=lambda kv: kv[1])[0]

    def to_dict(self) -> dict:
        return {
            "bytes": self.bytes, "frames": self.frames, "width": self.width, "height": self.height,
            "aspect_ratio": self.aspect_name, "frame_rate": self.frame_rate,
            "declared_bit_rate": self.bit_rate, "profile_level": self.profile_level_name,
            "chroma_format": self.chroma_name, "progressive_sequence": self.progressive_sequence,
            "field_order": self.field_order, "picture_types": self.picture_types,
            "field_pictures": self.field_pictures, "repeat_first_field": self.repeat_first_field,
            "gops": self.gops, "closed_gops": self.closed_gops, "broken_links": self.broken_links,
            "gop_length": self.gop_length, "gop_lengths": {str(k): v for k, v in sorted(self.gop_lengths.items())},
            "first_timecode": self.first_timecode, "last_timecode": self.last_timecode,
            "drop_frame": self.drop_frame, "timecode_discontinuities": self.timecode_discontinuities,
            "discontinuities": [{"frame": d.frame, "expected": d.expected, "found": d.found}
                                for d in self.discontinuities],
            "sequence_changes": self.sequence_changes,
        }


class Mpeg2Scanner:
    """Feed the elementary stream in chunks of any size, then call :meth:`finish`."""

    def __init__(self) -> None:
        self.result = EsScanResult()
        self._tail = b""
        self._pending_picture = False  # picture header seen, its coding extension not yet
        self._half_frames = 0  # field pictures waiting for their pair
        self._gop_start_frame: Optional[int] = None
        self._gop_tc: Optional[tuple[int, int, int, int, int]] = None  # (drop, h, m, s, f) of the open GOP
        self._tc: Optional[Timecode] = None
        self._seq_sig: Optional[tuple] = None
        self._seq_base = (0, 0, 0, 0, 0)  # fields of the last sequence header
        self._tc_origin = (0, 0)  # (time code frame number, stream frame number) continuity is measured from

    # ---- input ---------------------------------------------------------------------------------

    def feed(self, data: bytes) -> None:
        self.result.bytes += len(data)
        buf = self._tail + data if self._tail else data
        limit = len(buf) - _NEED
        pos = 0
        for m in _START_RE.finditer(buf):
            s = m.start()
            if s > limit:
                break
            self._header(buf[s + 3], buf, s + 4)
            pos = s + 4
        self._tail = buf[max(pos, len(buf) - _NEED - 3):]

    def finish(self) -> EsScanResult:
        buf = self._tail + b"\x00" * _NEED  # pad so headers at the very end can be parsed
        end = len(self._tail)
        for m in _START_RE.finditer(buf):
            if m.start() + 4 > end:
                break
            self._header(buf[m.start() + 3], buf, m.start() + 4)
        self._tail = b""
        self._flush_picture()
        self._close_gop()
        return self.result

    # ---- headers -------------------------------------------------------------------------------

    def _header(self, code: int, b: bytes, i: int) -> None:
        if code == 0x00:
            self._picture(b, i)
        elif code == 0xB3:
            self._flush_picture()
            self._sequence(b, i)
        elif code == 0xB5:
            ext = b[i] >> 4
            if ext == 1:
                self._sequence_ext(b, i)
            elif ext == 8:
                self._picture_ext(b, i)
        elif code == 0xB8:
            self._flush_picture()
            self._gop(b, i)

    def _sequence(self, b: bytes, i: int) -> None:
        r = self.result
        r.sequence_headers += 1
        w = (b[i] << 4) | (b[i + 1] >> 4)
        h = ((b[i + 1] & 0xF) << 8) | b[i + 2]
        ar, frc = b[i + 3] >> 4, b[i + 3] & 0xF
        br = (b[i + 4] << 10) | (b[i + 5] << 2) | (b[i + 6] >> 6)
        if r.sequence_headers == 1:
            r.width, r.height, r.aspect_ratio_code, r.frame_rate_code, r.bit_rate = w, h, ar, frc, br * 400
        self._seq_base = (w, h, ar, frc, br)

    def _sequence_ext(self, b: bytes, i: int) -> None:
        r = self.result
        pli = ((b[i] & 0xF) << 4) | (b[i + 1] >> 4)
        prog = bool((b[i + 1] >> 3) & 1)
        chroma = (b[i + 1] >> 1) & 3
        h_ext = ((b[i + 1] & 1) << 1) | (b[i + 2] >> 7)
        v_ext = (b[i + 2] >> 5) & 3
        br_ext = ((b[i + 2] & 0x1F) << 7) | (b[i + 3] >> 1)
        w, h, ar, frc, br = self._seq_base
        w |= h_ext << 12
        h |= v_ext << 12
        bit_rate = ((br_ext << 18) | br) * 400
        sig = (w, h, ar, frc, bit_rate, pli, prog, chroma)
        if self._seq_sig is None:
            self._seq_sig = sig
            r.width, r.height, r.bit_rate = w, h, bit_rate
            r.profile_level, r.progressive_sequence, r.chroma_format = pli, prog, chroma
        elif sig != self._seq_sig and len(r.sequence_changes) < 20:
            r.sequence_changes.append(
                f"frame {r.frames}: {w}x{h}, {FRAME_RATES.get(frc, '?')} fps, {profile_level_name(pli)}, "
                f"{CHROMA_FORMATS.get(chroma, '?')}, {bit_rate / 1e6:g} Mb/s")
            self._seq_sig = sig

    def _picture(self, b: bytes, i: int) -> None:
        self._flush_picture()
        pct = (b[i + 1] >> 3) & 7
        name = {1: "I", 2: "P", 3: "B", 4: "D"}.get(pct, "?")
        self.result.picture_types[name] = self.result.picture_types.get(name, 0) + 1
        self._pending_picture = True

    def _picture_ext(self, b: bytes, i: int) -> None:
        if not self._pending_picture:
            return
        self._pending_picture = False
        r = self.result
        structure = b[i + 2] & 3
        tff = b[i + 3] >> 7
        rff = (b[i + 3] >> 1) & 1
        progressive = b[i + 4] >> 7
        if structure != 3:  # field picture: two of them make a frame
            r.field_pictures += 1
            self._half_frames += 1
            if self._half_frames == 2:
                self._half_frames = 0
                r.frames += 1
            return
        r.frames += 1
        if rff:
            r.repeat_first_field += 1
        if progressive:
            r.progressive_frames += 1
        elif tff:
            r.top_field_first += 1
        else:
            r.bottom_field_first += 1

    def _flush_picture(self) -> None:
        """A picture header without a coding extension (MPEG-1) is one frame."""
        if self._pending_picture:
            self._pending_picture = False
            self.result.frames += 1
            self.result.progressive_frames += 1

    def _gop(self, b: bytes, i: int) -> None:
        self._close_gop()
        r = self.result
        b0, b1, b2, b3 = b[i], b[i + 1], b[i + 2], b[i + 3]
        drop = b0 >> 7
        hh = (b0 >> 2) & 0x1F
        mm = ((b0 & 3) << 4) | (b1 >> 4)
        ss = ((b1 & 7) << 3) | (b2 >> 5)
        ff = ((b2 & 0x1F) << 1) | (b3 >> 7)
        closed = (b3 >> 6) & 1
        broken = (b3 >> 5) & 1
        r.gops += 1
        r.closed_gops += closed
        r.broken_links += broken
        self._gop_start_frame = r.frames
        self._gop_tc = (drop, hh, mm, ss, ff)
        tc_str = _tc_str(self._gop_tc)
        if not r.first_timecode:
            r.first_timecode = tc_str
            r.drop_frame = bool(drop)
        r.last_timecode = tc_str
        if self._tc is None and r.frame_rate:
            try:
                self._tc = Timecode(tc_str, r.frame_rate)
                self._tc_origin = (self._tc.start_frames, r.frames)
            except ValueError:
                self._tc = None
            return
        if self._tc is None:
            return
        try:
            found = Timecode(tc_str, r.frame_rate).start_frames
        except ValueError:
            found = -1
        origin_tc, origin_frame = self._tc_origin
        day = self._tc.nominal * 86400 if not self._tc.drop else _drop_day(self._tc)
        expected = (origin_tc + (r.frames - origin_frame)) % day
        if found != expected:
            r.timecode_discontinuities += 1
            if found == 0 and origin_tc != 0:
                r.gops_without_timecode += 1
            if len(r.discontinuities) < MAX_DISCONTINUITIES:
                r.discontinuities.append(GopTimecodeError(r.frames, self._tc._from_frames(expected), tc_str))
            # continue checking from the new time code
            self._tc_origin = (found if found >= 0 else expected, r.frames)

    def _close_gop(self) -> None:
        if self._gop_start_frame is None:
            return
        n = self.result.frames - self._gop_start_frame
        if n > 0:
            self.result.gop_lengths[n] = self.result.gop_lengths.get(n, 0) + 1
        self._gop_start_frame = None


def _tc_str(tc: tuple[int, int, int, int, int]) -> str:
    drop, hh, mm, ss, ff = tc
    return f"{hh:02d}:{mm:02d}:{ss:02d}{';' if drop else ':'}{ff:02d}"


def _drop_day(tc: Timecode) -> int:
    d = 2 * (tc.nominal // 30)
    return 144 * (tc.nominal * 600 - d * 9)  # 144 ten-minute blocks per day
