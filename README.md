<img src="assets/icon.svg" width="64" height="64" alt="">

# LoudnessOffline

Desktop app for **Linux and Windows** that measures **EBU R128 / ITU-R BS.1770** loudness and
true peak of audio and video files, and optionally exports copies **in the same format** with
conformed loudness and true-peak levels.

## Features

- Import audio and video files: drag & drop, files or whole folders (WAV/BWF, FLAC, MP3, AAC/M4A,
  Opus, Ogg, AC-3/E-AC-3, MP4/MOV, MKV, MXF, MPEG-TS, AVI, …). Every audio stream in a file is
  measured separately.
- Measures, per audio stream:
  - integrated loudness (LUFS) and its gate threshold
  - loudness range (LRA)
  - true peak (dBTP, 4× oversampled), also per channel
  - sample peak
  - maximum momentary (400 ms) and short-term (3 s) loudness
  - PLR (peak-to-loudness ratio)
- Colour-coded compliance against the target (loudness ± tolerance, true peak ≤ ceiling).
- Presets: EBU R128 (−23 LUFS / −1 dBTP), EBU R128 s1 / streaming (−16 / −1),
  ATSC A/85 (−24 / −2), podcast (−16 / −1.5), music streaming (−14 / −1), or custom values.
- **Export conformed files**, with three processing modes:
  | Mode | What it does |
  |---|---|
  | Loudness + true-peak limiter | Constant gain to the target loudness, then a true-peak limiter at the ceiling. The gain is re-calibrated so the limited result still hits the target. |
  | Loudness only | Constant gain only. With *hard-clip when necessary* on, samples that the gain pushes above 0 dBFS are hard-clipped there. |
  | True-peak limiter only | Loudness is left alone; only true peaks above the ceiling are limited. |
  
  The limiter runs on a 4× oversampled signal (2× for 88.2/96 kHz). With *hard-clip residual overs*
  on, anything that gets past the limiter is hard-clipped at the ceiling.
- **Same format out**: same container and audio codec, bitrate, sample rate, channel layout and
  bit depth. Video, subtitles, chapters, metadata, languages and dispositions are copied untouched.
  Streams that need no change are stream-copied rather than re-encoded.
- **Verified output**: every export is measured again. If a lossy encoder (AAC, MP3, AC-3, …)
  pushes the true peak over the ceiling or moves the loudness, the app corrects and re-exports
  (up to 4 passes) and keeps the best pass.
- Reports in TXT, CSV or JSON, and a details pane for the selected files.
- Command-line mode for batch jobs and scripts.

## Using the app

1. Start `LoudnessOffline` (Linux) or `LoudnessOffline.exe` (Windows).
2. Drop files onto the window. They are analysed right away (several in parallel).
3. Choose the target, processing mode and output folder or suffix on the right.
4. Click **Export conformed files**. This processes the selected files, or all files if none are selected.
5. **Save report…** writes the measurements.

Output files are named `<name>_r128.<ext>`, next to the source file unless you choose an output folder.
Source files are never overwritten.

### Command line

The same executable runs in command-line mode with `--cli`:

```
LoudnessOffline --cli FILES... [-e] [-m both|loudness|limit] [-t -23] [-p -1]
                [-o OUTDIR] [-s _r128] [-y] [--no-clip] [--dual-mono] [-r report.json]
```

Without `-e` it only measures. The exit code is 0 when everything conforms, 3 when something
doesn't conform, and 1 on errors.

## Downloads / building

Pre-built Linux and Windows packages are produced by GitHub Actions (`.github/workflows/build.yml`).
Pushing a `v*` tag publishes them as a release.

The app is compiled with **[Nuitka](https://nuitka.net)**. The Python code is translated to C and
compiled to a native executable, so **no source code (.py/.pyc) ships** in the package; the build
script checks for this. The package is a folder holding the executable, the Qt runtime and a
bundled FFmpeg, so users don't need to install anything.

Build locally (on the target OS; Nuitka doesn't cross-compile):

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-build.txt     # Windows: .venv\Scripts\pip ...
.venv/bin/python build.py
```

This produces `dist/LoudnessOffline/` and `dist/LoudnessOffline-<version>-<os>-x64.(tar.gz|zip)`.
Windows needs a C compiler: Visual Studio Build Tools, or Nuitka downloads MinGW automatically.
On Linux, run `install-linux.sh` from the unpacked folder to add a menu entry.

For the most compatible Linux binary, build on an old distribution (CI uses Ubuntu 22.04),
because the result needs a glibc at least as new as the build machine's.

### Running from source

```bash
pip install -r requirements.txt
python tools/fetch_ffmpeg.py        # or have ffmpeg/ffprobe on PATH
python -m loudnessoffline           # GUI;  python -m loudnessoffline --cli --help
python -m pytest tests              # tests (need requirements-build.txt)
```

## How it works

- Measurement uses FFmpeg's `ebur128` filter (BS.1770-4 K-weighting and gating, true peak by
  oversampling). It reads EBU Tech 3341 reference signals correctly (see `tests/`).
- Processing is an FFmpeg filter chain per audio stream:
  `volume` → `aresample` (oversample) → `alimiter` (look-ahead, latency-compensated, linked
  channels) → `asoftclip=type=hard` → `aresample` (back to the original rate).
  Timing and length are preserved sample-accurately, so A/V sync is kept.

## Licences

The bundled FFmpeg is the **LGPL** build from [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds)
and runs as a separate program. Its licence is in `ffmpeg/LICENSE.txt`. Qt for Python (PySide6) is
used under the LGPLv3. If you distribute the app, include these licence notices and point to the
sources of FFmpeg and Qt.
