#!/usr/bin/env python3
"""Download an LGPL shared FFmpeg build (BtbN/FFmpeg-Builds) into vendor/ffmpeg/<platform>/.

Usage:  python tools/fetch_ffmpeg.py [linux|windows]   (default: current platform)

Layout produced (mirrors the upstream archive, so the binaries find their libraries):
    vendor/ffmpeg/<platform>/bin/ffmpeg[.exe], ffprobe[.exe]  (+ *.dll on Windows)
    vendor/ffmpeg/<platform>/lib/*.so*                          (Linux)
    vendor/ffmpeg/<platform>/LICENSE.txt

The LGPL build is used on purpose: the app only encodes audio (video is stream-copied),
and LGPL FFmpeg run as a separate program can be shipped alongside closed-source software.
"""
from __future__ import annotations

import io
import os
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

FFMPEG_VERSION = "8.1"
BASE = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
ASSETS = {
    "linux": f"ffmpeg-n{FFMPEG_VERSION}-latest-linux64-lgpl-shared-{FFMPEG_VERSION}.tar.xz",
    "windows": f"ffmpeg-n{FFMPEG_VERSION}-latest-win64-lgpl-shared-{FFMPEG_VERSION}.zip",
}
ROOT = Path(__file__).resolve().parent.parent


def _keep(rel: str, plat: str) -> bool:
    if rel == "LICENSE.txt":
        return True
    if plat == "windows":
        return rel.startswith("bin/") and (rel.endswith(".dll") or rel in ("bin/ffmpeg.exe", "bin/ffprobe.exe"))
    return rel in ("bin/ffmpeg", "bin/ffprobe") or (rel.startswith("lib/") and ".so" in rel and "/" not in rel[4:])


def main() -> int:
    plat = sys.argv[1] if len(sys.argv) > 1 else ("windows" if os.name == "nt" else "linux")
    if plat not in ASSETS:
        print(f"unknown platform {plat!r}; use linux or windows", file=sys.stderr)
        return 2
    exe = ".exe" if plat == "windows" else ""
    dest = ROOT / "vendor" / "ffmpeg" / plat
    if (dest / "bin" / f"ffmpeg{exe}").exists() and (dest / "bin" / f"ffprobe{exe}").exists():
        print(f"already present in {dest}")
        return 0
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    url = BASE + ASSETS[plat]
    print(f"downloading {url}")
    with urllib.request.urlopen(url) as resp:
        data = resp.read()
    count = 0
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                rel = name.split("/", 1)[1] if "/" in name else name
                if not name.endswith("/") and _keep(rel, plat):
                    out = dest / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(zf.read(name))
                    count += 1
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tf:
            for m in tf.getmembers():
                rel = m.name.split("/", 1)[1] if "/" in m.name else m.name
                if not _keep(rel, plat):
                    continue
                out = dest / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                if m.issym():
                    target = m.linkname
                    if "/" in target or target.startswith("."):
                        continue  # only same-directory soname links are expected
                    os.symlink(target, out)
                elif m.isfile():
                    src = tf.extractfile(m)
                    assert src is not None
                    out.write_bytes(src.read())
                    out.chmod(0o755 if rel.startswith("bin/") or ".so" in rel else 0o644)
                else:
                    continue
                count += 1
    for b in ("ffmpeg", "ffprobe"):
        if not (dest / "bin" / f"{b}{exe}").exists():
            print(f"archive did not contain {b}", file=sys.stderr)
            return 1
    print(f"installed {count} files into {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
