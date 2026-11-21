"""Exporting into a target format (a format profile) instead of the source's own format.

:func:`plan_output` works out how a source file becomes a file of the target profile:

- **Video** is stream-copied when it already meets the profile's video requirements;
  otherwise it is converted (scan / field order, frame rate, size with letter- or
  pillarboxing, pixel format, aspect ratio) and encoded. MPEG-2 4:2:2 targets get
  XDCAM HD422 encoder settings (long GOP 12, CBR, interlaced DCT / motion for 1080i).
  Interlacing uses LGPL filters only (separatefields + select + weave), so it works
  with the bundled LGPL FFmpeg.
- **Audio** programmes are laid out on the profile's tracks in order: a stereo pair on
  two mono tracks for XDCAM, a 5.1 programme on six. Remaining tracks are filled
  with digital silence. Loudness processing is applied on the way.
- **Container** and file name extension follow the profile; the time code is carried over.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Optional

from .ffmpeg import FFmpegError, has_encoder
from .probe import MediaInfo, StreamInfo
from .profiles import Profile, VideoSpec
from .programs import Program, Source

VIDEO_ENCODERS = {"h264": "libx264", "hevc": "libx265", "prores": "prores_ks", "vp9": "libvpx-vp9"}
EXT_FOR_FORMAT = {"mxf": ".mxf", "mov": ".mov", "mp4": ".mp4", "matroska": ".mkv", "wav": ".wav",
                  "mpegts": ".ts", "avi": ".avi", "flac": ".flac", "w64": ".w64"}
XDCAM_VBV = {True: 17825792, False: 9781248}  # VBV buffer: 4:2:2@HL, MP@HL
_INTERLACED = {"tt": "tff", "bb": "bff", "tb": "tff", "bt": "bff"}


@dataclass
class Track:
    """One output audio track: some channels of one programme, or silence."""
    programme: Optional[int]  # programme key, None = silence
    channels: list[int]  # channel indices within the programme (empty for silence)
    width: int  # channels of the track


@dataclass
class OutputPlan:
    profile: Profile
    extension: str
    sample_rate: int
    audio_args: list[str]
    tracks: list[Track]
    video_index: Optional[int] = None  # source stream index of the video to map
    video_copy: bool = True
    video_filter: str = ""
    video_args: list[str] = field(default_factory=list)
    timecode: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def placed(self) -> list[int]:
        """Keys of the programmes that are written (in track order)."""
        out: list[int] = []
        for t in self.tracks:
            if t.programme is not None and t.programme not in out:
                out.append(t.programme)
        return out

    def output_programs(self, programs: list[Program]) -> list[Program]:
        """The programmes as they lie on the output tracks (same keys), for measuring the output."""
        out = []
        for p in programs:
            idx = [i for i, t in enumerate(self.tracks) if t.programme == p.key]
            if not idx:
                continue
            if len(idx) == 1:
                t = self.tracks[idx[0]]
                ch = None if t.channels == list(range(p.channels)) and t.width == p.channels else \
                    list(range(len(t.channels)))
                sources = [Source(idx[0], ch)]
            else:
                sources = [Source(i, None) for i in idx]
            out.append(Program(p.key, p.label, sources, p.channels, self.sample_rate))
        return out

    def describe(self) -> str:
        v = "video copied" if self.video_copy else "video converted"
        return f"{self.profile.name}: {v}, {len(self.tracks)} audio track(s) at {self.sample_rate / 1000:g} kHz"


def is_format_profile(p: Profile) -> bool:
    """Does the profile say anything about the format (or only about loudness)?"""
    c, a = p.container, p.audio
    return bool(c.format or c.extensions or p.video is not None or a.codec or a.tracks)


def _frac(rate: str) -> Optional[Fraction]:
    try:
        f = Fraction(rate)
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def _ratio(s: str) -> Optional[Fraction]:
    try:
        a, b = s.replace("/", ":").split(":")
        f = Fraction(int(a), int(b))
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _rate_str(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def video_matches(info: MediaInfo, profile: Profile, scan=None) -> bool:
    """Does the source video already meet the profile (so it can be stream-copied)?"""
    from .formatcheck import FAIL, FormatReport, _video
    if profile.video is None:
        return True
    rep = FormatReport(profile.id, profile.name)
    _video(rep, info, scan, profile)
    return not any(i.status == FAIL for i in rep.items)


def _output_order(v: StreamInfo, spec: VideoSpec, scan) -> tuple[str, str]:
    src = (scan.field_order if scan is not None and scan.field_order in ("tff", "bff", "progressive") else
           _INTERLACED.get(v.field_order, "progressive"))
    return src, (spec.field_order or src)


def video_filter(v: StreamInfo, spec: VideoSpec, scan=None) -> tuple[str, list[str]]:
    """Filter chain converting the source video to the profile's raster, rate and scan."""
    notes: list[str] = []
    src_order, tgt_order = _output_order(v, spec, scan)
    src_i, tgt_i = src_order in ("tff", "bff"), tgt_order in ("tff", "bff")
    src_rate = _frac(v.frame_rate or v.r_frame_rate) or Fraction(25)
    tgt_rate = _frac(spec.frame_rate or "") or src_rate
    W, H = spec.width or v.width, spec.height or v.height
    same_size, same_rate = (W, H) == (v.width, v.height), src_rate == tgt_rate
    f: list[str] = []
    if src_i and tgt_i and same_size and same_rate:
        if src_order != tgt_order:
            f.append(f"fieldorder={tgt_order}")
    else:
        prog_rate = src_rate
        if src_i:
            if tgt_i or tgt_rate > src_rate:
                f.append("bwdif=mode=send_field")  # keep the motion of each field
                prog_rate = src_rate * 2
            else:
                f.append("bwdif=mode=send_frame")
        if not same_size:
            f += _scale(v, W, H, spec)
        if tgt_i:
            if prog_rate != tgt_rate * 2:
                f.append(f"fps={_rate_str(tgt_rate * 2)}")
            # interlace: from consecutive progressive frames take the top, then the bottom field
            keep = "not(mod(n\\,4))+not(mod(n+1\\,4))" if tgt_order == "tff" else "not(mod(n+3\\,4))+not(mod(n+2\\,4))"
            f += ["separatefields", f"select='{keep}'",
                  f"weave=first_field={'top' if tgt_order == 'tff' else 'bottom'}", f"fps={_rate_str(tgt_rate)}"]
        elif prog_rate != tgt_rate:
            f.append(f"fps={_rate_str(tgt_rate)}")
        motion_src, motion_tgt = src_rate * (2 if src_i else 1), tgt_rate * (2 if tgt_i else 1)
        if motion_src != motion_tgt:
            notes.append(f"motion rate converted from {float(motion_src):g} to {float(motion_tgt):g} "
                         f"{'fields' if tgt_i else 'frames'}/s")
        if src_i != tgt_i:
            notes.append("interlaced video made progressive" if src_i else
                         f"progressive video interlaced ({float(src_rate):g}p → {float(tgt_rate):g}i)")
        if not same_size:
            notes.append(f"scaled from {v.width}×{v.height} to {W}×{H}")
    if spec.pix_fmt:
        f.append(f"format={spec.pix_fmt}")
    if spec.display_aspect_ratio and _ratio(spec.display_aspect_ratio):
        r = _ratio(spec.display_aspect_ratio)
        f.append(f"setdar={r.numerator}/{r.denominator}")
    f.append(f"setfield={'prog' if not tgt_i else tgt_order}")
    return ",".join(f), notes


