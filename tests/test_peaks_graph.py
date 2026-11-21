"""Peak log, timecode, loudness curve and graph rendering."""
from __future__ import annotations

import csv
import os
import subprocess
from array import array

import pytest

from broadcastchecker.analysis import LoudnessResult, measure, peak_events
from broadcastchecker.cli import main as cli_main
from broadcastchecker.ffmpeg import ffmpeg_path
from broadcastchecker.processing import Settings
from broadcastchecker.timecode import make_timecode


def test_default_ceiling_is_minus_3():
    assert Settings().true_peak == -3.0


@pytest.mark.parametrize("start,rate,sec,expected", [
    ("10:00:00:00", "25/1", 0.0, "10:00:00:00"),
    ("10:00:00:00", "25/1", 83.44, "10:01:23:11"),
    ("10:00:00:00", "25/1", 3600, "11:00:00:00"),
    ("00:59:59;28", "30000/1001", 2 / 29.97, "01:00:00;00"),  # drop-frame: no drop at 10-minute marks
    ("00:00:59;29", "30000/1001", 1 / 29.97, "00:01:00;02"),  # drop-frame: frames 00 and 01 skipped
    ("00:00:00;00", "30000/1001", 600, "00:10:00;00"),
])
def test_timecode(start, rate, sec, expected):
    assert make_timecode(start, rate).at(sec) == expected


def test_timecode_unusable():
    assert make_timecode("", "25/1") is None
    assert make_timecode("10:00:00:00", "0/0") is None


def _result(peaks):
    r = LoudnessResult()
    for i, pk in enumerate(peaks):
        r.frame_times.append(round(0.1 * (i + 1), 3))
        r.frame_peaks.append(pk)
        r.frame_channels.append(i % 2)
    return r


def test_peak_events_grouping():
    #           0.0  0.1  0.2  0.3  0.4  0.5  0.6  0.7  0.8
    r = _result([-10, -2, -1.5, -10, -2.5, -10, -10, -0.5, -10])
    ev = peak_events(r, -3.0)
    # frames 1-2 and 4 are one gap-frame apart -> merged; frame 7 is separate
    assert [(e.start, e.end) for e in ev] == [(0.1, 0.5), (0.7, 0.8)]
    assert ev[0].peak == pytest.approx(-1.5) and ev[0].peak_time == pytest.approx(0.2)
    assert ev[1].peak == pytest.approx(-0.5) and ev[1].channel == 1
    assert peak_events(r, 0.0) == []


@pytest.fixture(scope="module")
def clicks(tmp_path_factory):
    """Quiet tone with two loud bursts at 2.0 s and 6.5 s."""
    p = str(tmp_path_factory.mktemp("clk") / "clicks.wav")
    expr = "0.05*sin(2*PI*440*t)+if(between(t,2.0,2.05)+between(t,6.5,6.55),0.9*sin(2*PI*1000*t),0)"
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}|{expr}':s=48000:d=10", "-c:a", "pcm_s24le", p], check=True)
    return p


def test_peak_positions_found(clicks):
    r = measure(clicks, [0])[0]
    assert len(r.frame_times) == pytest.approx(100, abs=2)
    ev = peak_events(r, -6.0)
    assert len(ev) == 2
    assert ev[0].start == pytest.approx(2.0, abs=0.1) and ev[1].start == pytest.approx(6.5, abs=0.1)
    loc = r.true_peak_location()
    assert loc is not None and loc[0] in (pytest.approx(2.0, abs=0.1), pytest.approx(6.5, abs=0.1))
    # loudness curve is recorded: momentary values exist and peak around the bursts
    m = [v for v in r.frame_m if v == v]
    assert len(m) > 80 and max(m) > -20


def test_cli_logs_and_graphs(clicks, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # output folders that do not exist yet must be created
    peaks, loud, graphs = tmp_path / "logs" / "peaks.csv", tmp_path / "logs" / "loud.csv", tmp_path / "graphs"
    rc = cli_main([clicks, "-p", "-6", "-q", "--peak-log", str(peaks), "--loudness-log", str(loud),
                   "--graph", str(graphs)])
    assert rc in (0, 3)
    rows = list(csv.DictReader(peaks.open(encoding="utf-8-sig")))
    assert [r["start"] for r in rows] == ["0:00:02.000", "0:00:06.500"]
    assert len(list(csv.DictReader(loud.open(encoding="utf-8-sig")))) == pytest.approx(100, abs=2)
    pngs = list(graphs.glob("*.png"))
    assert len(pngs) == 1 and pngs[0].read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
