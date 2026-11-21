"""Command-line interface (``broadcastchecker --cli ...``)."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .ffmpeg import FFmpegError
from .programs import PAIRINGS
from .check import export_file, run_check
from .processing import MODE_BOTH, MODE_LIMIT, MODE_LOUDNESS, FileJob, Settings
from .profiles import DEFAULT_PROFILE_ID, ProfileSet
from .report import job_timecode, text_report, write_loudness_log, write_peak_log, write_report


def build_parser() -> argparse.ArgumentParser:
    d = Settings()
    p = argparse.ArgumentParser(
        prog="broadcastchecker --cli",
        description="Check media files against a broadcast format profile (container, video, audio, "
                    "time code, EBU R128 loudness) and optionally export loudness-conformed copies.",
    )
    p.add_argument("files", nargs="*", help="media files")
    p.add_argument("--profile", default=DEFAULT_PROFILE_ID,
                   help=f"format profile to check against (default {DEFAULT_PROFILE_ID}); 'none' = loudness only")
    p.add_argument("--profiles-file", metavar="JSON", help="additional / overriding profiles (JSON list)")
    p.add_argument("--list-profiles", action="store_true", help="list the available profiles and exit")
    p.add_argument("--read-limit", type=float, default=0.0, metavar="MBIT",
                   help="read files at most this fast (Mbit/s; default unlimited)")
    p.add_argument("-e", "--export", action="store_true", help="write loudness-conformed copies (default: only check)")
    p.add_argument("-f", "--output-format", default="same", metavar="PROFILE",
                   help="format of the exported copies: 'same' as the source (default) or a profile id, "
                        "e.g. xdcam-hd422-1080i50 (video is converted where it doesn't match)")
    p.add_argument("-m", "--mode", choices=[MODE_BOTH, MODE_LOUDNESS, MODE_LIMIT], default=MODE_BOTH,
                   help="both = loudness + true-peak limiter (default), loudness = gain only, limit = limiter only")
    p.add_argument("-t", "--target", type=float, default=None,
                   help=f"target integrated loudness, LUFS (default: the profile's, {d.target_lufs:g})")
    p.add_argument("-p", "--true-peak", type=float, default=None,
                   help=f"true-peak ceiling, dBTP (default: the profile's, {d.true_peak:g})")
    p.add_argument("--tolerance", type=float, default=None,
                   help=f"loudness tolerance, LU (default: the profile's, {d.tolerance_lu:g})")
    p.add_argument("--attack", type=float, default=d.attack_ms, help="limiter attack, ms")
    p.add_argument("--release", type=float, default=d.release_ms, help="limiter release, ms")
    p.add_argument("--no-clip", action="store_true", help="never hard-clip")
    p.add_argument("--dual-mono", action="store_true", default=None, help="measure mono as dual-mono")
    p.add_argument("--pairing", choices=list(PAIRINGS), default=None,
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
    p.add_argument("--version", action="version", version=f"Broadcast File Checker {__version__}")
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
    parser = build_parser()
    a = parser.parse_args(argv)
    profiles = ProfileSet(a.profiles_file)
    if profiles.error:
        print(f"error: {profiles.error}", file=sys.stderr)
        return 2
    if a.list_profiles:
        for pr in profiles.all():
            mark = " (default)" if pr.id == DEFAULT_PROFILE_ID else ""
            print(f"{pr.id}{mark}\n    {pr.name}\n    {pr.description}")
        return 0
    if not a.files:
        parser.error("no files given")
    profile = None
    if a.profile.lower() != "none":
        profile = profiles.get(a.profile)
        if profile is None:
            print(f"error: unknown profile '{a.profile}' (see --list-profiles)", file=sys.stderr)
            return 2
    target = None
    if a.output_format.lower() != "same":
        target = profiles.get(a.output_format)
        if target is None:
            print(f"error: unknown output format '{a.output_format}' (see --list-profiles)", file=sys.stderr)
            return 2
    s = profile.settings() if profile else Settings()
    s.mode, s.attack_ms, s.release_ms, s.clip = a.mode, a.attack, a.release, not a.no_clip
    s.output_dir, s.suffix, s.overwrite = a.output_dir, a.suffix, a.overwrite
    for attr, val in (("target_lufs", a.target), ("true_peak", a.true_peak), ("tolerance_lu", a.tolerance),
                      ("dual_mono", a.dual_mono), ("pairing", a.pairing)):
        if val is not None:
            setattr(s, attr, val)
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
            run_check(job, profile, s, prog, read_limit_mbps=a.read_limit)
            if a.export and (job.programs or target is not None):
                export_file(job, s, target, prog, check_profile=profile)
        except FFmpegError as e:
            job.error = str(e)
            rc = 1
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
            return 130
        if not a.quiet and sys.stderr.isatty():
            print("\r" + " " * 60 + "\r", end="", file=sys.stderr)
        print(text_report(job, s) + "\n", flush=True)
        if job.info is None:
            continue
        if job.programs:
            ok = s.file_goals_met(job.after) if (a.export and job.after) else s.file_conforms(job.before)
        else:
            ok = True
        if job.output_report is not None and any(i.status == "fail" and i.category != "loudness"
                                                 for i in job.output_report.items):
            ok = False
        if job.format_report is not None:
            # with --export, loudness is judged on the output; the format check covers everything else
            fr = job.format_report
            # an export in another format replaces the source: then the output's check counts
            failed = [] if (a.export and target is not None and job.output_report is not None) else \
                [i for i in fr.items if i.status == "fail" and not (a.export and i.category == "loudness")]
            ok = ok and not failed
        if not ok:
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
