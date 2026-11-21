"""Programme grouping: broadcast MXF with 8 mono tracks, AES 8-channel streams, languages."""
from __future__ import annotations

import subprocess

import pytest

from broadcastchecker.ffmpeg import ffmpeg_path
from broadcastchecker.probe import StreamInfo, probe
from broadcastchecker.processing import FileJob, Settings, analyze, export
from broadcastchecker.programs import PAIRING_AUTO, PAIRING_PAIRS, PAIRING_STREAMS, build_programs

NOISE = "anoisesrc=color=pink:amplitude=0.25:d=6:r=48000,volume='if(lt(mod(t,3),1),2.5,1)':eval=frame"


def run(*args):
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", *args], check=True)


def md5(path, spec):
    r = subprocess.run([ffmpeg_path(), "-v", "error", "-i", path, *spec, "-f", "md5", "-"],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture(scope="module")
def xdcam(tmp_path_factory):
    """XDCAM HD422-like MXF: MPEG-2 4:2:2 video, 8 mono 24-bit PCM tracks, only 1+2 carry sound."""
    p = str(tmp_path_factory.mktemp("mxf") / "xdcam.mxf")
    run("-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=25:d=6", "-f", "lavfi", "-i", NOISE,
        "-f", "lavfi", "-i", NOISE.replace("amplitude=0.25", "amplitude=0.2"),
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=6",
        "-map", "0:v", "-map", "1:a", "-map", "2:a", *(["-map", "3:a"] * 6),
        "-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "50M", "-c:a", "pcm_s24le",
        "-timecode", "10:00:00:00", "-shortest", p)
    return p


@pytest.fixture(scope="module")
def aes8(tmp_path_factory):
    """One 8-channel stream without a speaker layout (AES3-style): pair 1 has sound, rest silent."""
    p = str(tmp_path_factory.mktemp("aes") / "aes8.mkv")
    run("-f", "lavfi", "-i", NOISE + ",pan=stereo|c0=c0|c1=0.8*c0",
        *(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=6"] * 3),
        "-filter_complex", "[0][1][2][3]amerge=inputs=4", "-c:a", "pcm_s24le", p)
    return p


def mono(k, lang=""):
    return StreamInfo(index=k + 1, codec_type="audio", type_index=k, channels=1, sample_rate=48000,
                      channel_layout="unknown", language=lang)


def test_grouping_rules():
    eight = [mono(k) for k in range(8)]
    assert [p.label for p in build_programs(eight, PAIRING_AUTO)] == ["A1+A2", "A3+A4", "A5+A6", "A7+A8"]
    assert len(build_programs(eight, PAIRING_STREAMS)) == 8
    # odd number of tracks: last one stays mono
    assert [p.label for p in build_programs(eight[:3], PAIRING_AUTO)] == ["A1+A2", "A3"]
    # two mono tracks in different languages are two programmes, not a stereo pair
    assert [p.label for p in build_programs([mono(0, "eng"), mono(1, "ces")], PAIRING_AUTO)] == ["A1", "A2"]
    surround = StreamInfo(index=0, codec_type="audio", channels=6, channel_layout="5.1", sample_rate=48000)
    assert [p.label for p in build_programs([surround], PAIRING_AUTO)] == ["A1"]
    assert len(build_programs([surround], PAIRING_PAIRS)) == 3


def test_xdcam_pair_measured_as_stereo_and_silence_ignored(xdcam):
    s = Settings()
    job = analyze(FileJob(xdcam), s)
    assert [p.label for p in job.programs] == ["A1+A2", "A3+A4", "A5+A6", "A7+A8"]
    pair = job.before[0]
    assert not pair.is_silent and len(pair.channel_true_peaks) == 2
    assert all(job.before[k].is_silent for k in (1, 2, 3))
    # measuring track 1 alone (old behaviour) reads ~3 LU lower than the pair
    single = analyze(FileJob(xdcam), Settings(pairing=PAIRING_STREAMS)).before[0]
    assert pair.integrated - single.integrated > 1.5
    # a file whose pair is on target conforms although tracks 3-8 are silent
    on_target = Settings(target_lufs=round(pair.integrated, 1))
    assert on_target.file_conforms(job.before)
    assert not Settings(target_lufs=pair.integrated - 3).file_conforms(job.before)


def test_all_silent_does_not_conform():
    from broadcastchecker.analysis import LoudnessResult
    silent = LoudnessResult(integrated=-70.0, true_peak=float("-inf"))
    assert not Settings().file_conforms({0: silent, 1: silent})


@pytest.mark.parametrize("target", [-23.0, -14.0])
def test_xdcam_export(xdcam, tmp_path, target):
    s = Settings(target_lufs=target, output_dir=str(tmp_path))
    job = export(analyze(FileJob(xdcam), s), s)
    assert s.file_conforms(job.after)
    out = probe(job.output_path)
    src = probe(xdcam)
    assert [(x.codec_type, x.codec_name, x.channels) for x in out.streams] == \
           [(x.codec_type, x.codec_name, x.channels) for x in src.streams]
    assert out.format_name == "mxf" and abs(out.duration - src.duration) < 0.05
    # unused tracks are bit-identical, the pair got processing
    for k in range(2, 8):
        assert md5(job.output_path, ["-map", f"0:a:{k}"]) == md5(xdcam, ["-map", f"0:a:{k}"])
    assert md5(job.output_path, ["-map", "0:a:0"]) != md5(xdcam, ["-map", "0:a:0"])
    assert md5(job.output_path, ["-map", "0:v:0", "-c", "copy"]) == md5(xdcam, ["-map", "0:v:0", "-c", "copy"])


def test_aes8_channel_pairs(aes8, tmp_path):
    s = Settings(target_lufs=-16.0, output_dir=str(tmp_path))
    job = analyze(FileJob(aes8), s)
    assert [p.label for p in job.programs] == ["A1 ch1+2", "A1 ch3+4", "A1 ch5+6", "A1 ch7+8"]
    assert s.file_conforms(job.before) is False
    export(job, s)
    assert s.file_conforms(job.after)
    out = probe(job.output_path).audio_streams[0]
    assert out.channels == 8
    for c in range(2, 8):
        spec = ["-af", f"pan=mono|c0=c{c}"]
        assert md5(job.output_path, spec) == md5(aes8, spec)
