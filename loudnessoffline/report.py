"""Human-readable and machine-readable reports."""
from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import Iterable

from . import __version__
from .analysis import LoudnessResult
from .processing import MODES, FileJob, Settings, fmt_db


def fmt_duration(sec) -> str:
    if sec is None or not math.isfinite(sec):
        return "–"
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):d}:{int(m):02d}:{s:06.3f}" if h else f"{int(m):d}:{s:06.3f}"


def fmt_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return str(n)


def loudness_lines(r: LoudnessResult, settings: Settings, indent: str = "    ") -> list[str]:
    if r.is_silent:
        return [indent + "Silent (no signal above the -70 LUFS gate) - ignored for conformance"]
    lo = "OK" if settings.loudness_ok(r) else f"{r.integrated - settings.target_lufs:+.1f} LU off target"
    tp = "OK" if settings.peak_ok(r) else f"{r.true_peak - settings.true_peak:+.1f} dB over ceiling"
    chan = ", ".join(fmt_db(x) for x in r.channel_true_peaks)
    lines = [
        f"Integrated loudness : {fmt_db(r.integrated, 'LUFS'):>12}   [{lo}]",
        f"Loudness range (LRA): {fmt_db(r.lra, 'LU'):>12}   ({fmt_db(r.lra_low)} … {fmt_db(r.lra_high)} LUFS)",
        f"True peak           : {fmt_db(r.true_peak, 'dBTP'):>12}   [{tp}]",
        f"Sample peak         : {fmt_db(r.sample_peak, 'dBFS'):>12}",
        f"Max momentary       : {fmt_db(r.max_momentary, 'LUFS'):>12}",
        f"Max short-term      : {fmt_db(r.max_short_term, 'LUFS'):>12}",
        f"PLR                 : {fmt_db(r.plr(), 'LU'):>12}",
    ]
    if chan:
        lines.append(f"True peak / channel : {chan} dBTP")
    return [indent + l for l in lines]


def settings_line(settings: Settings) -> str:
    return (
        f"Target {settings.target_lufs:.1f} LUFS (±{settings.tolerance_lu:g} LU), "
        f"true-peak ceiling {settings.true_peak:.1f} dBTP"
    )


def text_report(job: FileJob, settings: Settings) -> str:
    out: list[str] = [job.path]
    info = job.info
    if job.error:
        out.append(f"  ERROR: {job.error}")
    if info:
        out.append(
            f"  Format: {info.format_long_name or info.format_name}   Duration: {fmt_duration(info.duration)}"
            + (f"   Size: {fmt_size(info.size)}" if info.size else "")
        )
        for st in info.streams:
            out.append(f"  Stream {st.label()}")
    out.append(f"  {settings_line(settings)}")
    if job.before:
        verdict = "CONFORMS" if settings.file_conforms(job.before) else "DOES NOT CONFORM"
        out.append(f"  Source: {verdict}")
    if job.after:
        verdict = "CONFORMS" if settings.file_conforms(job.after) else "DOES NOT CONFORM"
        out.append(f"  Output: {verdict}")
    audio = {s.type_index: s for s in info.audio_streams} if info else {}
    for prog in job.programs:
        k = prog.key
        head = f"  Programme {prog.label} ({prog.describe(audio)})"
        if k in job.before:
            out.append(f"{head} - source:")
            out += loudness_lines(job.before[k], settings)
        if k in job.after:
            plan = job.plans.get(k)
            out.append(f"{head} - output ({MODES.get(settings.mode, settings.mode)}):")
            if plan:
                out.append(f"    Processing          : {plan.describe()}")
            out += loudness_lines(job.after[k], settings)
    if job.output_path and job.after:
        out.append(f"  Output: {job.output_path}  ({job.passes} pass{'es' if job.passes != 1 else ''})")
    for n in job.notes:
        out.append(f"  Note: {n}")
    return "\n".join(out)


