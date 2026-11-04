"""EBU R128 / ITU-R BS.1770 loudness and true-peak measurement (via ffmpeg's ebur128 filter)."""
from __future__ import annotations

import math
import re
import threading
from dataclasses import asdict, dataclass, field
from typing import Callable, Mapping, Optional, Sequence

from .ffmpeg import run_ffmpeg

SILENCE_FLOOR = -70.0  # ebur128 reports -70 LUFS when everything is gated out


@dataclass
class LoudnessResult:
    integrated: float = float("nan")  # LUFS
    integrated_threshold: float = float("nan")
    lra: float = float("nan")  # LU
    lra_threshold: float = float("nan")
    lra_low: float = float("nan")
    lra_high: float = float("nan")
    sample_peak: float = float("nan")  # dBFS
    true_peak: float = float("nan")  # dBTP
    max_momentary: float = float("nan")  # LUFS
    max_short_term: float = float("nan")  # LUFS
    channel_true_peaks: list[float] = field(default_factory=list)
    duration: float = 0.0

    @property
    def is_silent(self) -> bool:
        return not (self.integrated > SILENCE_FLOOR)

    def plr(self) -> float:
        """Peak-to-loudness ratio (true peak minus integrated loudness)."""
        return self.true_peak - self.integrated

    def to_dict(self) -> dict:
        d = asdict(self)
        for k, v in list(d.items()):
            if isinstance(v, float) and not math.isfinite(v):
                d[k] = None
            elif isinstance(v, list):
                d[k] = [x if math.isfinite(x) else None for x in v]
        return d


def _num(tok: str) -> float:
    tok = tok.strip()
    if tok in ("-inf", "-nan"):
        return float("-inf")
    if tok in ("inf", "nan"):
        return float("nan")
    try:
        return float(tok)
    except ValueError:
        return float("nan")


_PREFIX_RE = re.compile(r"^\[ebur128@m(\d+) @ [^\]]+\] (.*)$")
_FRAME_RE = re.compile(r"t:\s*([\d.]+).*?\bM:\s*(\S+)\s+S:\s*(\S+)")
_TPK_RE = re.compile(r"\bTPK:\s*((?:\s*-?(?:[\d.]+|inf)\s*)+)\s*dBFS")
_KV_RE = re.compile(r"^\s*(I|Threshold|LRA|LRA low|LRA high|Peak):\s*(\S+)")


class _Parser:
    def __init__(self, keys: Sequence[int]):
        self.results = {k: LoudnessResult() for k in keys}
        self._summary_for: Optional[int] = None
        self._section = ""

    def feed(self, line: str) -> Optional[tuple[int, float]]:
        m = _PREFIX_RE.match(line)
        if m:
            key = int(m.group(1))
            body = m.group(2)
            res = self.results.get(key)
            if res is None:
                return None
            if body.startswith("Summary"):
                self._summary_for = key
                self._section = ""
                return None
            self._summary_for = None
            fm = _FRAME_RE.search(body)
            if fm:
                t, mom, st = _num(fm.group(1)), _num(fm.group(2)), _num(fm.group(3))
                res.duration = max(res.duration, t)
                if mom > -120 and not (res.max_momentary >= mom):
                    res.max_momentary = mom
                if st > -120 and not (res.max_short_term >= st):
                    res.max_short_term = st
                tm = _TPK_RE.search(body)
                if tm:
                    res.channel_true_peaks = [_num(x) for x in tm.group(1).split()]
                return key, t
            return None
        if line.startswith("["):
            self._summary_for = None
            return None
        if self._summary_for is None:
            return None
        res = self.results[self._summary_for]
        s = line.strip()
        if s.endswith(":") and not _KV_RE.match(line):
            self._section = s[:-1].lower()
            return None
        kv = _KV_RE.match(line)
        if not kv:
            return None
        k, v = kv.group(1), _num(kv.group(2))
        sec = self._section
        if k == "I":
            res.integrated = v
        elif k == "Threshold" and sec.startswith("integrated"):
            res.integrated_threshold = v
        elif k == "Threshold":
            res.lra_threshold = v
        elif k == "LRA":
            res.lra = v
        elif k == "LRA low":
            res.lra_low = v
        elif k == "LRA high":
            res.lra_high = v
        elif k == "Peak" and sec.startswith("true"):
            res.true_peak = v
        elif k == "Peak":
            res.sample_peak = v
        return None


def ebur128_filter(key: int, dual_mono: bool = False) -> str:
    opts = "peak=true+sample:framelog=info"
    if dual_mono:
        opts += ":dualmono=true"
    return f"ebur128@m{key}={opts}"


def measure(
    path: str,
    streams: Mapping[int, str] | Sequence[int],
    duration: Optional[float] = None,
    dual_mono_streams: Sequence[int] = (),
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> dict[int, LoudnessResult]:
    """Measure loudness of audio streams ``0:a:k`` of *path*.

    *streams* is either a list of audio-stream indices, or a mapping from that
    index to an ffmpeg filter chain applied before measuring. Returns ``{k: LoudnessResult}``.
    """
    chains = dict(streams) if isinstance(streams, Mapping) else {k: "" for k in streams}
    return measure_graph(
        path, [], {k: (f"[0:a:{k}]", c) for k, c in chains.items()}, duration=duration,
        dual_mono=dual_mono_streams, on_progress=on_progress, cancel=cancel,
    )


def measure_graph(
    path: str,
    fragments: Sequence[str],
    outputs: Mapping[int, tuple[str, str]],
    duration: Optional[float] = None,
    dual_mono: Sequence[int] = (),
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> dict[int, LoudnessResult]:
    """Measure arbitrary signals of a filter graph built on *path*.

    *fragments* are filter-graph fragments producing labelled signals; *outputs* maps a
    result key to ``(label, chain)`` - the signal to measure and an optional filter chain
    applied before measuring. Returns ``{key: LoudnessResult}``.
    """
    if not outputs:
        return {}
    parts = list(fragments)
    for k, (label, chain) in outputs.items():
        pre = f"{chain}," if chain else ""
        parts.append(f"{label}{pre}{ebur128_filter(k, k in dual_mono)}[o{k}]")
    args: list[str] = ["-i", path, "-filter_complex", ";".join(parts)]
    for k in outputs:
        args += ["-map", f"[o{k}]"]
    args += ["-f", "null", "-"]

    parser = _Parser(list(outputs))

    def on_time(t: float) -> None:
        if on_progress and duration:
            on_progress(min(1.0, t / duration))

    run_ffmpeg(args, on_stderr_line=parser.feed, on_time=on_time, cancel=cancel)
    if on_progress:
        on_progress(1.0)
    return parser.results
