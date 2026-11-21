"""Conformed exports in a target format (a profile) instead of the source format."""
from __future__ import annotations

import re
import subprocess

import pytest

from broadcastchecker.check import export_file, run_check
from broadcastchecker.ffmpeg import FFmpegError, ffmpeg_path
from broadcastchecker.probe import probe
from broadcastchecker.processing import FileJob
from broadcastchecker.profiles import (BUILTIN_PROFILES, DEFAULT_PROFILE_ID, AudioSpec, ContainerSpec,
                                       LoudnessSpec, Profile)

from conftest import NOISE, ff

XDCAM = next(p for p in BUILTIN_PROFILES if p.id == DEFAULT_PROFILE_ID)


def md5(path, spec):
    r = subprocess.run([ffmpeg_path(), "-v", "error", "-i", path, *spec, "-f", "md5", "-"],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def conform(src, tmp_path, target, profile=None):
    job = run_check(FileJob(src), profile)
    s = (target or profile).settings()
    s.output_dir = str(tmp_path / "out")
    export_file(job, s, target, check_profile=profile)
    return job


def not_loudness_failures(report):
    return [(i.name, i.actual) for i in report.items if i.status == "fail"]


def test_mp4_720p50_to_xdcam(tmp_path):
    src = str(tmp_path / "web.mp4")
    ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=50:d=3", "-f", "lavfi",
       "-i", NOISE.format(d=3).replace(":r=48000", ":r=44100") + ",pan=stereo|c0=c0|c1=0.5*c0",
       "-c:v", "mpeg4", "-q:v", "4", "-c:a", "aac", "-shortest", src)
    job = conform(src, tmp_path, XDCAM)
    out = job.output_path
    assert out.endswith(".mxf")
    assert not not_loudness_failures(job.output_report)  # passes the full XDCAM check, loudness included
    assert abs(job.after[0].integrated - -23.0) <= 0.5 and job.after[0].true_peak <= -3.0
    info = probe(out)
    assert info.timecode == "00:00:00:00"
    assert len(info.audio_streams) == 8
    # left / right of the stereo programme on tracks 1 / 2, tracks 3-8 silent
    silent = md5(out, ["-map", "0:a:7"])
    assert md5(out, ["-map", "0:a:0"]) != md5(out, ["-map", "0:a:1"]) != silent
    assert all(md5(out, ["-map", f"0:a:{k}"]) == silent for k in range(2, 8))
    assert any("interlaced" in n for n in job.notes)


def test_xdcam_to_xdcam_copies_video(xdcam_file, tmp_path):
    job = conform(xdcam_file, tmp_path, XDCAM, XDCAM)
    assert "video converted and encoded" not in job.notes
    assert md5(job.output_path, ["-map", "0:v", "-c", "copy"]) == md5(xdcam_file, ["-map", "0:v", "-c", "copy"])
    assert probe(job.output_path).timecode == "10:00:00:00"
    assert job.output_report.verdict == "pass"


def test_sd_interlaced_4x3_to_hd(tmp_path):
    src = str(tmp_path / "sd.mov")
    ff("-f", "lavfi", "-i", "testsrc2=s=720x576:r=25:d=2", "-f", "lavfi", "-i", NOISE.format(d=2),
       "-vf", "setdar=4/3,setfield=bff", "-c:v", "mpeg2video", "-flags", "+ildct+ilme", "-b:v", "8M",
       "-c:a", "pcm_s16le", "-timecode", "09:59:30:00", "-shortest", src)
    job = conform(src, tmp_path, XDCAM)
    assert not not_loudness_failures(job.output_report)
    assert probe(job.output_path).timecode == "09:59:30:00"
    assert any("scaled from 720×576" in n for n in job.notes)
    # 4:3 into 16:9: pillarbox - the left edge is black
    def ymax(x):
        r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", job.output_path, "-frames:v", "1", "-vf",
                            f"crop=100:1080:{x}:0,signalstats,metadata=print:key=lavfi.signalstats.YMAX",
                            "-f", "null", "-"], capture_output=True, text=True)
        return int(re.search(r"YMAX=(\d+)", r.stderr).group(1))
    assert ymax(0) <= 20 < ymax(900)


def test_audio_only_target(tmp_path):
    src = str(tmp_path / "in.m4a")
    ff("-f", "lavfi", "-i", NOISE.format(d=3).replace(":r=48000", ":r=44100"), "-ac", "2", "-c:a", "aac", src)
    wav = Profile(id="wav-48k", name="WAV 48 kHz 24 bit",
                  container=ContainerSpec(format="wav", extensions=[".wav"]),
                  audio=AudioSpec(tracks=1, codec="pcm_s24le", channels=2, sample_rate=48000, bit_depth=24),
                  loudness=LoudnessSpec(target_lufs=-16.0, true_peak=-1.0))
    job = conform(src, tmp_path, wav)
    st = probe(job.output_path).audio_streams
    assert job.output_path.endswith(".wav") and len(st) == 1
    assert (st[0].codec_name, st[0].sample_rate, st[0].channels) == ("pcm_s24le", 48000, 2)
    assert job.output_report.verdict == "pass", job.output_report.summary()


def test_surround_layout_and_missing_video(tmp_path):
    src = str(tmp_path / "51.mkv")
    ff("-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=25:d=2", "-f", "lavfi",
       "-i", NOISE.format(d=2) + ",pan=5.1|c0=c0|c1=c0|c2=c0|c3=0.1*c0|c4=0.5*c0|c5=0.5*c0",
       "-c:v", "mpeg4", "-c:a", "pcm_s24le", "-shortest", src)
    job = conform(src, tmp_path, XDCAM)
    out = job.output_path
    assert len(probe(out).audio_streams) == 8
    silent = md5(out, ["-map", "0:a:7"])
    assert md5(out, ["-map", "0:a:6"]) == silent and md5(out, ["-map", "0:a:5"]) != silent
    # every programme was measured again on the output tracks
    assert set(job.after) == {p.key for p in job.programs}
    assert all(not r.is_silent for r in job.after.values())
    wav = str(tmp_path / "tone.wav")
    ff("-f", "lavfi", "-i", NOISE.format(d=1), "-c:a", "pcm_s24le", wav)
    with pytest.raises(FFmpegError, match="needs video"):
        conform(wav, tmp_path, XDCAM)
