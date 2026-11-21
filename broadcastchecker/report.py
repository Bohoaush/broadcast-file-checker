"""Human-readable and machine-readable reports."""
from __future__ import annotations

import csv
import io
import json
import math
from pathlib import Path
from typing import Iterable, Optional

from . import __version__

from .analysis import LoudnessResult, PeakEvent, peak_events
from .processing import MODES, FileJob, Settings, fmt_db
from .programs import Program
from .timecode import Timecode, make_timecode

TEXT_PEAK_LIMIT = 200  # passages listed per programme in text reports (all of them go to CSV/JSON)


def _write(path: str, text: str, encoding: str = "utf-8", newline: Optional[str] = None) -> None:
    """Write a report file, creating its folder if needed."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding=encoding, newline=newline) as f:
        f.write(text)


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


def fmt_time(sec: float) -> str:
    """Position in the file, always with hours: 0:01:23.400."""
    sec = max(0.0, float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):d}:{int(m):02d}:{s:06.3f}"


def job_timecode(job: FileJob) -> Optional[Timecode]:
    if job.info is None:
        return None
    return make_timecode(job.info.timecode, job.info.frame_rate)


def fmt_pos(sec: float, tc: Optional[Timecode]) -> str:
    return fmt_time(sec) + (f"  TC {tc.at(sec)}" if tc else "")


def peak_lines(r: LoudnessResult, settings: Settings, prog: Optional[Program], tc: Optional[Timecode],
               indent: str = "    ") -> list[str]:
    """Where the maximum true peak is, and every passage above the ceiling."""
    lines: list[str] = []
    name = (lambda ch: prog.channel_label(ch)) if prog else (lambda ch: f"ch{ch + 1}")
    loc = r.true_peak_location()
    if loc:
        lines.append(f"True peak position  : {fmt_pos(loc[0], tc)}  ({name(loc[1])})")
    events = peak_events(r, settings.true_peak)
    if not events:
        lines.append(f"Peaks over ceiling  : none above {settings.true_peak:.1f} dBTP")
        return [indent + l for l in lines]
    total = sum(e.duration for e in events)
    lines.append(f"Peaks over ceiling  : {len(events)} passage{'s' if len(events) != 1 else ''} above "
                 f"{settings.true_peak:.1f} dBTP, {total:.1f} s in total")
    width = len(str(len(events)))
    for i, e in enumerate(events[:TEXT_PEAK_LIMIT], 1):
        lines.append(
            f"  {i:>{width}}. {fmt_time(e.start)} – {fmt_time(e.end)}  max {e.peak:5.1f} dBTP at "
            f"{fmt_pos(e.peak_time, tc)}  {name(e.channel)}")
    if len(events) > TEXT_PEAK_LIMIT:
        lines.append(f"  … {len(events) - TEXT_PEAK_LIMIT} more (see the peak log CSV or JSON report)")
    return [indent + l for l in lines]


def loudness_lines(r: LoudnessResult, settings: Settings, indent: str = "    ",
                   prog: Optional[Program] = None, tc: Optional[Timecode] = None) -> list[str]:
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
    return [indent + l for l in lines] + peak_lines(r, settings, prog, tc, indent)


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
            + (f"   Timecode: {info.timecode}" if info.timecode else "")
        )
        for st in info.streams:
            out.append(f"  Stream {st.label()}")
    fr = job.format_report
    if fr is not None:
        out += format_lines(fr)
    out.append(f"  {settings_line(settings)}")
    if job.before:
        verdict = "CONFORMS" if settings.file_conforms(job.before) else "DOES NOT CONFORM"
        out.append(f"  Source: {verdict}")
    if job.after:
        verdict = "CONFORMS" if settings.file_conforms(job.after) else "DOES NOT CONFORM"
        out.append(f"  Output: {verdict}")
    audio = {s.type_index: s for s in info.audio_streams} if info else {}
    tc = job_timecode(job)
    for prog in job.programs:
        k = prog.key
        head = f"  Programme {prog.label} ({prog.describe(audio)})"
        if k in job.before:
            out.append(f"{head} - source:")
            out += loudness_lines(job.before[k], settings, prog=prog, tc=tc)
        if k in job.after:
            plan = job.plans.get(k)
            out.append(f"{head} - output ({MODES.get(settings.mode, settings.mode)}):")
            if plan:
                out.append(f"    Processing          : {plan.describe()}")
            out += loudness_lines(job.after[k], settings, prog=prog, tc=tc)
    if job.output_path and job.after:
        out.append(f"  Output: {job.output_path}  ({job.passes} pass{'es' if job.passes != 1 else ''})")
    if job.output_report is not None:
        out += ["  Output " + line.lstrip() if n == 0 else line
                for n, line in enumerate(format_lines(job.output_report))]
    for n in job.notes:
        out.append(f"  Note: {n}")
    return "\n".join(out)


STATUS_MARK = {"pass": "OK  ", "fail": "FAIL", "warn": "WARN", "info": "    ", "skip": "SKIP"}


def format_lines(fr, indent: str = "  ") -> list[str]:
    """The format check as text: verdict, then one line per check."""
    verdict = {"pass": "PASSED", "warn": "PASSED WITH WARNINGS", "fail": "FAILED"}[fr.verdict]
    lines = [f"{indent}Format check ({fr.profile_name}): {verdict}"]
    width = max((len(i.name) for i in fr.items), default=10)
    cat = ""
    for i in fr.items:
        if i.category != cat:
            cat = i.category
            lines.append(f"{indent}  {cat.capitalize()}:")
        exp = f"  (expected {i.expected})" if i.expected and i.status in ("fail", "warn") else ""
        det = f"  - {i.detail}" if i.detail else ""
        lines.append(f"{indent}    {STATUS_MARK.get(i.status, i.status)} {i.name:<{width}} : {i.actual}{exp}{det}")
    return lines


def _event_dicts(r: LoudnessResult, settings: Settings, prog: Program, tc: Optional[Timecode]) -> list[dict]:
    return [{
        "start": round(e.start, 3), "end": round(e.end, 3), "duration": round(e.duration, 3),
        "max_true_peak_dbtp": round(e.peak, 1), "max_time": round(e.peak_time, 3),
        "channel": prog.channel_label(e.channel),
        **({"start_timecode": tc.at(e.start), "max_timecode": tc.at(e.peak_time)} if tc else {}),
    } for e in peak_events(r, settings.true_peak)]


def _result_dict(r: LoudnessResult, settings: Settings, prog: Program, tc: Optional[Timecode]) -> dict:
    d = r.to_dict()
    loc = r.true_peak_location()
    if loc:
        d["true_peak_channel"] = prog.channel_label(loc[1])
        if tc:
            d["true_peak_timecode"] = tc.at(loc[0])
    d["peaks_over_ceiling"] = _event_dicts(r, settings, prog, tc)
    return d


def job_dict(job: FileJob, settings: Settings) -> dict:
    info = job.info
    audio = {s.type_index: s for s in info.audio_streams} if info else {}
    tc = job_timecode(job)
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
            "source": _result_dict(b, settings, prog, tc) if b else None,
            "source_conforms": (None if b.is_silent else settings.conforms(b)) if b else None,
            "processing": job.plans[k].describe() if k in job.plans else None,
            "output": _result_dict(a, settings, prog, tc) if a else None,
            "output_conforms": (None if a.is_silent else settings.conforms(a)) if a else None,
        })
    return {
        "file": job.path,
        "format": info.format_name if info else None,
        "duration": info.duration if info else None,
        "timecode": (info.timecode or None) if info else None,
        "error": job.error or None,
        "conforms": settings.file_conforms(job.before) if job.before else None,
        "output_file": job.output_path or None,
        "output_conforms": settings.file_conforms(job.after) if job.after else None,
        "passes": job.passes or None,
        "notes": job.notes,
        "format_check": job.format_report.to_dict() if job.format_report is not None else None,
        "output_format_check": job.output_report.to_dict() if job.output_report is not None else None,
        "video_scan": job.video_scan.to_dict() if job.video_scan is not None else None,
        "streams": [{"index": s.index, "type": s.codec_type, "codec": s.codec_name, "description": s.describe(),
                     "language": s.language or None, "title": s.title or None} for s in info.streams] if info else [],
        "programmes": programmes,
    }


CSV_FIELDS = [
    "file", "format_verdict", "format_problems", "file_conforms", "programme", "codec", "duration", "silent",
    "integrated_lufs", "lra_lu", "true_peak_dbtp", "true_peak_time", "true_peak_timecode", "peaks_over_ceiling",
    "sample_peak_dbfs", "max_momentary_lufs", "max_short_term_lufs", "conforms",
    "output_file", "out_integrated_lufs", "out_lra_lu", "out_true_peak_dbtp", "out_peaks_over_ceiling",
    "out_conforms", "error",
]


def _r(v):
    return "" if v is None or not math.isfinite(v) else f"{v:.1f}"


def write_report(jobs: Iterable[FileJob], settings: Settings, path: str) -> None:
    jobs = list(jobs)
    ext = Path(path).suffix.lower()
    if ext == ".json":
        data = {
            "generator": f"BroadcastFileChecker {__version__}",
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
        _write(path, json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    elif ext == ".csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
        w.writeheader()
        for j in jobs:
            audio = {st.type_index: st for st in j.info.audio_streams} if j.info else {}
            if not j.programs:
                fr = j.format_report
                w.writerow({"file": j.path, "error": j.error,
                            "format_verdict": fr.verdict if fr is not None else "",
                            "format_problems": fr.summary() if fr is not None else ""})
            fc = ("yes" if settings.file_conforms(j.after or j.before) else "no") if (j.after or j.before) else ""
            for prog in j.programs:
                k = prog.key
                b, a = j.before.get(k), j.after.get(k)
                st = audio.get(prog.sources[0].stream)
                loc = b.true_peak_location() if b else None
                tc = job_timecode(j)
                w.writerow({
                    "true_peak_time": fmt_time(loc[0]) if loc else "",
                    "true_peak_timecode": tc.at(loc[0]) if loc and tc else "",
                    "peaks_over_ceiling": len(peak_events(b, settings.true_peak)) if b else "",
                    "out_peaks_over_ceiling": len(peak_events(a, settings.true_peak)) if a else "",
                    "file": j.path, "file_conforms": fc, "programme": prog.label,
                    "format_verdict": j.format_report.verdict if j.format_report is not None else "",
                    "format_problems": j.format_report.summary() if j.format_report is not None else "",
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
        _write(path, buf.getvalue(), encoding="utf-8-sig", newline="")
    else:
        head = [f"Broadcast File Checker {__version__} - QC report", settings_line(settings), ""]
        body = "\n\n".join(text_report(j, settings) for j in jobs)
        _write(path, "\n".join(head) + body + "\n", encoding="utf-8")


PEAK_LOG_FIELDS = ["file", "programme", "stage", "passage", "start", "end", "duration_s", "max_true_peak_dbtp",
                   "max_time", "channel", "start_timecode", "max_timecode", "ceiling_dbtp"]


def write_peak_log(jobs: Iterable[FileJob], settings: Settings, path: str) -> int:
    """CSV with one row per passage above the true-peak ceiling. Returns the number of rows."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=PEAK_LOG_FIELDS)
    w.writeheader()
    rows = 0
    for j in jobs:
        tc = job_timecode(j)
        for prog in j.programs:
            for stage, res in (("source", j.before), ("output", j.after)):
                r = res.get(prog.key)
                if r is None or r.is_silent:
                    continue
                for i, e in enumerate(peak_events(r, settings.true_peak), 1):
                    w.writerow({
                        "file": j.path, "programme": prog.label, "stage": stage, "passage": i,
                        "start": fmt_time(e.start), "end": fmt_time(e.end), "duration_s": f"{e.duration:.1f}",
                        "max_true_peak_dbtp": f"{e.peak:.1f}", "max_time": fmt_time(e.peak_time),
                        "channel": prog.channel_label(e.channel),
                        "start_timecode": tc.at(e.start) if tc else "",
                        "max_timecode": tc.at(e.peak_time) if tc else "",
                        "ceiling_dbtp": f"{settings.true_peak:.1f}",
                    })
                    rows += 1
    _write(path, buf.getvalue(), encoding="utf-8-sig", newline="")
    return rows