def job_dict(job: FileJob, settings: Settings) -> dict:
    info = job.info
    audio = {s.type_index: s for s in info.audio_streams} if info else {}
    programmes = []
    for prog in job.programs:
        k = prog.key
        b, a = job.before.get(k), job.after.get(k)
        programmes.append({
            "programme": prog.label,
            "sources": [
                {"audio_stream": s.stream, "stream_index": audio[s.stream].index if s.stream in audio else None,
                 "channels": s.channels}
                for s in prog.sources
            ],
            "channels": prog.channels,
            "codec": audio[prog.sources[0].stream].codec_name if prog.sources[0].stream in audio else None,
            "silent": b.is_silent if b else None,
            "source": b.to_dict() if b else None,
            "source_conforms": (None if b.is_silent else settings.conforms(b)) if b else None,
            "processing": job.plans[k].describe() if k in job.plans else None,
            "output": a.to_dict() if a else None,
            "output_conforms": (None if a.is_silent else settings.conforms(a)) if a else None,
        })
    return {
        "file": job.path,
        "format": info.format_name if info else None,
        "duration": info.duration if info else None,
        "error": job.error or None,
        "conforms": settings.file_conforms(job.before) if job.before else None,
        "output_file": job.output_path or None,
        "output_conforms": settings.file_conforms(job.after) if job.after else None,
        "passes": job.passes or None,
        "notes": job.notes,
        "programmes": programmes,
    }


CSV_FIELDS = [
    "file", "file_conforms", "programme", "codec", "duration", "silent",
    "integrated_lufs", "lra_lu", "true_peak_dbtp", "sample_peak_dbfs", "max_momentary_lufs",
    "max_short_term_lufs", "conforms",
    "output_file", "out_integrated_lufs", "out_lra_lu", "out_true_peak_dbtp", "out_conforms", "error",
]


def _r(v):
    return "" if v is None or not math.isfinite(v) else f"{v:.1f}"


def write_report(jobs: Iterable[FileJob], settings: Settings, path: str) -> None:
    jobs = list(jobs)
    ext = Path(path).suffix.lower()
    if ext == ".json":
        data = {
            "generator": f"LoudnessOffline {__version__}",
            "standard": "EBU R128 / ITU-R BS.1770",
            "settings": {
                "mode": settings.mode,
                "target_lufs": settings.target_lufs,
                "true_peak_ceiling_dbtp": settings.true_peak,
                "tolerance_lu": settings.tolerance_lu,
                "dual_mono": settings.dual_mono,
                "pairing": settings.pairing,
            },
            "files": [job_dict(j, settings) for j in jobs],
        }
        Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    elif ext == ".csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
        w.writeheader()
        for j in jobs:
            audio = {st.type_index: st for st in j.info.audio_streams} if j.info else {}
            if not j.programs:
                w.writerow({"file": j.path, "error": j.error})
            fc = ("yes" if settings.file_conforms(j.after or j.before) else "no") if (j.after or j.before) else ""
            for prog in j.programs:
                k = prog.key
                b, a = j.before.get(k), j.after.get(k)
                st = audio.get(prog.sources[0].stream)
                w.writerow({
                    "file": j.path, "file_conforms": fc, "programme": prog.label,
                    "codec": st.codec_name if st else "",
                    "duration": f"{j.info.duration:.3f}" if j.info and j.info.duration else "",
                    "silent": ("yes" if b.is_silent else "no") if b else "",
                    "integrated_lufs": _r(b.integrated) if b else "", "lra_lu": _r(b.lra) if b else "",
                    "true_peak_dbtp": _r(b.true_peak) if b else "", "sample_peak_dbfs": _r(b.sample_peak) if b else "",
                    "max_momentary_lufs": _r(b.max_momentary) if b else "",
                    "max_short_term_lufs": _r(b.max_short_term) if b else "",
                    "conforms": ("ignored" if b.is_silent else "yes" if settings.conforms(b) else "no") if b else "",
                    "output_file": j.output_path if a else "",
                    "out_integrated_lufs": _r(a.integrated) if a else "", "out_lra_lu": _r(a.lra) if a else "",
                    "out_true_peak_dbtp": _r(a.true_peak) if a else "",
                    "out_conforms": ("ignored" if a.is_silent else "yes" if settings.conforms(a) else "no") if a else "",
                    "error": j.error,
                })
        Path(path).write_text(buf.getvalue(), encoding="utf-8-sig", newline="")
    else:
        head = [f"LoudnessOffline {__version__} - EBU R128 loudness report", settings_line(settings), ""]
        body = "\n\n".join(text_report(j, settings) for j in jobs)
        Path(path).write_text("\n".join(head) + body + "\n", encoding="utf-8")
