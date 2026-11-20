"""Locating and running the ffmpeg / ffprobe binaries."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

EXE = ".exe" if os.name == "nt" else ""
_PLATFORM_DIR = "windows" if os.name == "nt" else "linux"


class FFmpegError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ.get("LOUDNESSOFFLINE_FFMPEG_DIR")
    if env:
        dirs += [Path(env), Path(env) / "bin"]
    exe_dir = Path(sys.argv[0]).resolve().parent
    root = Path(__file__).resolve().parent.parent
    # Built app (Nuitka standalone): ffmpeg/bin next to the executable
    dirs.append(exe_dir / "ffmpeg" / "bin")
    dirs.append(root / "ffmpeg" / "bin")
    # Source checkout: vendor/ffmpeg/<platform>/bin (see tools/fetch_ffmpeg.py)
    dirs.append(root / "vendor" / "ffmpeg" / _PLATFORM_DIR / "bin")
    return dirs


def find_binary(name: str) -> Optional[str]:
    for d in _candidate_dirs():
        p = d / (name + EXE)
        if p.is_file():
            if os.name != "nt" and not os.access(p, os.X_OK):
                try:
                    p.chmod(0o755)
                except OSError:
                    continue
            return str(p)
    return shutil.which(name)


_cache: dict[str, str] = {}


def ffmpeg_path() -> str:
    if "ffmpeg" not in _cache:
        p = find_binary("ffmpeg")
        if not p:
            raise FFmpegError(
                "ffmpeg was not found. Install ffmpeg, put it on PATH, or set "
                "LOUDNESSOFFLINE_FFMPEG_DIR to the folder containing it."
            )
        _cache["ffmpeg"] = p
    return _cache["ffmpeg"]


def ffprobe_path() -> Optional[str]:
    if "ffprobe" not in _cache:
        p = find_binary("ffprobe")
        if not p:
            return None
        _cache["ffprobe"] = p
    return _cache["ffprobe"]


def _popen_kwargs() -> dict:
    kw: dict = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return kw


def run_capture(args: Sequence[str], timeout: float = 600) -> subprocess.CompletedProcess:
    # Generous timeout: probing a large MXF on a slow network share can take minutes.
    try:
        return subprocess.run(
            list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_popen_kwargs(),
        )
    except subprocess.TimeoutExpired as e:
        raise FFmpegError(f"{Path(args[0]).name} did not finish within {timeout:.0f} s") from e


@dataclass
class RunResult:
    returncode: int
    tail: list[str]


def run_ffmpeg(
    args: Sequence[str],
    on_stderr_line: Optional[Callable[[str], None]] = None,
    on_time: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
    check: bool = True,
) -> RunResult:
    """Run ffmpeg with the given arguments (without the binary itself).

    Every stderr line is passed to *on_stderr_line*; progress (seconds of output
    written) is passed to *on_time*. Setting *cancel* kills the process.
    """
    cmd = [ffmpeg_path(), "-hide_banner", "-nostdin", "-nostats", "-progress", "pipe:1", *args]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_popen_kwargs(),
    )
    tail: deque[str] = deque(maxlen=40)
    done = threading.Event()

    def read_progress() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            if on_time and line.startswith("out_time_us="):
                v = line.split("=", 1)[1].strip()
                if v.lstrip("-").isdigit():
                    on_time(max(0.0, int(v) / 1e6))

    def watch_cancel() -> None:
        while not done.wait(0.1):
            if cancel is not None and cancel.is_set():
                proc.kill()
                return

    t_prog = threading.Thread(target=read_progress, daemon=True)
    t_prog.start()
    t_cancel = threading.Thread(target=watch_cancel, daemon=True)
    t_cancel.start()
    try:
        assert proc.stderr is not None
        for line in proc.stderr:
            line = line.rstrip("\r\n")
            tail.append(line)
            if on_stderr_line:
                on_stderr_line(line)
        rc = proc.wait()
    finally:
        done.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        t_prog.join(timeout=2)
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")
    if check and rc != 0:
        msg = "\n".join(l for l in tail if l.strip() and not l.startswith("[ebur128@"))
        raise FFmpegError(f"ffmpeg failed (exit code {rc}):\n{msg[-3000:]}")
    return RunResult(rc, list(tail))


def has_encoder(name: str) -> bool:
    key = "encoders"
    if key not in _cache:
        res = run_capture([ffmpeg_path(), "-hide_banner", "-encoders"])
        _cache[key] = res.stdout
    for line in _cache[key].splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == name:
            return True
    return False


def channel_layouts() -> dict[str, list[str]]:
    """Standard channel layouts known to ffmpeg: name -> ordered channel names."""
    key = "layouts"
    if key not in _cache:
        res = run_capture([ffmpeg_path(), "-hide_banner", "-layouts"])
        _cache[key] = res.stdout
    layouts: dict[str, list[str]] = {}
    in_std = False
    for line in _cache[key].splitlines():
        if line.startswith("Standard channel layouts"):
            in_std = True
            continue
        parts = line.split()
        if in_std and len(parts) == 2 and parts[0] != "NAME":
            layouts[parts[0]] = parts[1].split("+")
    return layouts
