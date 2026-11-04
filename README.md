<img src="assets/icon.svg" width="64" height="64" alt="">

# LoudnessOffline

Desktop app for **Linux and Windows** that measures **EBU R128 / ITU-R BS.1770** loudness and
true peak of audio and video files, and optionally exports copies **in the same format** with
conformed loudness and true-peak levels.

## Features

- Import audio and video files: drag & drop, files or whole folders (WAV/BWF, FLAC, MP3, AAC/M4A,
  Opus, Ogg, AC-3/E-AC-3, MP4/MOV, MKV, MXF, MPEG-TS, AVI, …).
- **Audio programmes / track pairs**: audio is measured per *programme*, not per track:
  - Consecutive **mono tracks are paired** into stereo programmes (A1+A2, A3+A4, …). This is the
    layout of broadcast **XDCAM / MXF** files with 8 mono tracks. Mono tracks with different
    language tags are not paired.
  - Multichannel streams without a speaker layout (e.g. an 8-channel AES3 stream) are split into
    channel pairs.
  - **Silent programmes are ignored** for conformance, so an XDCAM file whose tracks 1+2 are on
    target and whose tracks 3–8 are empty conforms. A file with no audible programme does not.
  - When exporting, each pair is processed as one linked stereo signal (same gain, linked
    limiter). Then it is split back into the original tracks, and untouched tracks stay bit-identical.
  - The *Audio tracks* setting also offers "Stereo pairs (all channels)", which splits even 5.1
    and other surround streams into pairs, and "Each stream separately", which treats every stream
    as one programme.
- Measures, per audio stream:
  - integrated loudness (LUFS) and its gate threshold
  - loudness range (LRA)
  - true peak (dBTP, 4× oversampled), also per channel
  - sample peak
  - maximum momentary (400 ms) and short-term (3 s) loudness
  - PLR (peak-to-loudness ratio)
- Colour-coded compliance against the target (loudness ± tolerance, true peak ≤ ceiling).
- **Peak log**: where the true peak is highest, and every passage whose true peak exceeds the
  ceiling. Each passage has its start and end, maximum, the time of the maximum and the channel or
  track (e.g. A2). Positions are also given as **timecode** when the file carries one (e.g. XDCAM MXF
  starting at 10:00:00:00), with drop-frame support. Time resolution is the meter's 100 ms frame.
  The file list shows the number of passages ("Overs"). The full log is in the report, and can be
  saved as its own CSV.
- **Loudness graph**: momentary, short-term and integrated loudness over time, with the target
  and its tolerance band. A true-peak strip underneath marks passages over the ceiling in red.
  Hover for values and timecode, scroll to zoom, drag to pan, and switch between programmes and
  source/output. Graphs can be saved as PNG, and the underlying 100 ms data as a CSV.
- Presets: EBU R128 broadcast (−23 LUFS / **−3 dBTP**, the default), EBU R128 max. peak (−23 / −1),
  EBU R128 s1 / streaming (−16 / −1), ATSC A/85 (−24 / −2), podcast (−16 / −1.5), music streaming
  (−14 / −1), or custom values.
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
- Reports in TXT (with the peak log), CSV or JSON (everything, including the peak log), and a
  details pane for the selected files.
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
LoudnessOffline --cli FILES... [-e] [-m both|loudness|limit] [-t -23] [-p -3]
                [-o OUTDIR] [-s _r128] [-y] [--no-clip] [--dual-mono]
                [--pairing auto|pairs|streams] [-r report.json]
                [--peak-log peaks.csv] [--loudness-log loudness.csv] [--graph GRAPH_DIR]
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

**Build both platforms locally (Docker), the same way GitHub Actions does:**

```bash
tools/docker-build.sh            # Linux + Windows
tools/docker-build.sh linux      # or just one of them
```

This produces `dist/LoudnessOffline-<version>-linux-x64.tar.gz` and `dist/LoudnessOffline-<version>-windows-x64.zip`.
CI runs the same Docker images and scripts (`docker/`), so the local builds match the CI artifacts:

- **Linux** is built in Ubuntu 22.04 (glibc 2.35), so it runs on older distributions too.
  The test suite runs before the build.
- **Windows** is built under Wine, with the official Windows CPython 3.12.10 and Nuitka's MinGW64 compiler.
  Nuitka can't cross-compile, so the Windows toolchain itself runs in Wine. Afterwards the `.exe` is
  smoke-tested under Wine: it measures and exports a test file. Wine can't start the Qt GUI,
  because it lacks a colour-management API that Qt uses, so CI also starts the GUI on a real Windows machine.
  The build image contains a stub of the Windows system ICU library, which Wine lacks
  (see `docker/make_icu_stub.py`). It is used only while compiling and never ships;
  on Windows the app uses the system's ICU.

The first run builds the Docker images, which takes about 10 minutes; later builds take a few minutes.

Without Docker you can build natively for the current OS (`pip install -r requirements-build.txt`,
then `python build.py`). The result then depends on that machine's OS and compiler.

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
