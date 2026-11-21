"""End-to-end tests using synthetic media generated with ffmpeg."""
from __future__ import annotations

import subprocess

import pytest

from broadcastchecker.analysis import measure, _Parser
from broadcastchecker.ffmpeg import ffmpeg_path
from broadcastchecker.probe import probe, _probe_ffmpeg
from broadcastchecker.processing import (
    MODE_BOTH, MODE_LIMIT, MODE_LOUDNESS, FileJob, Settings, analyze, export,
)

PROG = ("anoisesrc=color=pink:amplitude=0.25:d=12:r=48000,"
        "volume='if(lt(mod(t,4),1),2.5,1)':eval=frame,pan=stereo|c0=c0|c1=c0")


def gen(path, *args):
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", *args, str(path)], check=True)
    return str(path)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    return {
        "wav": gen(d / "prog.wav", "-f", "lavfi", "-i", PROG, "-c:a", "pcm_s24le"),
        "flac": gen(d / "prog.flac", "-f", "lavfi", "-i", PROG, "-c:a", "flac"),
        "mp4": gen(d / "prog.mp4", "-f", "lavfi", "-i", "testsrc2=s=320x240:d=12", "-f", "lavfi", "-i", PROG,
                   "-c:v", "mpeg4", "-c:a", "aac", "-b:a", "160k", "-shortest"),
        "sine": gen(d / "sine.wav", "-f", "lavfi", "-i", "sine=f=1000:d=5:sample_rate=48000",
                    "-af", "volume=-4.94dB,pan=stereo|c0=c0|c1=c0", "-c:a", "pcm_f32le"),
    }


def test_reference_sine(media):
    # EBU Tech 3341 case 1: stereo 1 kHz sine at -23 dBFS (peak) in both channels reads -23.0 LUFS.
    r = measure(media["sine"], [0])[0]
    assert r.integrated == pytest.approx(-23.0, abs=0.1)
    assert r.true_peak == pytest.approx(-23.0, abs=0.1)
    assert r.lra == pytest.approx(0.0, abs=0.1)
    assert r.channel_true_peaks and len(r.channel_true_peaks) == 2


def test_probe_fallback_matches(media):
    a, b = probe(media["mp4"]), _probe_ffmpeg(media["mp4"])
    assert [s.codec_type for s in a.streams] == [s.codec_type for s in b.streams]
    aa, ba = a.audio_streams[0], b.audio_streams[0]
    assert (aa.codec_name, aa.sample_rate, aa.channels) == (ba.codec_name, ba.sample_rate, ba.channels)


@pytest.mark.parametrize("kind", ["wav", "flac", "mp4"])
@pytest.mark.parametrize("mode", [MODE_BOTH, MODE_LOUDNESS, MODE_LIMIT])
def test_export_conforms(media, tmp_path, kind, mode):
    s = Settings(mode=mode, target_lufs=-14.0, true_peak=-1.0 if mode != MODE_LIMIT else -6.0,
                 output_dir=str(tmp_path))
    job = analyze(FileJob(media[kind]), s)
    before = job.before[0]
    export(job, s)
    after = job.after[0]
    out = probe(job.output_path)
    src = probe(media[kind])
    assert [x.codec_name for x in out.streams] == [x.codec_name for x in src.streams]
    assert out.audio_streams[0].sample_rate == src.audio_streams[0].sample_rate
    assert abs(out.duration - src.duration) < 0.1
    if mode in (MODE_BOTH, MODE_LOUDNESS):
        assert abs(after.integrated - -14.0) <= 0.2
    else:
        assert after.integrated <= before.integrated + 0.05
    if mode in (MODE_BOTH, MODE_LIMIT):
        assert after.true_peak <= s.true_peak
    if mode == MODE_LOUDNESS and kind != "mp4":
        # clip at 0 dBFS when gain overloads (lossy codecs may overshoot slightly after decoding)
        assert after.sample_peak <= 0.05


def test_noop_copies_stream(media, tmp_path):
    s = Settings(mode=MODE_LIMIT, true_peak=0.0, output_dir=str(tmp_path))
    job = export(analyze(FileJob(media["sine"]), s), s)
    assert job.plans[0].is_noop and job.passes == 1


def test_parser_summary_and_frames():
    p = _Parser([0])
    lines = [
        "[ebur128@m0 @ 0x1] t: 0.5  TARGET:-23 LUFS    M: -20.0 S:-120.7     I: -20.0 LUFS  LRA: 0.0 LU  TPK: -3.0 -4.0 dBFS",
        "[ebur128@m0 @ 0x1] Summary:", "", "  Integrated loudness:", "    I:         -21.5 LUFS",
        "    Threshold: -31.5 LUFS", "", "  Loudness range:", "    LRA:         4.0 LU",
        "    Threshold: -41.0 LUFS", "    LRA low:   -24.0 LUFS", "    LRA high:  -20.0 LUFS", "",
        "  Sample peak:", "    Peak:       -3.5 dBFS", "", "  True peak:", "    Peak:       -3.0 dBFS",
    ]
    for l in lines:
        p.feed(l)
    r = p.results[0]
    assert (r.integrated, r.integrated_threshold, r.lra, r.lra_threshold) == (-21.5, -31.5, 4.0, -41.0)
    assert (r.sample_peak, r.true_peak, r.max_momentary) == (-3.5, -3.0, -20.0)
    assert r.channel_true_peaks == [-3.0, -4.0]
