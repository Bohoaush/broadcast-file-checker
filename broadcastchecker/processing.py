"""Conforming loudness / true peak and exporting in the original format."""
from __future__ import annotations

import copy
import math
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .analysis import LoudnessResult, measure_graph
from .ffmpeg import FFmpegError, has_encoder, run_ffmpeg
from .probe import MediaInfo, StreamInfo, probe
from .programs import PAIRING_AUTO, Program, build_programs, input_graph, output_graph

MODE_BOTH = "both"
MODE_LOUDNESS = "loudness"
MODE_LIMIT = "limit"
MODES = {
    MODE_BOTH: "Loudness + true-peak limiter",
    MODE_LOUDNESS: "Loudness only",
    MODE_LIMIT: "True-peak limiter only",
}

MIN_CEILING = -24.0  # alimiter cannot limit lower than 0.0625 (-24.08 dBFS)
CALIBRATION_PASSES = 4
CALIBRATION_SHARE = 0.4  # share of the progress bar used by calibration

LOSSLESS = {"flac", "alac", "wavpack", "tta", "truehd", "mlp", "ape"}
ENCODER_FOR = {
    "mp3": "libmp3lame",
    "opus": "libopus",
    "vorbis": "libvorbis",
    "dts": "dca",
    "wmav1": "wmav1",
    "wmav2": "wmav2",
}
EXPERIMENTAL = {"dca", "truehd", "mlp"}


@dataclass
class Settings:
    mode: str = MODE_BOTH
    target_lufs: float = -23.0
    true_peak: float = -3.0  # dBTP ceiling
    tolerance_lu: float = 0.5  # conformance tolerance for loudness
    attack_ms: float = 2.0
    release_ms: float = 100.0
    clip: bool = True  # hard-clip whatever the limiter lets through
    dual_mono: bool = False  # measure mono files as dual mono (+3 dB)
    pairing: str = PAIRING_AUTO  # how audio tracks are grouped into programmes (see programs.py)
    output_dir: str = ""  # empty = next to the source file
    suffix: str = "_r128"
    overwrite: bool = False

    @property
    def uses_loudness(self) -> bool:
        return self.mode in (MODE_BOTH, MODE_LOUDNESS)

    @property
    def uses_limiter(self) -> bool:
        return self.mode in (MODE_BOTH, MODE_LIMIT)

    def loudness_ok(self, r: LoudnessResult) -> bool:
        return r.is_silent or abs(r.integrated - self.target_lufs) <= self.tolerance_lu + 1e-9

    def peak_ok(self, r: LoudnessResult) -> bool:
        return not (r.true_peak > self.true_peak + 1e-9)

    def conforms(self, r: LoudnessResult) -> bool:
        """Full compliance: loudness on target and true peak under the ceiling."""
        return self.loudness_ok(r) and self.peak_ok(r)

    def file_conforms(self, results: dict[int, LoudnessResult]) -> bool:
        """A file conforms when every audible programme conforms. Silent programmes
        (e.g. unused tracks 3-8 of a broadcast MXF) are ignored, but at least one
        programme must carry sound."""
        audible = [r for r in results.values() if not r.is_silent]
        return bool(audible) and all(self.conforms(r) for r in audible)

    def file_goals_met(self, results: dict[int, LoudnessResult]) -> bool:
        audible = [r for r in results.values() if not r.is_silent]
        return bool(audible) and all(self.goals_met(r) for r in audible)

    def goals_met(self, r: LoudnessResult) -> bool:
        """Did processing in the selected mode achieve what that mode aims for?"""
        return (not self.uses_loudness or self.loudness_ok(r)) and (not self.uses_limiter or self.peak_ok(r))


@dataclass
class StreamPlan:
    gain_db: float = 0.0
    limiter: bool = False
    ceiling_db: float = -1.0  # internal limiter ceiling (may go below the target to absorb codec overshoot)
    clip_db: Optional[float] = None  # hard-clip level, None = no clipper
    tp_corrections: int = 0  # how often the ceiling had to be lowered (escalates the step)

    @property
    def is_noop(self) -> bool:
        return abs(self.gain_db) < 0.005 and not self.limiter and self.clip_db is None

    def describe(self) -> str:
        if self.is_noop:
            return "unchanged (stream copied)"
        bits = []
        if abs(self.gain_db) >= 0.005:
            bits.append(f"gain {self.gain_db:+.2f} dB")
        if self.limiter:
            bits.append(f"true-peak limiter at {self.ceiling_db:.2f} dBTP")
        if self.clip_db is not None:
            bits.append(f"hard clip at {self.clip_db:.2f} dB")
        return ", ".join(bits)


