"""Judging a measured file against a format profile."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Optional

from .analysis import peak_events
from .esscan import EsScanResult
from .probe import MediaInfo, StreamInfo
from .processing import FileJob, Settings
from .profiles import Profile
from .timecode import make_timecode

PASS, WARN, FAIL, INFO, SKIP = "pass", "warn", "fail", "info", "skip"
CATEGORIES = ["container", "video", "audio", "timecode", "loudness"]
_MPEG2_LEVELS = {2: "High", 4: "High", 5: "Main", 6: "High 1440", 8: "Main", 10: "Low"}
_FIELD_ORDER = {"tt": "tff", "bb": "bff", "progressive": "progressive", "tb": "tff", "bt": "bff"}
_SCAN_NAMES = {"tff": "interlaced, top field first", "bff": "interlaced, bottom field first",
               "progressive": "progressive", "mixed": "mixed"}


@dataclass
class CheckItem:
    category: str
    name: str
    status: str
    expected: str = ""
    actual: str = ""
    detail: str = ""


@dataclass
class FormatReport:
    profile_id: str
    profile_name: str
    items: list[CheckItem] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        st = {i.status for i in self.items}
        return FAIL if FAIL in st else WARN if WARN in st else PASS

    def problems(self) -> list[CheckItem]:
        return [i for i in self.items if i.status in (FAIL, WARN)]

    def summary(self) -> str:
        probs = self.problems()
        if not probs:
            return "All checks passed"
        fails = [i for i in probs if i.status == FAIL]
        first = (fails or probs)[:3]
        text = "; ".join(f"{i.name}: {i.actual}" if i.actual else i.name for i in first)
        more = len(probs) - len(first)
        return text + (f" (+{more} more)" if more > 0 else "")

    def to_dict(self) -> dict:
        return {"profile": self.profile_id, "profile_name": self.profile_name, "verdict": self.verdict,
                "summary": self.summary(), "items": [asdict(i) for i in self.items]}


def _eq(a: str, b: str) -> bool:
    return a.strip().lower().replace(" ", "") == b.strip().lower().replace(" ", "")


def _frac(rate: str) -> Optional[Fraction]:
    try:
        f = Fraction(rate)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def fmt_rate(rate: str) -> str:
    f = _frac(rate)
    if f is None:
        return rate or "–"
    v = float(f)
    return (f"{v:.3f}".rstrip("0").rstrip(".")) + " fps"


def fmt_bps(v: float) -> str:
    if v >= 10e6:
        return f"{v / 1e6:.2f}".rstrip("0").rstrip(".") + " Mb/s"
    return f"{v / 1e3:.0f} kb/s"


def _pos(seconds: float) -> str:
    h, rem = divmod(max(0.0, seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:06.3f}"


def evaluate(job: FileJob, profile: Profile, settings: Optional[Settings] = None) -> FormatReport:
    """Check *job* (probed and measured by ``check.run_check``) against *profile*."""
    settings = settings or profile.settings()
    rep = FormatReport(profile.id, profile.name)
    info = job.info
    if info is None:
        rep.items.append(CheckItem("container", "Readable", FAIL, "a media file", job.error or "not analysed"))
        return rep
    scan: Optional[EsScanResult] = getattr(job, "video_scan", None)
    _container(rep, info, profile)
    _video(rep, info, scan, profile)
    _audio(rep, info, profile)
    _timecode(rep, info, scan, profile)
    _loudness(rep, job, profile, settings)
    return rep


# ---- container -----------------------------------------------------------------------------------

def operational_pattern(ul: str) -> str:
    """Name of an MXF operational pattern UL as printed by ffprobe (060e2b34.04010101.0d010201.01010900)."""
    parts = ul.lower().split(".")
    if len(parts) != 4 or parts[2] != "0d010201" or len(parts[3]) < 4:
        return ul
    item, package = parts[3][:2], parts[3][2:4]
    if item == "10":
        return "OP-Atom"
    try:
        return f"OP{int(item, 16)}{'abc'[int(package, 16) - 1]}"
    except (ValueError, IndexError):
        return ul


def _container(rep: FormatReport, info: MediaInfo, profile: Profile) -> None:
    c = profile.container
    add = rep.items.append
    if c.extensions:
        ext = Path(info.path).suffix.lower()
        ok = ext in [e.lower() if e.startswith(".") else "." + e.lower() for e in c.extensions]
        add(CheckItem("container", "File extension", PASS if ok else FAIL, " / ".join(c.extensions), ext or "none"))
    if c.format:
        names = info.format_name.split(",")
        ok = any(_eq(n, c.format) for n in names)
        add(CheckItem("container", "Container", PASS if ok else FAIL, c.format,
                      info.format_long_name or info.format_name))
    if c.operational_pattern:
        ul = info.format_tags.get("operational_pattern_ul", "")
        op = operational_pattern(ul) if ul else ""
        add(CheckItem("container", "Operational pattern", PASS if op and _eq(op, c.operational_pattern) else FAIL,
                      c.operational_pattern, op or "not signalled"))


# ---- video ---------------------------------------------------------------------------------------

def _video(rep: FormatReport, info: MediaInfo, scan: Optional[EsScanResult], profile: Profile) -> None:
    spec = profile.video
    add = rep.items.append
    if spec is None:
        return
    streams = [s for s in info.video_streams if not s.disposition.get("attached_pic")]
    if spec.streams is not None:
        add(CheckItem("video", "Video streams", PASS if len(streams) == spec.streams else FAIL,
                      str(spec.streams), str(len(streams))))
    if not streams:
        if spec.required and spec.streams is None:
            add(CheckItem("video", "Video stream", FAIL, "present", "none"))
        return
    v = streams[0]

    def check(name: str, expected, actual: str, ok: bool, detail: str = "") -> None:
        if expected is None:
            return
        add(CheckItem("video", name, PASS if ok else FAIL, str(expected), actual or "–", detail))

    check("Codec", spec.codec, v.codec_name, bool(spec.codec) and _eq(v.codec_name, spec.codec or ""))
    prof, level = v.profile, _MPEG2_LEVELS.get(v.level, str(v.level) if v.level else "")
    if scan is not None and scan.profile_level:
        prof, _, level = scan.profile_level_name.partition("@")
    if v.codec_name != "mpeg2video" and v.level:
        level = str(v.level)
    check("Profile", spec.profile, prof, _eq(prof, spec.profile or ""))
    check("Level", spec.level, level, _eq(level, spec.level or ""))
    if spec.width is not None or spec.height is not None:
        exp = f"{spec.width or '*'}×{spec.height or '*'}"
        ok = (spec.width is None or v.width == spec.width) and (spec.height is None or v.height == spec.height)
        check("Frame size", exp, f"{v.width}×{v.height}", ok)
    if spec.frame_rate:
        actual = v.frame_rate or v.r_frame_rate
        check("Frame rate", fmt_rate(spec.frame_rate), fmt_rate(actual),
              _frac(actual) is not None and _frac(actual) == _frac(spec.frame_rate))
    if spec.field_order:
        if scan is not None and scan.field_order:
            order, src = scan.field_order, "picture headers"
        else:
            order, src = _FIELD_ORDER.get(v.field_order, ""), "container"
        check("Scan / field order", _SCAN_NAMES.get(spec.field_order, spec.field_order),
              _SCAN_NAMES.get(order, order or "unknown"), order == spec.field_order,
              f"from the {src}" if order else "")
    check("Pixel format", spec.pix_fmt, v.pix_fmt, _eq(v.pix_fmt, spec.pix_fmt or ""))
    if spec.display_aspect_ratio:
        dar = v.display_aspect_ratio if v.display_aspect_ratio not in ("", "0:1", "N/A") else \
            (scan.aspect_name if scan else "")
        check("Display aspect ratio", spec.display_aspect_ratio, dar, _eq(dar, spec.display_aspect_ratio))
    if spec.bit_rate:
        tol = spec.bit_rate * spec.bit_rate_tolerance
        nominal = (scan.bit_rate if scan and scan.bit_rate else 0) or v.bit_rate
        if nominal:
            check("Nominal bit rate", fmt_bps(spec.bit_rate), fmt_bps(nominal), abs(nominal - spec.bit_rate) <= tol,
                  "from the sequence header" if scan and scan.bit_rate else "from the container")
        else:
            add(CheckItem("video", "Nominal bit rate", WARN, fmt_bps(spec.bit_rate), "not signalled"))
        dur = info.duration or 0
        if scan is not None and scan.bytes and dur > 0:
            avg = scan.bytes * 8 / dur
            add(CheckItem("video", "Average bit rate", PASS if avg <= spec.bit_rate + tol else FAIL,
                          f"≤ {fmt_bps(spec.bit_rate + tol)}", fmt_bps(avg), "measured over the whole stream"))
    if scan is None:
        if v.codec_name in ("mpeg2video", "mpeg1video"):
            add(CheckItem("video", "Bitstream", WARN, "scanned", "not scanned"))
        return
    if scan.sequence_changes:
        add(CheckItem("video", "Sequence parameters", FAIL, "constant",
                      f"{len(scan.sequence_changes)} change(s)", "; ".join(scan.sequence_changes[:5])))
    gop = scan.gop_length
    gop_text = f"{gop} frames" if gop else "–"
    if scan.gops:
        gop_text += f" ({scan.gops} GOPs, {scan.closed_gops} closed)"
    if spec.max_gop_length is not None:
        longest = max(scan.gop_lengths) if scan.gop_lengths else 0
        add(CheckItem("video", "GOP length", PASS if longest <= spec.max_gop_length else FAIL,
                      f"≤ {spec.max_gop_length} frames", gop_text))
    else:
        add(CheckItem("video", "GOP structure", INFO, "", gop_text,
                      ", ".join(f"{k}: {v}" for k, v in sorted(scan.picture_types.items()))))
    fps = _frac(v.frame_rate or scan.frame_rate)
    if fps and info.duration:
        expected = round(info.duration * fps)
        diff = scan.frames - expected
        add(CheckItem("video", "Frame count", PASS if abs(diff) <= 1 else WARN, str(expected), str(scan.frames),
                      "" if abs(diff) <= 1 else f"{diff:+d} frames against the container duration"))


# ---- audio ---------------------------------------------------------------------------------------

def _track_bits(st: StreamInfo) -> int:
    return st.bits_per_raw_sample or st.bits_per_sample


def _track_rate(st: StreamInfo) -> int:
    if st.bit_rate:
        return st.bit_rate
    if st.codec_name.startswith("pcm_") and _track_bits(st):
        return st.sample_rate * _track_bits(st) * max(1, st.channels)
    return 0


def _audio(rep: FormatReport, info: MediaInfo, profile: Profile) -> None:
    spec = profile.audio
    add = rep.items.append
    tracks = info.audio_streams
    if spec.tracks is not None:
        add(CheckItem("audio", "Audio tracks", PASS if len(tracks) == spec.tracks else FAIL,
                      str(spec.tracks), str(len(tracks))))
    if not tracks:
        return

    def per_track(name: str, expected, value, fmt=str) -> None:
        if expected is None:
            return
        bad = [(st, value(st)) for st in tracks if value(st) != expected]
        if not bad:
            add(CheckItem("audio", name, PASS, fmt(expected), f"{fmt(expected)} (all {len(tracks)} tracks)"
                          if len(tracks) > 1 else fmt(expected)))
            return
        groups: dict = {}
        for st, val in bad:
            groups.setdefault(val, []).append(f"A{st.type_index + 1}")
        actual = "; ".join(f"{', '.join(ts)}: {fmt(val) if val else 'unknown'}" for val, ts in groups.items())
        add(CheckItem("audio", name, FAIL, fmt(expected), actual))

    per_track("Codec", spec.codec, lambda st: st.codec_name)
    per_track("Channels per track", spec.channels, lambda st: st.channels)
    per_track("Sample rate", spec.sample_rate, lambda st: st.sample_rate, lambda v: f"{v / 1000:g} kHz")
    per_track("Bit depth", spec.bit_depth, _track_bits, lambda v: f"{v} bit")
    per_track("Bit rate per track", spec.bit_rate, _track_rate, lambda v: fmt_bps(v))


# ---- timecode ------------------------------------------------------------------------------------

def _timecode(rep: FormatReport, info: MediaInfo, scan: Optional[EsScanResult], profile: Profile) -> None:
    spec = profile.timecode
    add = rep.items.append
    tc = info.timecode
    if spec.required or tc:
        add(CheckItem("timecode", "Start time code", PASS if tc else (FAIL if spec.required else INFO),
                      spec.start or "present", tc or "none"))
    if tc and spec.start:
        add(CheckItem("timecode", "Start value", PASS if tc.replace(";", ":") == spec.start.replace(";", ":") else FAIL,
                      spec.start, tc))
    if tc and spec.drop_frame is not None:
        drop = ";" in tc or "." in tc[-3:]
        add(CheckItem("timecode", "Drop frame", PASS if drop == spec.drop_frame else FAIL,
                      "drop frame" if spec.drop_frame else "non-drop frame", "drop frame" if drop else "non-drop frame"))
    if scan is None:
        if spec.continuous:
            v = info.main_video
            why = ("only MPEG-2 GOP time codes can be verified" if v is not None else "no video stream")
            add(CheckItem("timecode", "Continuity", SKIP, "continuous", "not verified", why))
        return
    if not scan.gops:
        if spec.continuous:
            add(CheckItem("timecode", "Continuity", FAIL, "continuous", "no GOP headers"))
        return
    if tc and scan.first_timecode and scan.first_timecode.replace(";", ":") != tc.replace(";", ":"):
        add(CheckItem("timecode", "Container vs. bitstream", WARN, tc, scan.first_timecode,
                      "the first GOP time code differs from the container start time code"))
    span = f"{scan.first_timecode} – {scan.last_timecode}"
    if scan.timecode_discontinuities == 0:
        add(CheckItem("timecode", "Continuity", PASS if spec.continuous else INFO, "continuous",
                      f"continuous ({span})"))
        return
    fps = _frac(scan.frame_rate or info.frame_rate) or Fraction(25)
    stuck = scan.gops > 2 and scan.timecode_discontinuities >= scan.gops - 1
    if stuck:
        actual = f"GOP time code does not run (stays at {scan.first_timecode})" \
            if scan.first_timecode == scan.last_timecode else "GOP time code jumps at every GOP"
    else:
        actual = f"{scan.timecode_discontinuities} jump(s)"
    shown = scan.discontinuities[:10]
    ctc = make_timecode(tc, info.frame_rate) if tc else None
    detail = "; ".join(
        f"at {_pos(d.frame / fps)}" + (f" (TC {ctc.at(d.frame / fps)})" if ctc else "")
        + f": expected {d.expected}, found {d.found}" for d in shown)
    if scan.timecode_discontinuities > len(shown):
        detail += f"; … {scan.timecode_discontinuities - len(shown)} more"
    add(CheckItem("timecode", "Continuity", FAIL if spec.continuous else WARN, "continuous", actual, detail))


# ---- loudness ------------------------------------------------------------------------------------

def _loudness(rep: FormatReport, job: FileJob, profile: Profile, settings: Settings) -> None:
    spec = profile.loudness
    add = rep.items.append
    if not spec.enabled:
        return
    if not job.programs:
        add(CheckItem("loudness", "Audio programmes", FAIL, "at least one audible", "no audio"))
        return
    audible = [p for p in job.programs if p.key in job.before and not job.before[p.key].is_silent]
    silent = [p.label for p in job.programs if p.key in job.before and job.before[p.key].is_silent]
    if not audible:
        add(CheckItem("loudness", "Audio programmes", FAIL, "at least one audible", "all silent"))
        return
    for p in audible:
        r = job.before[p.key]
        off = r.integrated - settings.target_lufs
        add(CheckItem("loudness", f"{p.label} integrated loudness", PASS if settings.loudness_ok(r) else FAIL,
                      f"{settings.target_lufs:.1f} ±{settings.tolerance_lu:g} LUFS", f"{r.integrated:.1f} LUFS",
                      "" if settings.loudness_ok(r) else f"{off:+.1f} LU off target"))
        events = peak_events(r, settings.true_peak)
        tp_ok = settings.peak_ok(r)
        detail = ""
        if events:
            detail = f"{len(events)} passage{'s' if len(events) != 1 else ''} above the ceiling"
        add(CheckItem("loudness", f"{p.label} true peak", PASS if tp_ok else FAIL,
                      f"≤ {settings.true_peak:.1f} dBTP", f"{r.true_peak:.1f} dBTP" if math.isfinite(r.true_peak)
                      else "-inf", detail))
        if spec.max_lra is not None and math.isfinite(r.lra):
            add(CheckItem("loudness", f"{p.label} loudness range", PASS if r.lra <= spec.max_lra else FAIL,
                          f"≤ {spec.max_lra:g} LU", f"{r.lra:.1f} LU"))
    if silent:
        add(CheckItem("loudness", "Silent programmes", INFO, "", ", ".join(silent), "ignored for conformance"))
