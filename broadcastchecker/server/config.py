"""Service configuration (``config.json`` in the configuration folder)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from ..profiles import DEFAULT_PROFILE_ID

DEFAULT_EXTENSIONS = [
    ".mxf", ".mov", ".mp4", ".m4v", ".mkv", ".mpg", ".mpeg", ".m2v", ".ts", ".m2ts", ".mts", ".avi", ".dv",
    ".wav", ".bwf", ".aif", ".aiff", ".flac", ".mp3", ".m4a", ".aac", ".mp2",
]
DEFAULT_IGNORE = [".*", "~*", "*.tmp", "*.part", "*.partial", "*.crdownload", "Thumbs.db"]


EXPORT_MODES = ("off", "failed", "always")


@dataclass
class WatchFolder:
    path: str
    profile: str = DEFAULT_PROFILE_ID
    recursive: bool = True
    enabled: bool = True
    # loudness-conformed copies: off, failed (when the check fails) or always
    export: str = "off"
    export_format: str = ""  # "" = the source's own format, else a profile id
    export_dir: str = ""  # where the copies go (sub-folders mirror the watch folder)


@dataclass
class ServiceConfig:
    folders: list[WatchFolder] = field(default_factory=list)
    scan_interval: float = 5.0  # seconds between folder scans
    stable_seconds: float = 15.0  # a file must stay unchanged this long before it is checked (still copying)
    workers: int = 1  # files checked at the same time
    read_limit_mbps: float = 0.0  # cap on how fast each file is read, Mbit/s (0 = unlimited)
    extensions: list[str] = field(default_factory=lambda: list(DEFAULT_EXTENSIONS))
    ignore: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE))  # file name patterns
    reports_dir: str = ""  # where TXT / JSON reports are written ("" = <data>/reports)
    forget_missing_hours: float = 24.0  # drop records of files that disappeared this long ago

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Any) -> "ServiceConfig":
        """Build from untrusted JSON (the web interface). Raises ValueError with a readable message."""
        if not isinstance(d, dict):
            raise ValueError("configuration must be a JSON object")
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        c = cls()
        folders = d.get("folders", [])
        if not isinstance(folders, list):
            raise ValueError("folders must be a list")
        c.folders = []
        seen = set()
        for i, f in enumerate(folders):
            if not isinstance(f, dict) or not str(f.get("path", "")).strip():
                raise ValueError(f"watch folder #{i + 1} needs a path")
            path = os.path.normpath(str(f["path"]).strip())
            if path in seen:
                raise ValueError(f"watch folder {path} is listed twice")
            seen.add(path)
            export = str(f.get("export") or "off")
            if export not in EXPORT_MODES:
                raise ValueError(f"watch folder {path}: export must be one of {', '.join(EXPORT_MODES)}")
            export_dir = str(f.get("export_dir") or "").strip()
            export_dir = os.path.normpath(export_dir) if export_dir else ""
            if export != "off" and not export_dir:
                raise ValueError(f"watch folder {path}: choose a folder for the exported files")
            if export_dir and not os.path.isabs(export_dir):
                raise ValueError(f"watch folder {path}: the export folder must be an absolute path")
            c.folders.append(WatchFolder(path=path, profile=str(f.get("profile") or DEFAULT_PROFILE_ID),
                                         recursive=bool(f.get("recursive", True)),
                                         enabled=bool(f.get("enabled", True)), export=export,
                                         export_format=str(f.get("export_format") or ""), export_dir=export_dir))
        for f in c.folders:  # exported files must not land in a watched folder (they would be checked again)
            for w in c.folders:
                if f.export_dir and _inside(f.export_dir, w.path):
                    raise ValueError(f"the export folder {f.export_dir} is inside the watch folder {w.path}")
        c.scan_interval = _num(d, "scan_interval", c.scan_interval, 1, 3600)
        c.stable_seconds = _num(d, "stable_seconds", c.stable_seconds, 0, 86400)
        c.workers = int(_num(d, "workers", c.workers, 1, 16))
        c.read_limit_mbps = _num(d, "read_limit_mbps", c.read_limit_mbps, 0, 100000)
        c.forget_missing_hours = _num(d, "forget_missing_hours", c.forget_missing_hours, 0, 24 * 365)
        if "extensions" in d:
            c.extensions = _strings(d["extensions"], "extensions")
            c.extensions = [e.lower() if e.startswith(".") else "." + e.lower() for e in c.extensions]
        if "ignore" in d:
            c.ignore = _strings(d["ignore"], "ignore")
        c.reports_dir = str(d.get("reports_dir") or "").strip()
        return c


def _inside(path: str, folder: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(folder)]) == os.path.abspath(folder)
    except ValueError:
        return False


def _num(d: dict, key: str, default: float, lo: float, hi: float) -> float:
    if key not in d or d[key] is None or d[key] == "":
        return default
    try:
        v = float(d[key])
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number") from None
    if not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return v


def _strings(v: Any, key: str) -> list[str]:
    if isinstance(v, str):
        v = [x for x in (s.strip() for s in v.replace("\n", ",").split(",")) if x]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{key} must be a list of strings")
    return [x.strip() for x in v if x.strip()]


def load_config(path: Path) -> ServiceConfig:
    if path.is_file():
        return ServiceConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))
    c = ServiceConfig()
    # first start: watch the folders given in BFC_WATCH (default /watch, the Docker volume)
    for p in (os.environ.get("BFC_WATCH") or "/watch").split(os.pathsep):
        if p and os.path.isdir(p):
            c.folders.append(WatchFolder(path=os.path.normpath(p),
                                         profile=os.environ.get("BFC_PROFILE") or DEFAULT_PROFILE_ID))
    return c


def save_config(path: Path, c: ServiceConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(c.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
