"""Reading container / stream information from media files."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .ffmpeg import FFmpegError, ffmpeg_path, ffprobe_path, run_capture


@dataclass
class StreamInfo:
    index: int  # absolute stream index in the file
    codec_type: str  # audio / video / subtitle / data / attachment
    codec_name: str = ""
    codec_long_name: str = ""
    profile: str = ""
    # audio
    type_index: int = 0  # index among streams of the same type (0:a:N)
    sample_rate: int = 0
    channels: int = 0
    channel_layout: str = ""
    sample_fmt: str = ""
    bits_per_raw_sample: int = 0
    bit_rate: int = 0
    bits_per_sample: int = 0
    # video
    width: int = 0
    height: int = 0
    frame_rate: str = ""  # average frame rate ("25/1")
    r_frame_rate: str = ""
    pix_fmt: str = ""
    field_order: str = ""  # ffprobe: progressive, tt, bb, tb, bt
    level: int = 0
    sample_aspect_ratio: str = ""
    display_aspect_ratio: str = ""
    nb_frames: int = 0
    # common
    start_time: Optional[float] = None
    duration: Optional[float] = None
    language: str = ""
    title: str = ""
    disposition: dict = field(default_factory=dict)

    def describe(self) -> str:
        if self.codec_type == "audio":
            bits = []
            bits.append(self.codec_name + (f" ({self.profile})" if self.profile else ""))
            if self.sample_rate:
                bits.append(f"{self.sample_rate} Hz")
            if self.channel_layout or self.channels:
                bits.append(self.channel_layout or f"{self.channels} ch")
            if self.sample_fmt:
                fmt = self.sample_fmt
                if self.bits_per_raw_sample:
                    fmt += f" ({self.bits_per_raw_sample} bit)"
                bits.append(fmt)
            if self.bit_rate:
                bits.append(f"{round(self.bit_rate / 1000)} kb/s")
            return ", ".join(bits)
        if self.codec_type == "video":
            s = self.codec_name + (f" ({self.profile})" if self.profile else "")
            if self.width:
                s += f", {self.width}x{self.height}"
            if self.display_aspect_ratio and self.display_aspect_ratio not in ("0:1", "N/A"):
                s += f" [{self.display_aspect_ratio}]"
            if self.pix_fmt:
                s += f", {self.pix_fmt}"
            if self.frame_rate and self.frame_rate not in ("0/0",):
                s += f", {_fps(self.frame_rate)} fps"
            scan = {"tt": "interlaced TFF", "bb": "interlaced BFF", "tb": "interlaced (top coded first, bottom first)",
                    "bt": "interlaced (bottom coded first, top first)", "progressive": "progressive"}
            if self.field_order in scan:
                s += f", {scan[self.field_order]}"
            if self.bit_rate:
                s += f", {self.bit_rate / 1e6:g} Mb/s"
            if self.disposition.get("attached_pic"):
                s += " (cover art)"
            return s
        return self.codec_name or self.codec_type

    def label(self) -> str:
        extra = []
        if self.language and self.language != "und":
            extra.append(self.language)
        if self.title:
            extra.append(self.title)
        tail = f" [{', '.join(extra)}]" if extra else ""
        return f"#{self.index} {self.codec_type}{tail}: {self.describe()}"


@dataclass
class MediaInfo:
    path: str
    format_name: str = ""
    format_long_name: str = ""
    duration: Optional[float] = None
    start_time: Optional[float] = None
    bit_rate: int = 0
    size: int = 0
    timecode: str = ""  # start timecode (e.g. "10:00:00:00"), if the file carries one
    format_tags: dict = field(default_factory=dict)
    streams: list[StreamInfo] = field(default_factory=list)

    @property
    def frame_rate(self) -> str:
        """Frame rate of the main video stream ("25/1"), used for timecode."""
        for s in self.video_streams:
            if not s.disposition.get("attached_pic") and s.frame_rate and s.frame_rate != "0/0":
                return s.frame_rate
        return ""

    @property
    def audio_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.codec_type == "audio"]

    @property
    def video_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.codec_type == "video"]

    @property
    def main_video(self) -> Optional[StreamInfo]:
        """The first real video stream (not cover art)."""
        return next((s for s in self.video_streams if not s.disposition.get("attached_pic")), None)


def _fps(rate: str) -> str:
    try:
        n, d = rate.split("/")
        v = int(n) / int(d)
        return f"{v:.3f}".rstrip("0").rstrip(".")
    except (ValueError, ZeroDivisionError):
        return rate


def _rate(v) -> str:
    return v if v and v != "0/0" else ""


def _f(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def probe(path: str | Path, cancel=None, control=None) -> MediaInfo:
    path = str(path)
    if not Path(path).is_file():
        raise FFmpegError(f"file not found: {path}")
    fp = ffprobe_path()
    if fp:
        return _probe_ffprobe(fp, path, cancel, control)
    return _probe_ffmpeg(path, cancel, control)


def _probe_ffprobe(fp: str, path: str, cancel=None, control=None) -> MediaInfo:
    res = run_capture(
        [fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
        cancel=cancel, control=control,
    )
    if res.returncode != 0:
        raise FFmpegError(f"cannot read {path}:\n{res.stderr.strip()}")
    data = json.loads(res.stdout or "{}")
    fmt = data.get("format", {})
    fmt_tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    info = MediaInfo(
        path=path,
        format_name=fmt.get("format_name", ""),
        format_long_name=fmt.get("format_long_name", ""),
        duration=_f(fmt.get("duration")),
        start_time=_f(fmt.get("start_time")),
        bit_rate=_i(fmt.get("bit_rate")),
        size=_i(fmt.get("size")),
        timecode=fmt_tags.get("timecode", ""),
        format_tags=fmt_tags,
    )
    counters: dict[str, int] = {}
    for s in data.get("streams", []):
        ctype = s.get("codec_type", "data")
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        if not info.timecode and tags.get("timecode"):
            info.timecode = tags["timecode"]
        st = StreamInfo(
            index=_i(s.get("index")),
            codec_type=ctype,
            codec_name=s.get("codec_name", ""),
            codec_long_name=s.get("codec_long_name", ""),
            profile=s.get("profile", "") if ctype in ("audio", "video") else "",
            type_index=counters.get(ctype, 0),
            sample_rate=_i(s.get("sample_rate")),
            channels=_i(s.get("channels")),
            channel_layout=s.get("channel_layout", ""),
            sample_fmt=s.get("sample_fmt", ""),
            bits_per_raw_sample=_i(s.get("bits_per_raw_sample")) or _i(s.get("bits_per_sample")),
            bits_per_sample=_i(s.get("bits_per_sample")),
            bit_rate=_i(s.get("bit_rate")),
            width=_i(s.get("width")),
            height=_i(s.get("height")),
            frame_rate=_rate(s.get("avg_frame_rate")) or _rate(s.get("r_frame_rate")),
            r_frame_rate=_rate(s.get("r_frame_rate")),
            pix_fmt=s.get("pix_fmt", "") if ctype == "video" else "",
            field_order=s.get("field_order", "") if ctype == "video" else "",
            level=_i(s.get("level")) if ctype == "video" else 0,
            sample_aspect_ratio=s.get("sample_aspect_ratio", "") if ctype == "video" else "",
            display_aspect_ratio=s.get("display_aspect_ratio", "") if ctype == "video" else "",
            nb_frames=_i(s.get("nb_frames")),
            start_time=_f(s.get("start_time")),
            duration=_f(s.get("duration")),
            language=tags.get("language", ""),
            title=tags.get("title", ""),
            disposition={k: v for k, v in (s.get("disposition") or {}).items() if v},
        )
        counters[ctype] = counters.get(ctype, 0) + 1
        info.streams.append(st)
    if info.duration is None:
        durs = [s.duration for s in info.streams if s.duration]
        info.duration = max(durs) if durs else None
    return info


# ---- fallback: parse "ffmpeg -i" output (used when ffprobe is unavailable) ----

_DUR_RE = re.compile(r"Duration: (\d+):(\d+):([\d.]+), start: (-?[\d.]+), bitrate: (\d+|N/A)")
_IN_RE = re.compile(r"^Input #0, ([^,]+(?:,[^ ]+)*), from")
_STREAM_RE = re.compile(r"^\s*Stream #0:(\d+)(?:\[[^\]]*\])?(?:\(([^)]*)\))?: (\w+): (.*)$")


def _probe_ffmpeg(path: str, cancel=None, control=None) -> MediaInfo:
    res = run_capture([ffmpeg_path(), "-hide_banner", "-i", path], cancel=cancel, control=control)
    text = res.stderr
    if "Input #0" not in text:
        raise FFmpegError(f"cannot read {path}:\n{text.strip()[-2000:]}")
    info = MediaInfo(path=path)
    try:
        info.size = Path(path).stat().st_size
    except OSError:
        pass
    counters: dict[str, int] = {}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = _IN_RE.match(line)
        if m:
            info.format_name = m.group(1)
        m = _DUR_RE.search(line)
        if m:
            h, mi, s, start, br = m.groups()
            info.duration = int(h) * 3600 + int(mi) * 60 + float(s)
            info.start_time = float(start)
            info.bit_rate = int(br) * 1000 if br.isdigit() else 0
        tcm = re.match(r"\s+timecode\s*: (\d\d:\d\d:\d\d[:;.]\d\d)", line)
        if tcm and not info.timecode:
            info.timecode = tcm.group(1)
        m = _STREAM_RE.match(line)
        if not m:
            continue
        idx, lang, ctype, rest = m.groups()
        ctype = ctype.lower()
        st = StreamInfo(index=int(idx), codec_type=ctype, language=lang or "", type_index=counters.get(ctype, 0))
        counters[ctype] = st.type_index + 1
        parts = [p.strip() for p in re.split(r",(?![^(]*\))", rest)]
        st.codec_name = parts[0].split()[0] if parts else ""
        pm = re.match(r"\w+ \(([^)]+)\)", parts[0]) if parts else None
        if pm and ctype == "audio" and "/" not in pm.group(1):
            st.profile = pm.group(1)
        for flag in re.findall(r"\((default|forced|attached pic|comment|hearing impaired|visual impaired)\)", rest):
            st.disposition[flag.replace(" ", "_")] = 1
        if ctype == "audio":
            for p in parts[1:]:
                p2 = p.split(" (")[0].strip()
                if p2.endswith(" Hz"):
                    st.sample_rate = _i(p2[:-3])
                elif p2.endswith(" kb/s"):
                    st.bit_rate = _i(p2[:-5]) * 1000
                elif p2 in ("u8", "s16", "s32", "s64", "flt", "dbl", "u8p", "s16p", "s32p", "s64p", "fltp", "dblp"):
                    st.sample_fmt = p2
                    bm = re.search(r"\((\d+) bit\)", p)
                    if bm:
                        st.bits_per_raw_sample = int(bm.group(1))
                elif st.sample_rate and not st.channel_layout and not st.sample_fmt:
                    st.channel_layout = p2
            st.channels = _layout_channels(st.channel_layout)
        elif ctype == "video":
            for p in parts[1:]:
                vm = re.match(r"(\d{2,5})x(\d{2,5})", p)
                if vm and not st.width:
                    st.width, st.height = int(vm.group(1)), int(vm.group(2))
                fm = re.match(r"([\d.]+) fps", p)
                if fm:
                    st.frame_rate = fm.group(1) + "/1"
        # look ahead for a title tag
        for nxt in lines[i + 1 : i + 8]:
            if "Stream #" in nxt:
                break
            tm = re.match(r"\s+title\s*: (.*)", nxt)
            if tm:
                st.title = tm.group(1).strip()
        info.streams.append(st)
    return info


_LAYOUT_CH = {
    "mono": 1, "stereo": 2, "2.1": 3, "3.0": 3, "3.0(back)": 3, "4.0": 4, "quad": 4,
    "quad(side)": 4, "3.1": 4, "5.0": 5, "5.0(side)": 5, "4.1": 5, "5.1": 6, "5.1(side)": 6,
    "6.0": 6, "6.0(front)": 6, "hexagonal": 6, "6.1": 7, "6.1(back)": 7, "6.1(front)": 7,
    "7.0": 7, "7.0(front)": 7, "7.1": 8, "7.1(wide)": 8, "7.1(wide-side)": 8, "octagonal": 8,
    "downmix": 2,
}


def _layout_channels(layout: str) -> int:
    if layout in _LAYOUT_CH:
        return _LAYOUT_CH[layout]
    m = re.match(r"(\d+) channels", layout)
    return int(m.group(1)) if m else 0
