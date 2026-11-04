"""Conforming loudness / true peak and exporting in the original format."""
from __future__ import annotations

import copy
import math
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .analysis import LoudnessResult, measure
from .ffmpeg import FFmpegError, has_encoder, run_ffmpeg
from .probe import MediaInfo, StreamInfo, probe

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
    true_peak: float = -1.0  # dBTP ceiling
    tolerance_lu: float = 0.5  # conformance tolerance for loudness
    attack_ms: float = 2.0
    release_ms: float = 100.0
    clip: bool = True  # hard-clip whatever the limiter lets through
    dual_mono: bool = False  # measure mono files as dual mono (+3 dB)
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
    before: dict[int, LoudnessResult] = field(default_factory=dict)
    output_path: str = ""
    after: dict[int, LoudnessResult] = field(default_factory=dict)
    plans: dict[int, StreamPlan] = field(default_factory=dict)
    passes: int = 0
    notes: list[str] = field(default_factory=list)
    error: str = ""


ProgressFn = Callable[[float, str], None]


def _lin(db: float) -> float:
    return 10 ** (db / 20)


def analyze(job: FileJob, settings: Settings, progress: Optional[ProgressFn] = None,
            cancel: Optional[threading.Event] = None) -> FileJob:
    job.info = probe(job.path)
    audio = job.info.audio_streams
    if not audio:
        raise FFmpegError("the file contains no audio stream")
    if progress:
        progress(0.0, "Measuring")
    job.before = measure(
        job.path,
        [s.type_index for s in audio],
        duration=job.info.duration,
        dual_mono_streams=_dual_mono(audio, settings),
        on_progress=(lambda f: progress(f, "Measuring")) if progress else None,
        cancel=cancel,
    )
    return job


def _dual_mono(audio: list[StreamInfo], settings: Settings) -> list[int]:
    return [s.type_index for s in audio if settings.dual_mono and s.channels == 1]


def oversample_factor(sample_rate: int) -> int:
    if sample_rate <= 0:
        return 4
    if sample_rate <= 50000:
        return 4
    if sample_rate <= 100000:
        return 2
    return 1


def build_chain(stream: StreamInfo, plan: StreamPlan, settings: Settings) -> str:
    """ffmpeg audio filter chain implementing a stream plan ('' = nothing to do)."""
    f: list[str] = []
    if abs(plan.gain_db) >= 0.005:
        f.append(f"volume={plan.gain_db:.4f}dB:precision=double")
    if plan.limiter:
        sr = stream.sample_rate or 48000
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
            notes.append("stream is silent - loudness cannot be normalised")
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


def output_path_for(path: str, settings: Settings) -> str:
    src = Path(path)
    out_dir = Path(settings.output_dir) if settings.output_dir else src.parent
    out = out_dir / f"{src.stem}{settings.suffix}{src.suffix}"
    if not settings.overwrite:
        n = 1
        while out.exists():
            out = out_dir / f"{src.stem}{settings.suffix} ({n}){src.suffix}"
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