@dataclass
class FileJob:
    path: str
    info: Optional[MediaInfo] = None
    programs: list[Program] = field(default_factory=list)  # results/plans are keyed by Program.key
    before: dict[int, LoudnessResult] = field(default_factory=dict)
    output_path: str = ""
    after: dict[int, LoudnessResult] = field(default_factory=dict)
    plans: dict[int, StreamPlan] = field(default_factory=dict)
    passes: int = 0
    notes: list[str] = field(default_factory=list)
    error: str = ""
    video_scan: Optional[Any] = None  # esscan.EsScanResult of the MPEG-2 video bitstream
    format_report: Optional[Any] = None  # formatcheck.FormatReport against the chosen profile
    output_report: Optional[Any] = None  # formatcheck.FormatReport of the exported file against its target


ProgressFn = Callable[[float, str], None]


def _lin(db: float) -> float:
    return 10 ** (db / 20)


def analyze(job: FileJob, settings: Settings, progress: Optional[ProgressFn] = None,
            cancel: Optional[threading.Event] = None) -> FileJob:
    job.info = probe(job.path)
    audio = job.info.audio_streams
    if not audio:
        raise FFmpegError("the file contains no audio stream")
    job.programs = build_programs(audio, settings.pairing)
    if progress:
        progress(0.0, "Measuring")
    job.before = measure_programs(
        job, settings, {},
        on_progress=(lambda f: progress(f, "Measuring")) if progress else None, cancel=cancel)
    return job


def measure_programs(job: FileJob, settings: Settings, chains: dict[int, str], path: Optional[str] = None,
                     only: Optional[list[int]] = None, on_progress=None, cancel=None, programs=None,
                     audio_info: Optional[MediaInfo] = None, control=None) -> dict[int, LoudnessResult]:
    """Measure programmes of *path* (default: the source), optionally through processing chains.

    *programs* / *audio_info* describe a file whose audio layout differs from the source
    (an export in another format)."""
    assert job.info is not None
    audio = {s.type_index: s for s in (audio_info or job.info).audio_streams}
    progs = [p for p in (programs if programs is not None else job.programs) if only is None or p.key in only]
    outputs = {}
    for p in progs:  # one filter graph per programme, so they are measured in parallel
        frags, labels = input_graph([p], audio, tag=f"p{p.key}_")
        outputs[p.key] = (frags, labels[p.key], chains.get(p.key, ""))
    dual = [p.key for p in progs if settings.dual_mono and p.is_mono]
    return measure_graph(path or job.path, outputs, duration=job.info.duration, dual_mono=dual,
                         on_progress=on_progress, cancel=cancel, control=control)


def program_label(job: FileJob, key: int) -> str:
    for p in job.programs:
        if p.key == key:
            return p.label
    return f"#{key}"


def oversample_factor(sample_rate: int) -> int:
    if sample_rate <= 0:
        return 4
    if sample_rate <= 50000:
        return 4
    if sample_rate <= 100000:
        return 2
    return 1


def build_chain(sample_rate: int, plan: StreamPlan, settings: Settings) -> str:
    """ffmpeg audio filter chain implementing a programme plan ('' = nothing to do)."""
    f: list[str] = []
    if abs(plan.gain_db) >= 0.005:
        f.append(f"volume={plan.gain_db:.4f}dB:precision=double")
    if plan.limiter:
        sr = sample_rate or 48000
        os_factor = oversample_factor(sr)
        # True peak is approximated by limiting (and clipping) the oversampled signal.
        if os_factor > 1:
            f.append(f"aresample={sr * os_factor}")
        lim = _lin(max(plan.ceiling_db, MIN_CEILING))
        f.append(
            f"alimiter=limit={lim:.6f}:attack={settings.attack_ms:g}:release={settings.release_ms:g}"
            ":level=false:latency=true"
        )
        if plan.clip_db is not None:
            f.append(f"asoftclip=type=hard:threshold={_lin(min(plan.clip_db, 0.0)):.6f}")
        if os_factor > 1:
            f.append(f"aresample={sr}")
    elif plan.clip_db is not None:
        f.append(f"asoftclip=type=hard:threshold={_lin(min(plan.clip_db, 0.0)):.6f}")
    return ",".join(f)


