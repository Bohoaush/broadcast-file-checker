"""Format profiles: what an accepted file must look like.

A profile describes the container, video, audio, timecode and loudness a file must
have. Every requirement is optional (``None`` = not checked). Profiles are plain JSON,
so users can add their own (``profiles.json``) next to the built-in ones below.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

from .processing import Settings
from .programs import PAIRING_AUTO

DEFAULT_PROFILE_ID = "xdcam-hd422-1080i50"


@dataclass
class ContainerSpec:
    format: Optional[str] = None  # ffprobe format name, e.g. "mxf"
    operational_pattern: Optional[str] = None  # MXF: "OP1a", "OP-Atom", ...
    extensions: Optional[list[str]] = None  # accepted file name extensions, e.g. [".mxf"]


@dataclass
class VideoSpec:
    required: bool = True  # the file must have a video stream
    streams: Optional[int] = 1  # number of video streams (cover art not counted)
    codec: Optional[str] = None  # ffprobe codec name, e.g. "mpeg2video"
    profile: Optional[str] = None  # e.g. "4:2:2"
    level: Optional[str] = None  # e.g. "High"
    width: Optional[int] = None
    height: Optional[int] = None
    frame_rate: Optional[str] = None  # "25/1", "30000/1001"
    field_order: Optional[str] = None  # "tff", "bff" or "progressive"
    pix_fmt: Optional[str] = None  # e.g. "yuv422p"
    display_aspect_ratio: Optional[str] = None  # e.g. "16:9"
    bit_rate: Optional[int] = None  # nominal bit rate, bit/s
    bit_rate_tolerance: float = 0.02  # relative tolerance of the nominal and the measured average bit rate
    max_gop_length: Optional[int] = None  # frames


@dataclass
class AudioSpec:
    tracks: Optional[int] = None  # number of audio streams
    codec: Optional[str] = None  # ffprobe codec name, e.g. "pcm_s24le"
    channels: Optional[int] = None  # channels per track
    sample_rate: Optional[int] = None  # Hz
    bit_depth: Optional[int] = None  # bits per sample
    bit_rate: Optional[int] = None  # per track, bit/s


@dataclass
class TimecodeSpec:
    required: bool = False  # the file must carry a start time code
    continuous: bool = False  # the time code must run without jumps (MPEG-2 GOP time codes)
    start: Optional[str] = None  # required start time code, e.g. "10:00:00:00"
    drop_frame: Optional[bool] = None


@dataclass
class LoudnessSpec:
    enabled: bool = True
    target_lufs: float = -23.0
    tolerance_lu: float = 0.5
    true_peak: float = -3.0  # dBTP ceiling
    max_lra: Optional[float] = None  # LU
    pairing: str = PAIRING_AUTO
    dual_mono: bool = False


@dataclass
class Profile:
    id: str
    name: str
    description: str = ""
    container: ContainerSpec = field(default_factory=ContainerSpec)
    video: Optional[VideoSpec] = None  # None: video is not checked
    audio: AudioSpec = field(default_factory=AudioSpec)
    timecode: TimecodeSpec = field(default_factory=TimecodeSpec)
    loudness: LoudnessSpec = field(default_factory=LoudnessSpec)
    builtin: bool = False

    def settings(self, base: Optional[Settings] = None) -> Settings:
        """Loudness settings for measuring and judging files of this profile."""
        s = Settings() if base is None else Settings(**{f.name: getattr(base, f.name) for f in fields(Settings)})
        lo = self.loudness
        s.target_lufs, s.tolerance_lu, s.true_peak = lo.target_lufs, lo.tolerance_lu, lo.true_peak
        s.pairing, s.dual_mono = lo.pairing, lo.dual_mono
        return s

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("builtin", None)
        return d

    @classmethod
    def from_dict(cls, d: dict, builtin: bool = False) -> "Profile":
        if not isinstance(d, dict):
            raise ValueError("a profile must be a JSON object")
        pid = str(d.get("id") or "").strip()
        if not pid:
            raise ValueError("a profile needs an 'id'")
        video = d.get("video")
        return cls(
            id=pid,
            name=str(d.get("name") or pid),
            description=str(d.get("description") or ""),
            container=_build(ContainerSpec, d.get("container")),
            video=_build(VideoSpec, video) if video else None,
            audio=_build(AudioSpec, d.get("audio")),
            timecode=_build(TimecodeSpec, d.get("timecode")),
            loudness=_build(LoudnessSpec, d.get("loudness")),
            builtin=builtin,
        )


def _build(cls, d: Any):
    if d is None:
        return cls()
    if not isinstance(d, dict):
        raise ValueError(f"'{cls.__name__}' must be a JSON object")
    known = {f.name: f for f in fields(cls)}
    unknown = set(d) - set(known)
    if unknown:
        raise ValueError(f"unknown {cls.__name__} field(s): {', '.join(sorted(unknown))}")
    return cls(**d)


def _xdcam(pid: str, name: str, description: str, width: int, height: int, rate: str, order: str) -> Profile:
    return Profile(
        id=pid, name=name, description=description, builtin=True,
        container=ContainerSpec(format="mxf", operational_pattern="OP1a", extensions=[".mxf"]),
        video=VideoSpec(codec="mpeg2video", profile="4:2:2", level="High", width=width, height=height,
                        frame_rate=rate, field_order=order, pix_fmt="yuv422p", display_aspect_ratio="16:9",
                        bit_rate=50_000_000, bit_rate_tolerance=0.02, max_gop_length=None),
        audio=AudioSpec(tracks=8, codec="pcm_s24le", channels=1, sample_rate=48000, bit_depth=24,
                        bit_rate=1_152_000),
        timecode=TimecodeSpec(required=True, continuous=True),
        loudness=LoudnessSpec(target_lufs=-23.0, tolerance_lu=0.5, true_peak=-3.0),
    )


BUILTIN_PROFILES: list[Profile] = [
    _xdcam(DEFAULT_PROFILE_ID, "XDCAM HD422 1080i50",
           "MXF OP1a, MPEG-2 4:2:2@HL 50 Mb/s, 1920×1080 interlaced 25 fps (top field first), "
           "8 mono PCM tracks 24 bit / 48 kHz (1152 kb/s), continuous time code, EBU R128 −23 LUFS / −3 dBTP.",
           1920, 1080, "25/1", "tff"),
    _xdcam("xdcam-hd422-1080p25", "XDCAM HD422 1080p25",
           "As XDCAM HD422 1080i50, but progressive 1920×1080 at 25 fps.",
           1920, 1080, "25/1", "progressive"),
    _xdcam("xdcam-hd422-720p50", "XDCAM HD422 720p50",
           "As XDCAM HD422 1080i50, but progressive 1280×720 at 50 fps.",
           1280, 720, "50/1", "progressive"),
    Profile(
        id="loudness-only", name="Loudness only (any format)", builtin=True,
        description="No format requirements: only EBU R128 loudness (−23 LUFS ±0.5 LU, −3 dBTP) is checked.",
        loudness=LoudnessSpec(),
    ),
]


class ProfileSet:
    """The built-in profiles plus user profiles from a JSON file (a list of profile objects).

    A user profile with the id of a built-in one replaces it.
    """

    def __init__(self, path: Optional[str | Path] = None):
        self.path = Path(path) if path else None
        self.user: list[Profile] = []
        self.error = ""
        self.reload()

    def reload(self) -> None:
        self.user, self.error = [], ""
        if self.path is None or not self.path.is_file():
            return
        try:
            self.user = parse_profiles(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            self.error = f"{self.path}: {e}"

    def all(self) -> list[Profile]:
        user_ids = {p.id for p in self.user}
        return [p for p in BUILTIN_PROFILES if p.id not in user_ids] + list(self.user)

    def get(self, pid: Optional[str]) -> Optional[Profile]:
        if not pid:
            return None
        return next((p for p in self.all() if p.id == pid), None)

    def user_json(self) -> str:
        return json.dumps([p.to_dict() for p in self.user], indent=2, ensure_ascii=False)

    def save_user(self, text: str) -> list[Profile]:
        """Validate and store user profiles given as JSON text. Raises ValueError."""
        profiles = parse_profiles(text)
        if self.path is None:
            raise ValueError("no profiles file configured")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([p.to_dict() for p in profiles], indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        tmp.replace(self.path)
        self.user, self.error = profiles, ""
        return profiles


def parse_profiles(text: str) -> list[Profile]:
    try:
        data = json.loads(text) if text.strip() else []
    except json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON: {e}") from e
    if isinstance(data, dict):
        data = data.get("profiles", [data] if "id" in data else [])
    if not isinstance(data, list):
        raise ValueError("expected a list of profiles")
    out: list[Profile] = []
    for i, d in enumerate(data):
        try:
            p = Profile.from_dict(d)
        except (TypeError, ValueError) as e:
            raise ValueError(f"profile #{i + 1}: {e}") from e
        if any(q.id == p.id for q in out):
            raise ValueError(f"duplicate profile id '{p.id}'")
        out.append(p)
    return out
