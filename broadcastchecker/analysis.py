"""EBU R128 / ITU-R BS.1770 loudness and true-peak measurement (via ffmpeg's ebur128 filter)."""
from __future__ import annotations

import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from array import array
from dataclasses import asdict, dataclass, field
from typing import Callable, Mapping, Optional, Sequence

from .ffmpeg import Cancelled, ProcessControl, run_ffmpeg

SILENCE_FLOOR = -70.0  # ebur128 reports -70 LUFS when everything is gated out
MAX_PARALLEL_MEASUREMENTS = 8  # ffmpeg processes measuring programmes of one file at a time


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
    # Per 100 ms frame: end time (s), highest true peak of the frame (dBTP) and its channel index.
    frame_times: array = field(default_factory=lambda: array("d"), repr=False)
    frame_peaks: array = field(default_factory=lambda: array("f"), repr=False)
    frame_channels: array = field(default_factory=lambda: array("H"), repr=False)
    # Loudness per frame (LUFS, NaN while undefined): momentary, short-term, running integrated.
    frame_m: array = field(default_factory=lambda: array("f"), repr=False)
    frame_s: array = field(default_factory=lambda: array("f"), repr=False)
    frame_i: array = field(default_factory=lambda: array("f"), repr=False)

    @property
    def frame_length(self) -> float:
        t = self.frame_times
        return (t[1] - t[0]) if len(t) > 1 else 0.1

    def true_peak_location(self) -> Optional[tuple[float, int]]:
        """(start time of the 100 ms frame holding the maximum true peak, channel index)."""
        if not len(self.frame_peaks):
            return None
        i = max(range(len(self.frame_peaks)), key=self.frame_peaks.__getitem__)
        if not math.isfinite(self.frame_peaks[i]):
            return None
        return round(max(0.0, self.frame_times[i] - self.frame_length), 3), self.frame_channels[i]

    @property
    def is_silent(self) -> bool:
        return not (self.integrated > SILENCE_FLOOR)

    def plr(self) -> float:
        """Peak-to-loudness ratio (true peak minus integrated loudness)."""
        return self.true_peak - self.integrated

    def to_dict(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if not k.startswith("frame_")}
        loc = self.true_peak_location()
        d["true_peak_time"] = round(loc[0], 3) if loc else None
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
_FRAME_RE = re.compile(r"t:\s*([\d.]+).*?\bM:\s*(\S+)\s+S:\s*(\S+)\s+I:\s*(\S+)")
_FTPK_RE = re.compile(r"\bFTPK:\s*((?:\s*-?(?:[\d.]+|inf|nan)\s*)+)\s*dBFS")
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
                # ebur128 frame times run ~20 us short of each 100 ms step: round to the millisecond
                t = round(_num(fm.group(1)), 3)
                mom, st, integ = _num(fm.group(2)), _num(fm.group(3)), _num(fm.group(4))
                nan = float("nan")
                res.frame_m.append(mom if mom > -120 else nan)
                res.frame_s.append(st if st > -120 else nan)
                res.frame_i.append(integ if integ > SILENCE_FLOOR else nan)
                res.duration = max(res.duration, t)
                if mom > -120 and not (res.max_momentary >= mom):
                    res.max_momentary = mom
                if st > -120 and not (res.max_short_term >= st):
                    res.max_short_term = st
                fm2 = _FTPK_RE.search(body)
                if fm2:
                    vals = [_num(x) for x in fm2.group(1).split()]
                    if vals:
                        ch = max(range(len(vals)), key=lambda i: vals[i] if math.isfinite(vals[i]) else -1e9)
                        res.frame_times.append(t)
                        res.frame_peaks.append(vals[ch] if math.isfinite(vals[ch]) else float("-inf"))
                        res.frame_channels.append(ch)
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


@dataclass
class PeakEvent:
    """A passage whose true peak exceeds a threshold (resolution: 100 ms measurement frames)."""
    start: float
    end: float
    peak: float  # dBTP
    peak_time: float  # start of the 100 ms frame holding the maximum
    channel: int  # channel index within the programme

    @property
    def duration(self) -> float:
        return self.end - self.start


def peak_events(r: LoudnessResult, threshold_db: float, merge_gap: float = 0.1) -> list[PeakEvent]:
    """Group consecutive measurement frames above *threshold_db* into events."""
    events: list[PeakEvent] = []
    flen = r.frame_length
    for t_end, pk, ch in zip(r.frame_times, r.frame_peaks, r.frame_channels):
        if not pk > threshold_db + 1e-9:
            continue
        start = round(max(0.0, t_end - flen), 3)
        last = events[-1] if events else None
        if last is not None and start <= last.end + merge_gap + 1e-6:
            last.end = t_end
            if pk > last.peak:
                last.peak, last.peak_time, last.channel = pk, start, ch
        else:
            events.append(PeakEvent(start, t_end, pk, start, ch))
    return events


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
        path, {k: ((), f"[0:a:{k}]", c) for k, c in chains.items()}, duration=duration,
        dual_mono=dual_mono_streams, on_progress=on_progress, cancel=cancel,
    )


