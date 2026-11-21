"""Checking one file: probe it, read it once, and judge it against a format profile.

One ffmpeg process reads the file a single time and does everything at once:
loudness of every audio programme (EBU R128) and - for MPEG-2 video - a copy of the
video elementary stream, which :mod:`esscan` scans for GOP time codes and stream
parameters. Reading the file once matters for files on network shares.
"""
from __future__ import annotations

import threading
from typing import Optional

from .analysis import measure_single
from .esscan import Mpeg2Scanner
from .ffmpeg import FFmpegError, ProcessControl
from .formatcheck import evaluate
from .probe import probe
from .processing import FileJob, ProgressFn, Settings, export
from .profiles import Profile
from .programs import build_programs, input_graph

SCANNABLE = ("mpeg2video", "mpeg1video")


def run_check(job: FileJob, profile: Optional[Profile], settings: Optional[Settings] = None,
              progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
              control: Optional[ProcessControl] = None, read_limit_mbps: float = 0.0) -> FileJob:
    """Measure *job* and evaluate it against *profile* (None: loudness only, no format check).

    *settings* overrides the profile's loudness settings (the desktop GUI has its own).
    *read_limit_mbps* caps how fast the file is read (Mbit/s, 0 = unlimited), to leave
    network capacity for other users.
    """
    settings = settings or (profile.settings() if profile else Settings())
    loudness = profile is None or profile.loudness.enabled
    job.before, job.after, job.plans, job.notes, job.error = {}, {}, {}, [], ""
    job.video_scan = job.format_report = None
    if progress:
        progress(0.0, "Reading file information")
    job.info = info = probe(job.path, cancel=cancel, control=control)
    audio = info.audio_streams
    if loudness and not audio and profile is None:
        raise FFmpegError("the file contains no audio stream")
    job.programs = build_programs(audio, settings.pairing) if (loudness and audio) else []
    streams = {s.type_index: s for s in audio}
    frags, labels = input_graph(job.programs, streams)
    dual = [p.key for p in job.programs if settings.dual_mono and p.is_mono]

    video = info.main_video
    scanner: Optional[Mpeg2Scanner] = None
    extra: list[str] = []
    if profile is not None and profile.video is not None and video is not None and video.codec_name in SCANNABLE:
        scanner = Mpeg2Scanner()
        extra = ["-map", f"0:{video.index}", "-c", "copy", "-f", "mpeg2video", "pipe:1"]
    input_args: list[str] = []
    if read_limit_mbps > 0 and info.bit_rate > 0:
        input_args = ["-readrate", f"{max(0.05, read_limit_mbps * 1e6 / info.bit_rate):.3f}"]
    expected_video_bytes = (video.bit_rate if video and video.bit_rate else info.bit_rate or 1) \
        * (info.duration or 1) / 8

    if labels or scanner is not None:
        what = "Measuring loudness" + (" and scanning video" if scanner else "") if labels else "Scanning video"
        if progress:
            progress(0.0, what)
        job.before = measure_single(
            job.path, frags, labels, duration=info.duration, dual_mono=dual,
            on_progress=(lambda f: progress(f, what)) if progress else None,
            cancel=cancel, input_args=input_args, extra_output=extra,
            stdout_sink=scanner.feed if scanner else None,
            sink_progress=(lambda: scanner.result.bytes / expected_video_bytes) if scanner else None,
            control=control,
        )
    if scanner is not None:
        job.video_scan = scanner.finish()
    if profile is not None:
        job.format_report = evaluate(job, profile, settings)
    if progress:
        progress(1.0, "Done")
    return job


def export_file(job: FileJob, settings: Settings, target: Optional[Profile] = None,
                progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
                control: Optional[ProcessControl] = None, check_profile: Optional[Profile] = None) -> FileJob:
    """Write a loudness-conformed copy of *job* (checked or analysed before).

    With *target* the copy is written in that profile's format, otherwise in the source's.
    The copy is then checked against *target* (or *check_profile* for a same-format copy);
    the result goes to ``job.output_report``.
    """
    job.output_report = None
    export(job, settings, progress, cancel, target=target, control=control)
    verify = target or check_profile
    if verify is not None and job.output_path:
        out = FileJob(job.output_path)
        run_check(out, verify, settings,
                  (lambda f, t: progress(f, "Verifying output format")) if progress else None,
                  cancel=cancel, control=control)
        job.output_report = out.format_report
    return job