def initial_plan(before: LoudnessResult, settings: Settings) -> tuple[StreamPlan, list[str]]:
    notes: list[str] = []
    plan = StreamPlan(ceiling_db=settings.true_peak)
    if settings.uses_loudness:
        if before.is_silent:
            notes.append("silent - left unchanged and ignored for conformance")
        else:
            plan.gain_db = settings.target_lufs - before.integrated
    predicted_peak = before.true_peak + plan.gain_db
    if settings.uses_limiter:
        if predicted_peak > settings.true_peak:
            plan.limiter = True
            if settings.clip:
                plan.clip_db = settings.true_peak
    elif settings.clip and before.sample_peak + plan.gain_db > 0.0:
        # Loudness-only: the gain pushes samples past full scale, clip them there.
        plan.clip_db = 0.0
        notes.append(
            f"gain pushes peaks to {before.sample_peak + plan.gain_db:+.1f} dBFS - hard clipping at 0 dBFS"
        )
    if settings.mode == MODE_LOUDNESS and predicted_peak > settings.true_peak:
        notes.append(
            f"true peak will be about {predicted_peak:+.1f} dBTP, above the {settings.true_peak:.1f} dBTP ceiling "
            "(limiter is off in this mode)"
        )
    return plan, notes


def output_path_for(path: str, settings: Settings, ext: Optional[str] = None) -> str:
    src = Path(path)
    ext = ext or src.suffix
    out_dir = Path(settings.output_dir) if settings.output_dir else src.parent
    out = out_dir / f"{src.stem}{settings.suffix}{ext}"
    if not settings.overwrite:
        n = 1
        while out.exists():
            out = out_dir / f"{src.stem}{settings.suffix} ({n}){ext}"
            n += 1
    if out.resolve() == src.resolve():
        raise FFmpegError("output would overwrite the source file - choose a suffix or another folder")
    return str(out)


def _encoder_args(o: int, st: StreamInfo) -> list[str]:
    codec = st.codec_name
    enc = ENCODER_FOR.get(codec, codec)
    if not enc or not has_encoder(enc):
        raise FFmpegError(f"no encoder available for audio codec '{codec}' - cannot export in the same format")
    args = [f"-c:{o}", enc]
    if enc in EXPERIMENTAL:
        args += ["-strict", "-2"]
    if st.sample_rate:
        args += [f"-ar:{o}", str(st.sample_rate)]
    lossless = codec.startswith("pcm_") or codec in LOSSLESS
    if not lossless and st.bit_rate:
        args += [f"-b:{o}", str(st.bit_rate)]
    if codec in ("flac", "alac", "wavpack") and st.sample_fmt:
        fmt = st.sample_fmt
        if codec == "alac":
            fmt = fmt if fmt.endswith("p") else fmt + "p"
        args += [f"-sample_fmt:{o}", fmt]
        if st.bits_per_raw_sample:
            args += [f"-bits_per_raw_sample:{o}", str(st.bits_per_raw_sample)]
    return args


def _disposition(st: StreamInfo) -> str:
    flags = [k for k, v in st.disposition.items() if v]
    return "+".join(flags) if flags else "0"


def _stream_groups(progs: list[Program]) -> list[list[Program]]:
    """Split programmes into groups that share no audio stream (connected components)."""
    groups: list[tuple[set[int], list[Program]]] = []
    for p in progs:
        streams = set(p.streams)
        hit = [g for g in groups if g[0] & streams]
        merged = (streams.union(*(g[0] for g in hit)), [q for g in hit for q in g[1]] + [p])
        groups = [g for g in groups if not any(g is h for h in hit)] + [merged]
    return [sorted(g[1], key=lambda p: p.key) for g in groups]


def _join_chain(*parts: str) -> str:
    return ",".join(p for p in parts if p)


def _layout_name(n: int) -> str:
    return {1: "mono", 2: "stereo"}.get(n, f"{n}c")