LOUDNESS_LOG_FIELDS = ["file", "programme", "stage", "time", "timecode", "momentary_lufs", "short_term_lufs",
                       "integrated_lufs", "true_peak_dbtp", "true_peak_channel"]


def write_loudness_log(jobs: Iterable[FileJob], path: str) -> int:
    """CSV with the loudness curve: one row per 100 ms measurement frame. Returns the number of rows."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=LOUDNESS_LOG_FIELDS)
    w.writeheader()
    rows = 0
    for j in jobs:
        tc = job_timecode(j)
        for prog in j.programs:
            for stage, res in (("source", j.before), ("output", j.after)):
                r = res.get(prog.key)
                if r is None or r.is_silent:
                    continue
                flen = r.frame_length
                for i, t_end in enumerate(r.frame_times):
                    t = max(0.0, t_end - flen)
                    pk = r.frame_peaks[i] if i < len(r.frame_peaks) else float("nan")
                    w.writerow({
                        "file": j.path, "programme": prog.label, "stage": stage,
                        "time": fmt_time(t), "timecode": tc.at(t) if tc else "",
                        "momentary_lufs": _r(r.frame_m[i]), "short_term_lufs": _r(r.frame_s[i]),
                        "integrated_lufs": _r(r.frame_i[i]), "true_peak_dbtp": _r(pk),
                        "true_peak_channel": prog.channel_label(r.frame_channels[i]) if math.isfinite(pk) else "",
                    })
                    rows += 1
    _write(path, buf.getvalue(), encoding="utf-8-sig", newline="")
    return rows