def measure_graph(
    path: str,
    outputs: Mapping[int, tuple[Sequence[str], str, str]],
    duration: Optional[float] = None,
    dual_mono: Sequence[int] = (),
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
    control: Optional[ProcessControl] = None,
) -> dict[int, LoudnessResult]:
    """Measure arbitrary signals built from *path*.

    *outputs* maps a result key to ``(fragments, label, chain)``: filter-graph fragments
    producing labelled signals, the label of the signal to measure, and an optional filter
    chain applied before measuring. Returns ``{key: LoudnessResult}``.

    Each output is measured by its own ffmpeg process, several at a time. ebur128's
    true-peak oversampling is the expensive part, and inside one ffmpeg filter graph it runs
    on a single core for all programmes, which makes files with many tracks (e.g. 8-track
    MXF) very slow. Separate filter graphs in one process would run in parallel, but their
    per-frame log lines interleave on stderr. ffmpeg skips the packets of streams a process
    does not use, so each process reads little more than the audio it measures.
    """
    if not outputs:
        return {}
    keys = list(outputs)
    stop = threading.Event()  # set on the first failure or on *cancel*
    lock = threading.Lock()
    fractions = {k: 0.0 for k in keys}

    def report(k: int, f: float) -> None:
        if not on_progress:
            return
        with lock:
            fractions[k] = f
            total = sum(fractions.values()) / len(fractions)
        on_progress(min(1.0, total))

    def one(k: int) -> LoudnessResult:
        if stop.is_set():
            raise Cancelled("cancelled")
        fragments, label, chain = outputs[k]
        pre = f"{chain}," if chain else ""
        graph = ";".join([*fragments, f"{label}{pre}{ebur128_filter(k, k in dual_mono)}[o{k}]"])
        parser = _Parser([k])

        def on_time(t: float) -> None:
            if duration:
                report(k, min(1.0, t / duration))

        try:
            run_ffmpeg(["-i", path, "-filter_complex", graph, "-map", f"[o{k}]", "-f", "null", "-"],
                       on_stderr_line=parser.feed, on_time=on_time, cancel=stop, control=control)
        except BaseException:
            stop.set()
            raise
        report(k, 1.0)
        return parser.results[k]

    def watch_cancel() -> None:
        while not stop.wait(0.1):
            if cancel is not None and cancel.is_set():
                stop.set()

    watcher = threading.Thread(target=watch_cancel, daemon=True)
    watcher.start()
    workers = max(1, min(len(keys), os.cpu_count() or 1, MAX_PARALLEL_MEASUREMENTS))
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {k: pool.submit(one, k) for k in keys}
            errors: list[BaseException] = []
            results: dict[int, LoudnessResult] = {}
            for k, fut in futures.items():
                try:
                    results[k] = fut.result()
                except BaseException as e:  # noqa: BLE001 - re-raised below
                    errors.append(e)
    finally:
        stop.set()
        watcher.join(timeout=1)
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")
    if errors:
        # report the real failure, not the processes stopped because of it
        raise next((e for e in errors if not isinstance(e, Cancelled)), errors[0])
    if on_progress:
        on_progress(1.0)
    return results


def measure_single(
    path: str,
    fragments: Sequence[str],
    labels: Mapping[int, str],
    duration: Optional[float] = None,
    dual_mono: Sequence[int] = (),
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
    input_args: Sequence[str] = (),
    extra_output: Sequence[str] = (),
    stdout_sink: Optional[Callable[[bytes], None]] = None,
    sink_progress: Optional[Callable[[], float]] = None,
    control: Optional[ProcessControl] = None,
) -> dict[int, LoudnessResult]:
    """Measure several signals with one ffmpeg process that reads *path* only once.

    This is the network-friendly counterpart of :func:`measure_graph`: all programmes are
    measured in a single filter graph (one CPU core for the true-peak oversampling, which
    is still faster than a gigabit link can deliver a 50 Mb/s file). A single graph keeps
    ebur128's per-frame log lines intact; separate graphs in one process run in separate
    threads and garble each other's lines.

    *fragments* build labelled signals (see ``programs.input_graph``), *labels* maps result
    keys to the label to measure. *extra_output* adds another output to the same process
    (e.g. the video elementary stream copied to ``pipe:1`` for *stdout_sink*).
    *sink_progress* reports progress (0..1) when nothing is measured (video only).
    """
    keys = list(labels)
    args = [*input_args, "-i", path]
    if keys:
        graph = list(fragments) + [f"{labels[k]}{ebur128_filter(k, k in dual_mono)}[o{k}]" for k in keys]
        args += ["-filter_complex", ";".join(graph)]
        for k in keys:
            args += ["-map", f"[o{k}]"]
        args += ["-f", "null", "-"]
    args += list(extra_output)
    if not keys and not extra_output:
        return {}
    parser = _Parser(keys)
    times = {k: 0.0 for k in keys}
    last = [0.0]

    def report(force: bool = False) -> None:
        if not on_progress:
            return
        now = time.monotonic()
        if not force and now - last[0] < 0.25:
            return
        last[0] = now
        if keys and duration:
            on_progress(min(1.0, min(times.values()) / duration))
        elif sink_progress is not None:
            on_progress(min(1.0, sink_progress()))

    def feed(line: str) -> None:
        r = parser.feed(line)
        if r is not None:
            times[r[0]] = r[1]
        report()

    sink = stdout_sink
    if stdout_sink is not None and not keys:
        def sink(chunk: bytes) -> None:  # noqa: F811 - progress from the sink when nothing is measured
            stdout_sink(chunk)
            report()

    run_ffmpeg(args, on_stderr_line=feed, cancel=cancel, stdout_sink=sink, control=control)
    if on_progress:
        on_progress(1.0)
    return parser.results