def _export_target(job: FileJob, settings: Settings, out_path: str, chains: dict[int, str], tplan,
                   on_time, cancel, control) -> None:
    """Write *job* in the target format of *tplan* (transcode.OutputPlan)."""
    assert job.info is not None
    info = job.info
    audio = {s.type_index: s for s in info.audio_streams}
    tmp = str(Path(out_path).with_name(f".{Path(out_path).stem}.partial{Path(out_path).suffix}"))
    placed = [p for p in job.programs if p.key in tplan.placed]
    frags, labels = input_graph(placed, audio, tag="i_")
    graph = list(frags)
    uses = {k: sum(1 for t in tplan.tracks if t.programme == k) for k in tplan.placed}
    pool: dict[int, list[str]] = {}
    for p in placed:
        q = f"[q{p.key}]"
        graph.append(f"{labels[p.key]}{chains.get(p.key) or 'anull'}{q}")
        n = uses[p.key]
        if n == 1:
            pool[p.key] = [q]
        else:
            outs = [f"[q{p.key}_{j}]" for j in range(n)]
            graph.append(f"{q}asplit={n}{''.join(outs)}")
            pool[p.key] = outs
    samples = int(round((info.duration or 0) * tplan.sample_rate))
    track_labels: list[str] = []
    prog_by_key = {p.key: p for p in placed}
    for i, t in enumerate(tplan.tracks):
        lbl = f"[t{i}]"
        if t.programme is None:
            graph.append(f"anullsrc=r={tplan.sample_rate}:cl={_layout_name(t.width)},atrim=end_sample={samples}{lbl}")
        else:
            src = pool[t.programme].pop(0)
            p = prog_by_key[t.programme]
            if t.channels == list(range(p.channels)) and t.width == p.channels:
                graph.append(f"{src}anull{lbl}")
            else:
                chans = t.channels + [t.channels[-1]] * (t.width - len(t.channels))
                mapping = "|".join(f"c{o}=c{c}" for o, c in enumerate(chans))
                graph.append(f"{src}pan={_layout_name(t.width)}|{mapping}{lbl}")
        track_labels.append(lbl)
    args = ["-y", "-i", info.path]
    if tplan.tracks:
        args += ["-filter_complex", ";".join(graph)]
    if tplan.video_index is not None:
        args += ["-map", f"0:{tplan.video_index}"]
        if tplan.video_copy:
            args += ["-c:v", "copy"]
        else:
            if tplan.video_filter:
                args += ["-filter:v", tplan.video_filter]
            args += tplan.video_args
    for lbl in track_labels:
        args += ["-map", lbl]
    if track_labels:
        args += tplan.audio_args
    if tplan.timecode:
        args += ["-timecode", tplan.timecode]
    args += ["-map_metadata", "0", "-map_chapters", "-1", "-max_muxing_queue_size", "4096"]
    if tplan.extension in (".wav", ".bwf"):
        args += ["-rf64", "auto"]
    args.append(tmp)
    try:
        run_ffmpeg(args, on_time=on_time, cancel=cancel, control=control)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _export_once(job: FileJob, settings: Settings, out_path: str, on_time, cancel, control=None) -> None:
    assert job.info is not None
    info = job.info
    audio = {s.type_index: s for s in info.audio_streams}
    tmp = str(Path(out_path).with_name(f".{Path(out_path).stem}.partial{Path(out_path).suffix}"))
    chains = {p.key: build_chain(p.sample_rate, job.plans[p.key], settings) for p in job.programs}
    # Streams that change, closed over programmes: a programme spanning several streams
    # (a mono pair) or a stream feeding several programmes (channel pairs) is rebuilt as a whole.
    touched = {k for p in job.programs if chains[p.key] for k in p.streams}
    progs: list[Program] = []
    while touched:
        progs = [p for p in job.programs if any(k in touched for k in p.streams)]
        grown = touched | {k for p in progs for k in p.streams}
        if grown == touched:
            break
        touched = grown
    # One filter graph per group of programmes sharing streams: ffmpeg runs each graph in
    # its own thread, so e.g. the four pairs of an 8-track MXF are limited in parallel.
    graphs: list[str] = []
    stream_out: dict[int, str] = {}
    for n, group in enumerate(_stream_groups(progs)):
        frags, labels = input_graph(group, audio, tag=f"i{n}_")
        graph = list(frags)
        processed: dict[int, str] = {}
        for p in group:
            new = f"[q{p.key}]"
            graph.append(f"{labels[p.key]}{chains[p.key] or 'anull'}{new}")
            processed[p.key] = new
        frags, outs = output_graph(group, processed, audio, tag=f"o{n}_")
        graphs.append(";".join(graph + frags))
        stream_out.update(outs)
    maps: list[str] = []
    codec_args: list[str] = []
    for o, st in enumerate(info.streams):
        if st.codec_type == "audio" and st.type_index in stream_out:
            maps += ["-map", stream_out[st.type_index]]
            codec_args += _encoder_args(o, st)
            codec_args += [f"-map_metadata:s:{o}", f"0:s:{st.index}", f"-disposition:{o}", _disposition(st)]
        else:
            maps += ["-map", f"0:{st.index}"]
            codec_args += [f"-c:{o}", "copy"]
    args = ["-y", "-i", info.path]
    for g in graphs:
        args += ["-filter_complex", g]
    args += maps + codec_args + ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096"]
    if Path(out_path).suffix.lower() in (".wav", ".bwf"):
        args += ["-rf64", "auto", "-write_bext", "1"]
    args.append(tmp)
    try:
        run_ffmpeg(args, on_time=on_time, cancel=cancel, control=control)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def export(job: FileJob, settings: Settings, progress: Optional[ProgressFn] = None,
           cancel: Optional[threading.Event] = None, max_passes: int = 4, target=None,
           control=None) -> FileJob:
    """Process *job* (already analysed) and write a conformed copy.

    The copy has the source's own format, or - with *target* (a format profile) - that
    profile's format (see :mod:`transcode`)."""
    if job.info is None or not job.before:
        analyze(job, settings, progress, cancel)
    assert job.info is not None
    info = job.info
    if not job.programs:
        job.programs = build_programs(info.audio_streams, settings.pairing)
    tplan = None
    if target is not None:
        from .transcode import plan_output
        tplan = plan_output(info, job.programs, target, job.video_scan)
    keys = [p.key for p in job.programs if tplan is None or p.key in tplan.placed]
    rates = {p.key: (tplan.sample_rate if tplan else p.sample_rate) for p in job.programs}
    pre = {p.key: (f"aresample={tplan.sample_rate}" if tplan and p.sample_rate and p.sample_rate != tplan.sample_rate
                   else "") for p in job.programs}
    dur = info.duration or 0.0
    job.notes = list(tplan.notes) if tplan else []
    job.plans = {}
    for k in keys:
        plan, notes = initial_plan(job.before[k], settings)
        job.plans[k] = plan
        job.notes += [f"{program_label(job, k)}: {n}" for n in notes]

    def report(frac: float, text: str) -> None:
        if progress:
            progress(max(0.0, min(1.0, frac)), text)

    # 1) Calibrate limited streams without writing files: limiting lowers loudness, and
    #    downsampling after the oversampled limiter can leave small inter-sample overs.
    if settings.uses_limiter:
        for it in range(CALIBRATION_PASSES):
            todo = {k: p for k, p in job.plans.items() if p.limiter}
            if not todo:
                break
            chains = {k: _join_chain(pre[k], build_chain(rates[k], p, settings)) for k, p in todo.items()}
            res = measure_programs(
                job, settings, chains, only=list(todo),
                on_progress=lambda f, it=it: report(
                    CALIBRATION_SHARE * (it + f) / CALIBRATION_PASSES, f"Calibrating limiter (pass {it + 1})"),
                cancel=cancel, control=control,
            )
            changed = False
            for k, r in res.items():
                if _correct(todo[k], r, settings, loudness_precision=0.05):
                    changed = True
            if not changed:
                break

    # 2) Export, verify, and correct (lossy codecs may overshoot the true-peak ceiling).
    out_path = output_path_for(job.path, settings, tplan.extension if tplan else None)
    job.output_path = out_path
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    base = CALIBRATION_SHARE if any(p.limiter for p in job.plans.values()) else 0.0
    span = (1.0 - base) / (max_passes + 1)  # +1 for a possible "restore best pass" export
    history: dict[int, list[tuple[float, float, float]]] = {k: [] for k in keys}
    best: Optional[tuple[float, dict[int, StreamPlan], dict[int, LoudnessResult]]] = None
    precision = min(0.1, settings.tolerance_lu)

    def run_pass(p: int, label: str) -> None:
        lo = base + span * p

        def on_time(t: float) -> None:
            if dur:
                report(lo + span * 0.6 * min(1.0, t / dur), f"{label} (pass {p + 1})")

        if tplan is None:
            _export_once(job, settings, out_path, on_time, cancel, control)
            progs, out_info = None, None
        else:
            chains = {k: _join_chain(pre[k], build_chain(rates[k], job.plans[k], settings)) for k in keys}
            _export_target(job, settings, out_path, chains, tplan, on_time, cancel, control)
            out_info = probe(out_path, cancel=cancel, control=control)
            progs = tplan.output_programs(job.programs)
        job.after = measure_programs(
            job, settings, {}, path=out_path,
            on_progress=lambda f: report(lo + span * (0.6 + 0.4 * f), f"Verifying (pass {p + 1})"),
            cancel=cancel, programs=progs, audio_info=out_info, control=control,
        )

    for plan in job.plans.values():
        plan.tp_corrections = 0
    for p in range(max_passes):
        job.passes = p + 1
        run_pass(p, "Exporting")
        score = _score(job.after, settings)
        if best is None or score < best[0] - 1e-9:
            best = (score, copy.deepcopy(job.plans), dict(job.after))
        if p == max_passes - 1:
            break
        retry = False
        for k in keys:
            plan, r = job.plans[k], job.after[k]
            history[k].append((plan.gain_db, plan.ceiling_db, r.integrated))
            if _correct(plan, r, settings, precision, _slope(history[k])):
                retry = True
        if not retry:
            break
    if best is not None and _score(job.after, settings) > best[0] + 1e-9:
        # Codecs are not always linear; fall back to the best result seen.
        job.plans = best[1]
        job.passes += 1
        run_pass(max_passes, "Restoring best pass")
    for k in keys:
        a = job.after.get(k)
        if a is None or a.is_silent:
            continue
        if settings.uses_limiter and not settings.peak_ok(a):
            job.notes.append(f"{program_label(job, k)}: true peak {a.true_peak:.1f} dBTP still above ceiling")
        if settings.uses_loudness and not settings.loudness_ok(a):
            job.notes.append(f"{program_label(job, k)}: loudness {a.integrated:.1f} LUFS outside tolerance")
    report(1.0, "Done")
    return job