def _scale(v: StreamInfo, W: int, H: int, spec: VideoSpec) -> list[str]:
    sdar = _ratio(v.display_aspect_ratio) if v.display_aspect_ratio not in ("", "0:1", "N/A") else None
    sdar = sdar or (Fraction(v.width, v.height) if v.width and v.height else Fraction(W, H))
    tdar = _ratio(spec.display_aspect_ratio or "") or Fraction(W, H)
    w, h = W, H
    if sdar < tdar * Fraction(99, 100):  # narrower picture: pillarbox
        w = int(round(W * sdar / tdar / 2)) * 2
    elif sdar > tdar * Fraction(101, 100):  # wider picture: letterbox
        h = int(round(H * tdar / sdar / 2)) * 2
    out = [f"scale={w}:{h}"]
    if (w, h) != (W, H):
        out.append(f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black")
    return out


def video_encoder_args(spec: VideoSpec, order: str) -> list[str]:
    codec = spec.codec or "mpeg2video"
    enc = VIDEO_ENCODERS.get(codec, codec)
    if not has_encoder(enc):
        raise FFmpegError(f"no encoder for video codec '{codec}' in this FFmpeg build")
    args = ["-c:v", enc]
    interlaced = order in ("tff", "bff")
    if enc == "mpeg2video":
        is422 = (spec.profile or "").replace(" ", "") == "4:2:2" or (spec.pix_fmt or "").startswith("yuv422")
        level = (spec.level or "High").lower()
        if is422:
            args += ["-profile:v", "0", "-level:v", "5" if level == "main" else "2"]
        else:
            args += ["-profile:v", "4", "-level:v", {"main": "8", "high 1440": "6"}.get(level, "4")]
        br = spec.bit_rate or (50_000_000 if is422 else 25_000_000)
        vbv = XDCAM_VBV[is422]
        args += ["-b:v", str(br), "-minrate", str(br), "-maxrate", str(br), "-bufsize", str(vbv),
                 "-rc_init_occupancy", str(vbv), "-g", str(spec.max_gop_length or 12), "-bf", "2",
                 "-intra_vlc", "1", "-non_linear_quant", "1", "-qmax", "28", "-intra_dc_precision", "2",
                 "-sc_threshold", "1000000000", "-color_primaries", "bt709", "-color_trc", "bt709",
                 "-colorspace", "bt709"]
        if interlaced:  # the field order itself is set by the setfield filter
            args += ["-flags", "+ildct+ilme", "-alternate_scan", "1"]
    else:
        if spec.bit_rate:
            args += ["-b:v", str(spec.bit_rate)]
        if spec.max_gop_length:
            args += ["-g", str(spec.max_gop_length)]
        if interlaced:
            args += ["-flags", "+ildct+ilme"]
    if spec.pix_fmt:
        args += ["-pix_fmt", spec.pix_fmt]
    return args


def plan_output(info: MediaInfo, programs: list[Program], profile: Profile, scan=None) -> OutputPlan:
    """How to write a file of *profile* from *info* (see the module doc)."""
    notes: list[str] = []
    c, a = profile.container, profile.audio
    if c.extensions:
        ext = c.extensions[0] if c.extensions[0].startswith(".") else "." + c.extensions[0]
    elif c.format:
        ext = EXT_FOR_FORMAT.get(c.format.lower(), "." + c.format.lower())
    else:
        ext = Path(info.path).suffix or ".mxf"
    ext = ext.lower()
    sr = a.sample_rate or (programs[0].sample_rate if programs else 48000) or 48000
    codec = a.codec or ("pcm_s24le" if ext in (".mxf", ".mov", ".wav", ".mkv", ".w64") else
                        (info.audio_streams[0].codec_name if info.audio_streams else "pcm_s24le"))
    if not has_encoder(codec):
        raise FFmpegError(f"no encoder for audio codec '{codec}' in this FFmpeg build")
    audio_args = ["-c:a", codec, "-ar", str(sr)]
    if a.bit_rate and not codec.startswith("pcm_"):
        audio_args += ["-b:a", str(a.bit_rate)]

    # audio track layout
    tracks: list[Track] = []
    limit = a.tracks
    for p in programs:
        per = a.channels or p.channels
        need = math.ceil(p.channels / per)
        if limit is not None and len(tracks) + need > limit:
            notes.append(f"{p.label} not written: the profile has only {limit} audio tracks")
            continue
        for t in range(need):
            chans = list(range(t * per, min((t + 1) * per, p.channels)))
            if len(chans) < per and len(chans) == 1:
                notes.append(f"{p.label}: mono programme written to both channels of a {per}-channel track")
            tracks.append(Track(p.key, chans, per))
    if limit is not None:
        while len(tracks) < limit:
            tracks.append(Track(None, [], a.channels or 1))

    plan = OutputPlan(profile, ext, sr, audio_args, tracks, notes=notes)

    # video
    v = info.main_video
    if profile.video is not None:
        if v is None:
            raise FFmpegError(f"the source has no video, but {profile.name} needs video")
        plan.video_index = v.index
        if video_matches(info, profile, scan):
            plan.video_copy = True
        else:
            plan.video_copy = False
            plan.video_filter, vnotes = video_filter(v, profile.video, scan)
            _, order = _output_order(v, profile.video, scan)
            plan.video_args = video_encoder_args(profile.video, order)
            plan.notes += ["video converted and encoded"] + vnotes
    elif v is not None:
        plan.video_index = v.index  # no video requirements: keep the video as it is

    # time code
    tc = info.timecode or profile.timecode.start or ("00:00:00:00" if profile.timecode.required else "")
    if tc and profile.video is not None and not plan.video_copy:
        src_rate = _frac(v.frame_rate or v.r_frame_rate) if v else None
        tgt_rate = _frac(profile.video.frame_rate or "") or src_rate
        if src_rate != tgt_rate and tgt_rate:
            hh, mm, ss, ff = tc.replace(";", ":").replace(".", ":").split(":")
            ff = min(int(ff), round(tgt_rate) - 1)
            tc = f"{hh}:{mm}:{ss}:{ff:02d}"
    plan.timecode = tc
    return plan
