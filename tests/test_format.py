"""Format profiles, the MPEG-2 bitstream scanner and the format check."""
from __future__ import annotations

import json
import subprocess

import pytest

from broadcastchecker.check import run_check
from broadcastchecker.esscan import Mpeg2Scanner
from broadcastchecker.ffmpeg import ffmpeg_path
from broadcastchecker.formatcheck import FAIL, PASS, SKIP, operational_pattern
from broadcastchecker.processing import FileJob
from broadcastchecker.profiles import (BUILTIN_PROFILES, DEFAULT_PROFILE_ID, ProfileSet, parse_profiles)

from conftest import ff, make_xdcam


def default_profile():
    return next(p for p in BUILTIN_PROFILES if p.id == DEFAULT_PROFILE_ID)


def items(job, category=None):
    return {i.name: i for i in job.format_report.items if category is None or i.category == category}


def test_default_profile_is_xdcam_hd422():
    p = default_profile()
    assert (p.container.format, p.container.operational_pattern) == ("mxf", "OP1a")
    v = p.video
    assert (v.codec, v.profile, v.level, v.width, v.height, v.frame_rate, v.field_order, v.bit_rate) == \
           ("mpeg2video", "4:2:2", "High", 1920, 1080, "25/1", "tff", 50_000_000)
    a = p.audio
    assert (a.tracks, a.codec, a.channels, a.sample_rate, a.bit_depth, a.bit_rate) == \
           (8, "pcm_s24le", 1, 48000, 24, 1_152_000)
    assert p.timecode.required and p.timecode.continuous


def test_xdcam_passes_format(xdcam_file):
    job = run_check(FileJob(xdcam_file), default_profile())
    fmt = [i for i in job.format_report.items if i.category != "loudness"]
    bad = [(i.name, i.actual) for i in fmt if i.status not in (PASS, "info")]
    assert not bad
    names = {i.name for i in fmt}
    assert {"Operational pattern", "Profile", "Level", "Scan / field order", "Nominal bit rate",
            "Average bit rate", "Audio tracks", "Bit rate per track", "Start time code", "Continuity"} <= names
    scan = job.video_scan
    assert scan.frames == 100 and scan.first_timecode == "10:00:00:00" and scan.timecode_discontinuities == 0
    assert scan.profile_level_name == "4:2:2@High" and scan.field_order == "tff"
    # loudness was measured in the same read: tracks 1+2 carry sound, 3-8 are silent
    assert not job.before[0].is_silent and all(job.before[k].is_silent for k in (1, 2, 3))


def test_wrong_format_fails(tmp_path):
    p = str(tmp_path / "web.mp4")
    ff("-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=3", "-f", "lavfi", "-i", "sine=f=440:d=3",
       "-c:v", "mpeg4", "-c:a", "aac", "-ac", "2", "-shortest", p)
    job = run_check(FileJob(p), default_profile())
    it = items(job)
    for name in ("File extension", "Container", "Operational pattern", "Codec", "Frame size", "Frame rate",
                 "Audio tracks", "Start time code"):
        assert it[name].status == FAIL, name
    assert it["Continuity"].status == SKIP  # no MPEG-2 video to read GOP time codes from
    assert job.format_report.verdict == FAIL


def test_audio_layout_problems_are_named(tmp_path):
    p = make_xdcam(tmp_path / "four.mxf", seconds=2, tracks=4, codec="pcm_s16le")
    job = run_check(FileJob(p), default_profile())
    it = items(job, "audio")
    assert it["Audio tracks"].status == FAIL and it["Audio tracks"].actual == "4"
    assert it["Codec"].status == FAIL and "A1, A2, A3, A4: pcm_s16le" in it["Codec"].actual
    assert it["Bit depth"].status == FAIL