def _slope(hist: list[tuple[float, float, float]]) -> float:
    """Observed d(loudness)/d(gain) from the last two passes (1.0 if unknown)."""
    if len(hist) >= 2:
        (g1, c1, i1), (g2, c2, i2) = hist[-2], hist[-1]
        if abs(c1 - c2) < 1e-6 and abs(g2 - g1) > 0.05 and math.isfinite(i1) and math.isfinite(i2):
            return min(2.0, max(0.5, (i2 - i1) / (g2 - g1)))
    return 1.0


def _score(results: dict[int, LoudnessResult], settings: Settings) -> float:
    """Lower is better: worst loudness error plus heavily weighted true-peak overs."""
    worst = 0.0
    for r in results.values():
        e = 0.0
        if settings.uses_loudness and not r.is_silent:
            e += abs(settings.target_lufs - r.integrated)
        if settings.uses_limiter and r.true_peak > settings.true_peak:
            e += 10 * (r.true_peak - settings.true_peak)
        worst = max(worst, e)
    return worst


def _correct(plan: StreamPlan, r: LoudnessResult, settings: Settings, loudness_precision: float,
             slope: float = 1.0) -> bool:
    """Adjust *plan* from a measurement of its result. Returns True if anything changed."""
    changed = False
    if settings.uses_limiter and not settings.peak_ok(r):
        over = r.true_peak - settings.true_peak
        if not plan.limiter:
            plan.limiter = True
            plan.ceiling_db = settings.true_peak
        plan.tp_corrections += 1
        # Codecs add overshoot that does not shrink 1:1 with the ceiling: escalate the step.
        new = max(MIN_CEILING, plan.ceiling_db - (over + 0.1) * plan.tp_corrections)
        if new < plan.ceiling_db:
            plan.ceiling_db = new
            if settings.clip:
                plan.clip_db = new
            changed = True
    if settings.uses_loudness and not r.is_silent:
        err = settings.target_lufs - r.integrated
        if abs(err) > loudness_precision + 1e-9:
            plan.gain_db += err / slope
            changed = True
    return changed


def fmt_db(v: float, unit: str = "") -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    if v == float("-inf"):
        return "-inf" + (f" {unit}" if unit else "")
    return f"{v:.1f}" + (f" {unit}" if unit else "")
