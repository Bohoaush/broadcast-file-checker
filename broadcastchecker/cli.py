"""Command-line interface (``broadcastchecker --cli ...``)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .ffmpeg import FFmpegError
from .programs import PAIRING_AUTO, PAIRINGS
from .processing import MODE_BOTH, MODE_LIMIT, MODE_LOUDNESS, FileJob, Settings, analyze, export
from .report import job_timecode, text_report, write_loudness_log, write_peak_log, write_report


def build_parser() -> argparse.ArgumentParser:
    d = Settings()
    p = argparse.ArgumentParser(
        prog="broadcastchecker --cli",
        description="Measure EBU R128 loudness / true peak and optionally export conformed copies.",
    )
    p.add_argument("files", nargs="+", help="audio or video files")
    p.add_argument("-e", "--export", action="store_true", help="write conformed copies (default: only measure)")
    p.add_argument("-m", "--mode", choices=[MODE_BOTH, MODE_LOUDNESS, MODE_LIMIT], default=MODE_BOTH,
                   help="both = loudness + true-peak limiter (default), loudness = gain only, limit = limiter only")
    p.add_argument("-t", "--target", type=float, default=d.target_lufs, help="target integrated loudness, LUFS (default -23)")
    p.add_argument("-p", "--true-peak", type=float, default=d.true_peak, help="true-peak ceiling, dBTP (default -3)")
    p.add_argument("--tolerance", type=float, default=d.tolerance_lu, help="loudness tolerance, LU (default 0.5)")
    p.add_argument("--attack", type=float, default=d.attack_ms, help="limiter attack, ms")
    p.add_argument("--release", type=float, default=d.release_ms, help="limiter release, ms")
    p.add_argument("--no-clip", action="store_true", help="never hard-clip")
    p.add_argument("--dual-mono", action="store_true", help="measure mono as dual-mono")
    p.add_argument("--pairing", choices=list(PAIRINGS), default=PAIRING_AUTO,
                   help="auto = pair consecutive mono tracks into stereo programmes (default), "
                        "pairs = also split multichannel streams into channel pairs, streams = each stream alone")
    p.add_argument("-o", "--output-dir", default="", help="output folder (default: next to the source)")
    p.add_argument("-s", "--suffix", default=d.suffix, help="output file name suffix (default _r128)")
    p.add_argument("-y", "--overwrite", action="store_true", help="overwrite existing outputs")
    p.add_argument("-r", "--report", help="write a report (.txt, .csv or .json)")
    p.add_argument("--peak-log", metavar="CSV", help="write every passage above the true-peak ceiling to a CSV")
    p.add_argument("--loudness-log", metavar="CSV",
                   help="write the loudness curve (momentary, short-term, integrated, true peak per 100 ms) to a CSV")
    p.add_argument("--graph", metavar="DIR", help="save loudness-over-time graphs (PNG) into DIR")
    p.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    p.add_argument("--version", action="version", version=f"BroadcastFileChecker {__version__}")
    return p


def _setup_streams() -> None:
    """Windows: redirected output defaults to the ANSI code page (cp1252), which cannot encode
    characters used in reports; a GUI-subsystem exe started without a console has no streams."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        elif hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main(argv: list[str]) -> int:
    _setup_streams()
    a = build_parser().parse_args(argv)
    s = Settings(mode=a.mode, target_lufs=a.target, true_peak=a.true_peak, tolerance_lu=a.tolerance,
                 attack_ms=a.attack, release_ms=a.release, clip=not a.no_clip, dual_mono=a.dual_mono, pairing=a.pairing,
                 output_dir=a.output_dir, suffix=a.suffix, overwrite=a.overwrite)
    if a.export and not s.suffix and not s.output_dir:
        print("error: an empty suffix needs --output-dir (sources are never overwritten)", file=sys.stderr)
        return 2
    if s.output_dir:
        Path(s.output_dir).mkdir(parents=True, exist_ok=True)
    jobs, rc = [], 0

    def prog(f: float, t: str) -> None:
        if not a.quiet and sys.stderr.isatty():
            print(f"\r  {t} {f * 100:5.1f}%   ", end="", file=sys.stderr, flush=True)

    for path in a.files:
        job = FileJob(path)
        jobs.append(job)
        try:
            analyze(job, s, prog)
            if a.export:
                export(job, s, prog)
        except FFmpegError as e:
            job.error = str(e)
            rc = 1
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
            return 130
        if not a.quiet and sys.stderr.isatty():
            print("\r" + " " * 50 + "\r", end="", file=sys.stderr)
        print(text_report(job, s) + "\n", flush=True)
        ok = s.file_goals_met(job.after) if a.export else s.file_conforms(job.before)
        if job.info and not ok:
            rc = rc or 3
    try:
        _write_outputs(a, jobs, s)
    except OSError as e:
        print(f"error: cannot write output: {e}", file=sys.stderr)
        return 1
    return rc


def _write_outputs(a, jobs, s: Settings) -> None:
    if a.report:
        write_report(jobs, s, a.report)
        print(f"report written to {a.report}")
    if a.peak_log:
        n = write_peak_log(jobs, s, a.peak_log)
        print(f"peak log written to {a.peak_log} ({n} passages over {s.true_peak:.1f} dBTP)")
    if a.loudness_log:
        n = write_loudness_log(jobs, a.loudness_log)
        print(f"loudness log written to {a.loudness_log} ({n} rows)")
    if a.graph:
        for path in write_graphs(jobs, s, a.graph):
            print(f"graph written to {path}")


def write_graphs(jobs, s: Settings, out_dir: str) -> list[str]:
    """Render a PNG per audible programme (source, and output when exported)."""
    # Linux without a display: Qt's offscreen platform (uses fontconfig, so text renders).
    # Windows always has its native platform, which renders images without opening a window;
    # offscreen would not find the Windows fonts there.
    if os.name != "nt" and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication

    from .graph import GraphData, render_png

    _app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    written = []
    for job in jobs:
        tc = job_timecode(job)
        for prog in job.programs:
            for stage, res in (("source", job.before), ("output", job.after)):
                r = res.get(prog.key)
                if r is None or r.is_silent:
                    continue
                title = (f"{Path(job.path).name} – {prog.label} – {stage}   I {r.integrated:.1f} LUFS · "
                         f"LRA {r.lra:.1f} LU · TP {r.true_peak:.1f} dBTP")
                name = f"{Path(job.path).stem}_{prog.label.replace('+', '-').replace(' ', '_')}_{stage}_loudness.png"
                path = str(Path(out_dir) / name)
                render_png(GraphData(r, title, s.target_lufs, s.tolerance_lu, s.true_peak, tc,
                                     prog.channel_label), path)
                written.append(path)
    return written