def test_progressive_file_fails_interlaced_profile(tmp_path):
    p = str(tmp_path / "prog.mxf")
    ff("-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=25:d=2", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
       "-map", "0:v", *(["-map", "1:a"] * 8), "-c:v", "mpeg2video", "-profile:v", "0", "-level:v", "2",
       "-pix_fmt", "yuv422p", "-b:v", "50M", "-maxrate", "50M", "-bufsize", "17825792",
       "-c:a", "pcm_s24le", "-timecode", "10:00:00:00", "-shortest", p)
    job = run_check(FileJob(p), default_profile())
    order = items(job, "video")["Scan / field order"]
    assert order.status == FAIL and order.actual == "progressive"


def test_timecode_jump_detected(tmp_path):
    a = make_xdcam(tmp_path / "a.mxf", seconds=2, timecode="10:00:00:00")
    b = make_xdcam(tmp_path / "b.mxf", seconds=2, timecode="11:30:00:00")
    lst = tmp_path / "list.txt"
    lst.write_text(f"file '{a}'\nfile '{b}'\n")
    out = str(tmp_path / "joined.mxf")
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0", "-c", "copy", "-timecode", "10:00:00:00", out)
    job = run_check(FileJob(out), default_profile())
    cont = items(job, "timecode")["Continuity"]
    assert cont.status == FAIL
    assert job.video_scan.timecode_discontinuities == 1
    d = job.video_scan.discontinuities[0]
    assert (d.frame, d.expected, d.found) == (50, "10:00:02:00", "11:30:00:00")
    assert "at 0:00:02.000 (TC 10:00:02:00)" in cont.detail


def test_scanner_independent_of_chunking(xdcam_file):
    es = subprocess.run([ffmpeg_path(), "-v", "error", "-i", xdcam_file, "-map", "0:v", "-c", "copy",
                         "-f", "mpeg2video", "-"], capture_output=True, check=True).stdout
    whole = Mpeg2Scanner()
    whole.feed(es)
    ref = whole.finish().to_dict()
    head = 300_000  # the first frames are fed in tiny pieces, the rest in one go
    for size in (1, 5, 13, 4096):
        sc = Mpeg2Scanner()
        for i in range(0, head, size):
            sc.feed(es[i:min(i + size, head)])
        sc.feed(es[head:])
        assert sc.finish().to_dict() == ref, size


@pytest.mark.parametrize("ul,name", [
    ("060e2b34.04010101.0d010201.01010900", "OP1a"),
    ("060e2b34.04010102.0d010201.01020100", "OP1b"),
    ("060e2b34.04010101.0d010201.02010000", "OP2a"),
    ("060e2b34.04010102.0d010201.10000000", "OP-Atom"),
])
def test_operational_pattern(ul, name):
    assert operational_pattern(ul) == name


def test_user_profiles(tmp_path):
    path = tmp_path / "profiles.json"
    ps = ProfileSet(path)
    assert ps.get(DEFAULT_PROFILE_ID).builtin and not ps.user
    custom = default_profile().to_dict()
    custom.update(id="xdcam-4ch", name="XDCAM 4 tracks")
    custom["audio"]["tracks"] = 4
    override = default_profile().to_dict()
    override["loudness"]["true_peak"] = -1.0
    ps.save_user(json.dumps([custom, override]))
    ps2 = ProfileSet(path)
    assert ps2.get("xdcam-4ch").audio.tracks == 4
    assert ps2.get(DEFAULT_PROFILE_ID).loudness.true_peak == -1.0  # user profile replaces the built-in
    assert len([p for p in ps2.all() if p.id == DEFAULT_PROFILE_ID]) == 1
    with pytest.raises(ValueError, match="unknown VideoSpec"):
        parse_profiles(json.dumps([{"id": "x", "video": {"codecs": "h264"}}]))
    with pytest.raises(ValueError, match="duplicate"):
        parse_profiles(json.dumps([{"id": "x"}, {"id": "x"}]))
    with pytest.raises(ValueError, match="invalid JSON"):
        parse_profiles("[{")