def _export_once(job: FileJob, settings: Settings, out_path: str, on_time, cancel) -> None:
    assert job.info is not None
    info = job.info
    tmp = str(Path(out_path).with_name(f".{Path(out_path).stem}.partial{Path(out_path).suffix}"))
    graph: list[str] = []
    maps: list[str] = []
    codec_args: list[str] = []
    for o, st in enumerate(info.streams):
        plan = job.plans.get(st.type_index) if st.codec_type == "audio" else None
        chain = build_chain(st, plan, settings) if plan else ""
        if chain:
            graph.append(f"[0:a:{st.type_index}]{chain}[p{st.type_index}]")
            maps += ["-map", f"[p{st.type_index}]"]
            codec_args += _encoder_args(o, st)
            codec_args += [f"-map_metadata:s:{o}", f"0:s:{st.index}", f"-disposition:{o}", _disposition(st)]
        else:
            maps += ["-map", f"0:{st.index}"]
            codec_args += [f"-c:{o}", "copy"]
    args = ["-y", "-i", info.path]
    if graph:
        args += ["-filter_complex", ";".join(graph)]
    args += maps + codec_args + ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096"]
    if Path(out_path).suffix.lower() in (".wav", ".bwf"):
        args += ["-rf64", "auto", "-write_bext", "1"]
    args.append(tmp)
    try:
        run_ffmpeg(args, on_time=on_time, cancel=cancel)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def export(job: FileJob, settings: Settings, progress: Optional[ProgressFn] = None,
           cancel: Optional[threading.Event] = None, max_passes: int = 4) -> FileJob:
    """Process *job* (already analysed) and write a conformed copy in the same format."""
    if job.info is None or not job.before:
        analyze(job, settings, progress, cancel)
    assert job.info is not None
    info = job.info
    audio = info.audio_streams
    dur = info.duration or 0.0
    job.notes = []
    job.plans = {}
    for st in audio:
        plan, notes = initial_plan(job.before[st.type_index], settings)
        job.plans[st.type_index] = plan
        job.notes += [f"audio #{st.type_index}: {n}" for n in notes]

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
            chains = {k: build_chain(audio_by_index(audio, k), p, settings) for k, p in todo.items()}
            res = measure(
                info.path, chains, duration=dur, dual_mono_streams=_dual_mono(audio, settings),
                on_progress=lambda f, it=it: report(
                    CALIBRATION_SHARE * (it + f) / CALIBRATION_PASSES, f"Calibrating limiter (pass {it + 1})"),
                cancel=cancel,
            )
            changed = False
            for k, r in res.items():
                if _correct(todo[k], r, settings, loudness_precision=0.05):
                    changed = True
            if not changed:
                break

    # 2) Export, verify, and correct (lossy codecs may overshoot the true-peak ceiling).
    out_path = output_path_for(job.path, settings)
    job.output_path = out_path
    base = CALIBRATION_SHARE if any(p.limiter for p in job.plans.values()) else 0.0
    span = (1.0 - base) / (max_passes + 1)  # +1 for a possible "restore best pass" export
    history: dict[int, list[tuple[float, float, float]]] = {st.type_index: [] for st in audio}
    best: Optional[tuple[float, dict[int, StreamPlan], dict[int, LoudnessResult]]] = None
    precision = min(0.1, settings.tolerance_lu)

    def run_pass(p: int, label: str) -> None:
        lo = base + span * p

        def on_time(t: float) -> None:
            if dur:
                report(lo + span * 0.6 * min(1.0, t / dur), f"{label} (pass {p + 1})")

        _export_once(job, settings, out_path, on_time, cancel)
        job.after = measure(
            out_path, [s.type_index for s in audio], duration=dur,
            dual_mono_streams=_dual_mono(audio, settings),
            on_progress=lambda f: report(lo + span * (0.6 + 0.4 * f), f"Verifying (pass {p + 1})"),
            cancel=cancel,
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
        for st in audio:
            k = st.type_index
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
    for st in audio:
        a = job.after.get(st.type_index)
        if a is None:
            continue
        if settings.uses_limiter and not settings.peak_ok(a):
            job.notes.append(f"audio #{st.type_index}: true peak {a.true_peak:.1f} dBTP still above ceiling")
        if settings.uses_loudness and not settings.loudness_ok(a):
            job.notes.append(f"audio #{st.type_index}: loudness {a.integrated:.1f} LUFS outside tolerance")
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


def audio_by_index(audio: list[StreamInfo], k: int) -> StreamInfo:
    for s in audio:
        if s.type_index == k:
            return s
    raise KeyError(k)


def fmt_db(v: float, unit: str = "") -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    if v == float("-inf"):
        return "-inf" + (f" {unit}" if unit else "")
    return f"{v:.1f}" + (f" {unit}" if unit else "")
