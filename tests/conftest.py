"""Shared helpers: synthetic broadcast media made with ffmpeg."""
from __future__ import annotations

import subprocess

import pytest

from broadcastchecker.ffmpeg import ffmpeg_path

NOISE = "anoisesrc=color=pink:amplitude=0.25:d={d}:r=48000,volume='if(lt(mod(t,3),1),2.5,1)':eval=frame"

XDCAM_VIDEO = ["-c:v", "mpeg2video", "-profile:v", "0", "-level:v", "2", "-pix_fmt", "yuv422p",
               "-b:v", "50M", "-minrate", "50M", "-maxrate", "50M", "-bufsize", "17825792", "-g", "12", "-bf", "2",
               "-flags", "+ildct+ilme", "-top", "1", "-intra_vlc", "1", "-qmax", "28", "-non_linear_quant", "1",
               "-dc", "10", "-field_order", "tt"]


def ff(*args: str) -> None:
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", *args], check=True)


def make_xdcam(path, seconds: float = 4, timecode: str = "10:00:00:00", size: str = "1920x1080",
               rate: str = "25", tracks: int = 8, codec: str = "pcm_s24le", level_db: float = 0.0) -> str:
    """XDCAM HD422-like MXF: MPEG-2 4:2:2 50 Mb/s interlaced video, mono PCM tracks (1+2 carry noise)."""
    noise = NOISE.format(d=seconds) + (f",volume={level_db}dB" if level_db else "")
    args = ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d={seconds}",
            "-f", "lavfi", "-i", noise, "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={seconds}",
            "-map", "0:v"]
    for k in range(tracks):
        args += ["-map", "1:a" if k < 2 else "2:a"]
    args += [*XDCAM_VIDEO, "-c:a", codec, "-ar", "48000", "-timecode", timecode, "-shortest", str(path)]
    ff(*args)
    return str(path)


@pytest.fixture(scope="session")
def xdcam_file(tmp_path_factory):
    return make_xdcam(tmp_path_factory.mktemp("xd") / "xdcam.mxf")
