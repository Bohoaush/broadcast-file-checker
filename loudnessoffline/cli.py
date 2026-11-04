"""Command-line interface (``loudnessoffline --cli ...``)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .ffmpeg import FFmpegError
from .programs import PAIRING_AUTO, PAIRINGS
from .processing import MODE_BOTH, MODE_LIMIT, MODE_LOUDNESS, FileJob, Settings, analyze, export
from .report import text_report, write_report


def build_parser() -> argparse.ArgumentParser:
    d = Settings()
    p = argparse.ArgumentParser(
        prog="loudnessoffline --cli",
        description="Measure EBU R128 loudness / true peak and optionally export conformed copies.",
    )
    p.add_argument("files", nargs="+", help="audio or video files")
    p.add_argument("-e", "--export", action="store_true", help="write conformed copies (default: only measure)")
    p.add_argument("-m", "--mode", choices=[MODE_BOTH, MODE_LOUDNESS, MODE_LIMIT], default=MODE_BOTH,
                   help="both = loudness + true-peak limiter (default), loudness = gain only, limit = limiter only")
    p.add_argument("-t", "--target", type=float, default=d.target_lufs, help="target integrated loudness, LUFS (default -23)")
    p.add_argument("-p", "--true-peak", type=float, default=d.true_peak, help="true-peak ceiling, dBTP (default -1)")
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
    p.add_argument("-q", "--quiet", action="store_true", help="no progress output")
    p.add_argument("--version", action="version", version=f"LoudnessOffline {__version__}")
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
    if a.report:
        write_report(jobs, s, a.report)
        print(f"report written to {a.report}")
    return rc
