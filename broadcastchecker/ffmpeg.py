"""Locating and running the ffmpeg / ffprobe binaries."""
from __future__ import annotations

import io
import os
import shutil
import signal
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
    env = os.environ.get("BFC_FFMPEG_DIR")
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
                "BFC_FFMPEG_DIR to the folder containing it."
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


SUSPEND_SUPPORTED = hasattr(signal, "SIGSTOP") and hasattr(signal, "SIGCONT")


class ProcessControl:
    """Pause and resume the external processes working on one job.

    Pausing suspends the processes (SIGSTOP), so they stop reading the file (and using
    the network) immediately and continue where they were on resume. Where processes
    cannot be suspended (Windows), :meth:`pause` returns False and the caller has to
    cancel the job and restart it later.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()
        self.paused = False

    def register(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(proc)
            if self.paused:
                _signal(proc, "SIGSTOP")

    def unregister(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)

    def pause(self) -> bool:
        if not SUSPEND_SUPPORTED:
            return False
        with self._lock:
            self.paused = True
            for p in self._procs:
                _signal(p, "SIGSTOP")
        return True

    def resume(self) -> None:
        with self._lock:
            self.paused = False
            for p in self._procs:
                _signal(p, "SIGCONT")


def _signal(proc: subprocess.Popen, name: str) -> None:
    sig = getattr(signal, name, None)
    if sig is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(sig)
    except (OSError, ValueError):
        pass


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()  # SIGKILL also ends a suspended process
        except OSError:
            pass


def run_capture(args: Sequence[str], timeout: float = 600, cancel: Optional[threading.Event] = None,
                control: Optional[ProcessControl] = None) -> subprocess.CompletedProcess:
    """Run a short helper (ffprobe) and capture its output.

    Generous timeout: probing a large MXF on a slow network share can take minutes.
    Time spent suspended (see :class:`ProcessControl`) does not count.
    """
    proc = subprocess.Popen(
        list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **_popen_kwargs(),
    )
    if control is not None:
        control.register(proc)
    out: dict[str, str] = {}

    def comm() -> None:
        out["stdout"], out["stderr"] = proc.communicate()

    t = threading.Thread(target=comm, daemon=True)
    t.start()
    waited = 0.0
    try:
        while t.is_alive():
            t.join(0.1)
            if cancel is not None and cancel.is_set():
                _kill(proc)
                t.join()
                raise Cancelled("cancelled")
            if not (control is not None and control.paused):
                waited += 0.1
            if waited > timeout:
                _kill(proc)
                t.join()
                raise FFmpegError(f"{Path(args[0]).name} did not finish within {timeout:.0f} s")
    finally:
        if control is not None:
            control.unregister(proc)
        _kill(proc)
    return subprocess.CompletedProcess(list(args), proc.returncode, out.get("stdout", ""), out.get("stderr", ""))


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
    stdout_sink: Optional[Callable[[bytes], None]] = None,
    control: Optional[ProcessControl] = None,
) -> RunResult:
    """Run ffmpeg with the given arguments (without the binary itself).

    Every stderr line is passed to *on_stderr_line*; progress (seconds of output
    written) is passed to *on_time*. Setting *cancel* kills the process.

    With *stdout_sink*, the arguments write an output to ``pipe:1`` and its bytes are passed
    to the sink in chunks (no *on_time* progress then: stdout is taken). *control* lets
    the caller suspend and resume the process.
    """
    cmd = [ffmpeg_path(), "-hide_banner", "-nostdin", "-nostats"]
    if stdout_sink is None:
        cmd += ["-progress", "pipe:1"]
    cmd += list(args)
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs(),
    )
    if control is not None:
        control.register(proc)
    tail: deque[str] = deque(maxlen=40)
    done = threading.Event()
    sink_error: list[BaseException] = []

    def read_stdout() -> None:
        assert proc.stdout is not None
        if stdout_sink is not None:
            try:
                while True:
                    chunk = proc.stdout.read(1 << 20)
                    if not chunk:
                        break
                    stdout_sink(chunk)
            except BaseException as e:  # noqa: BLE001 - re-raised in the caller's thread
                sink_error.append(e)
                _kill(proc)
            return
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace")
            if on_time and line.startswith("out_time_us="):
                v = line.split("=", 1)[1].strip()
                if v.lstrip("-").isdigit():
                    on_time(max(0.0, int(v) / 1e6))

    def watch_cancel() -> None:
        while not done.wait(0.1):
            if cancel is not None and cancel.is_set():
                _kill(proc)
                return

    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_out.start()
    t_cancel = threading.Thread(target=watch_cancel, daemon=True)
    t_cancel.start()
    try:
        assert proc.stderr is not None
        for line in io.TextIOWrapper(proc.stderr, encoding="utf-8", errors="replace"):
            line = line.rstrip("\r\n")
            tail.append(line)
            if on_stderr_line:
                on_stderr_line(line)
        rc = proc.wait()
        t_out.join()
    finally:
        done.set()
        if control is not None:
            control.unregister(proc)
        _kill(proc)
        proc.wait()
        t_out.join(timeout=2)
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")
    if sink_error:
        raise sink_error[0]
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
