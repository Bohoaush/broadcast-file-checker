<img src="assets/icon.svg" width="64" height="64" alt="">

# Broadcast File Checker

Technical QC for broadcast media files. Checks each file against a **format profile**
(container, video, audio, time code) and measures **EBU R128 / ITU-R BS.1770** loudness and
true peak. It runs three ways:

- a **watch-folder service with a web interface** (Docker), which checks every file copied into
  the watched folders and keeps the results;
- a **desktop app** for Linux and Windows (drag & drop, loudness normalisation / export);
- a **command line** for scripts.

It started as LoudnessOffline; the loudness meter and normaliser are unchanged and described below.

## Format profiles

A profile lists what an accepted file looks like. The default is **XDCAM HD422 1080i50**:

| | Requirement |
|---|---|
| Container | MXF, operational pattern OP1a, `.mxf` |
| Video | MPEG-2 4:2:2 Profile @ High Level, 50 Mb/s, 1920×1080, 25 fps interlaced, top field first, yuv422p, 16:9 |
| Audio | 8 tracks, each mono PCM 24 bit, 48 kHz (1152 kb/s) |
| Time code | present and continuous |
| Loudness | −23 LUFS ±0.5 LU, true peak ≤ −3 dBTP (silent track pairs are ignored) |

Also built in: XDCAM HD422 1080p25, XDCAM HD422 720p50, and *Loudness only* (no format requirements).
You can add your own profiles or replace the built-in ones (web interface → *Profiles*, or a
`profiles.json` file). Leave a requirement out to skip that check.

What is checked, and how:

- **Container and streams** come from ffprobe (container, MXF operational pattern, codec, size,
  frame rate, pixel format, aspect ratio, audio tracks, codec, sample rate, bit depth, bit rate).
- **The MPEG-2 video bitstream is scanned** (headers only; nothing is decoded): profile and level,
  the field order actually coded in the pictures, nominal bit rate from the sequence header, measured
  average bit rate, GOP structure, frame count, and every **GOP time code**. The time code is
  continuous when every GOP starts exactly where the previous one ended. Each jump is listed with its
  position, the expected value and the value found. The scan also warns when the first GOP time code
  doesn't match the container's start time code.
- **Loudness** of every audio programme (track pairs A1+A2, A3+A4, …).
- **The file is read once.** One ffmpeg process measures loudness and copies out the video bitstream
  in the same pass. This matters for files on network shares: an 8-track XDCAM file is read
  once instead of once per track pair. For 8-track XDCAM this runs at about 40× real time on one core,
  faster than a gigabit link can deliver the file.

## Conformed copies in a target format

Loudness-conformed copies can be written in the **source's own format** (only the audio changes, the
rest is copied) or in **any format profile**, e.g. XDCAM HD422 1080i50 from an MP4, MOV or MKV:

- **Video** is stream-copied when it already meets the profile. Otherwise it is converted:
  - scan and field order: progressive is interlaced to top field first, so 50p becomes 25i with
    the motion of every frame kept; interlaced sources are deinterlaced first when needed
    (bwdif);
  - frame rate and size (scaled, pillarboxed or letterboxed to keep the picture's aspect ratio);
  - pixel format and aspect ratio.

  MPEG-2 4:2:2 is then encoded with XDCAM HD422 settings (50 Mb/s CBR, long GOP 12, interlaced
  DCT and motion for 1080i). Only LGPL filters are used, so this works with the bundled FFmpeg.
- **Audio** programmes are laid out on the profile's tracks in order: a stereo programme on tracks
  1+2, a 5.1 programme on tracks 1–6. The remaining tracks are filled with digital silence. Audio is
  resampled to the profile's rate and encoded as its codec, and the loudness processing is applied
  on the way.
- **Container, file extension and start time code** follow the profile (the source time code is kept).
- **Every copy is checked again** against the target profile, and the result is shown with the export.

## Watch folder service (Docker, web interface)

```bash
docker compose up -d --build        # then open http://<host>:8080/
```

Edit `docker-compose.yml` first: mount your watch folders under `/watch` (read-only is enough), and
optionally a network share (there is an SMB/CIFS example). On first start, `/watch` becomes a watch
folder with the XDCAM HD422 1080i50 profile. Add more folders, each with its own profile, under *Settings*.

How it behaves:

- **Files are only read.** Nothing is locked, moved, renamed or written next to them. Reports
  go to the data folder, or to a reports folder you choose.
- **Files still being copied are left alone.** A file is checked once its size and time stamp have
  not changed for the *stability time* (default 15 s), and once it can be opened.
- **Renaming or moving a file is fine.** The file is recognised by its identity (inode, size,
  time stamp). If it is being checked, the check restarts under the new name. A finished
  result follows the file, and its reports are re-issued under the new name.
- **A file that changes while it is checked** is cancelled and checked again once it is stable.
  A file that disappears is cancelled. If it comes back (e.g. a share is remounted), its result is restored.
- **Changing a folder's profile** applies to queued and new files. Finished files keep their
  result; *Check again* checks them with the new profile.
- **Conformed copies** can be exported automatically per watch folder: *when the check fails*
  or *for every file*. Each folder has its own output format (source format or a profile) and
  export folder; sub-folders are mirrored, and the export folder must be outside the watch
  folders. *Export conformed* in a file's details does it on request.
- **Cancel** any single check (✕). It stays cancelled until you click *Check again* or the file changes.
- **Pause all** suspends every running check at once, so they stop reading and the network is free
  for other work. No new checks start until **Resume all**. Suspended checks then continue where they
  stopped. Without pausing, *Max. read speed per file* caps how fast each file is read.
- A watch folder that can't be read (share offline) is shown as an error. Its files are not
  marked missing.
- The checks run at low CPU priority (`BFC_NICE`, default 10).

The web interface shows every file with its status, progress and time left, and the verdict with
the failed checks. The detail view has all checks, a loudness-over-time graph with a true-peak strip,
the passages over the ceiling (with time code), the video bitstream data and the streams.
TXT and JSON reports can be downloaded there. Links like `http://host:8080/#file=12` open a file's
details directly.

Configuration:

| Variable | Default | Meaning |
|---|---|---|
| `BFC_CONFIG_DIR` | `/config` | `config.json` (watch folders, settings) and `profiles.json` |
| `BFC_DATA_DIR` | `/data` | state database, reports, loudness curves |
| `BFC_WATCH` | `/watch` | folders watched on first start (`:`-separated) |
| `BFC_PROFILE` | `xdcam-hd422-1080i50` | their profile |
| `BFC_PORT` | `8080` | web port |
| `BFC_WEB_PASSWORD` | – | turns on a login (HTTP basic auth, user `BFC_WEB_USER`, default `admin`) |
| `BFC_NICE` | `10` | CPU niceness of the checks |

Without Docker: `python -m broadcastchecker --server --config ./config --data ./data` (needs
ffmpeg/ffprobe on `PATH`, or `python tools/fetch_ffmpeg.py`). The desktop packages also run it:
`BroadcastFileChecker --server`. Pausing suspends processes on Linux and macOS. On Windows a paused
check is restarted from the beginning on resume.

## Desktop app

1. Start `BroadcastFileChecker` (Linux) or `BroadcastFileChecker.exe` (Windows).
2. Choose the **format profile** at the top right. Choosing one also sets its loudness target, which
   you can still change. *None* measures loudness only.
3. Drop files onto the window. They are checked right away (several in parallel). The *Format*
   column shows the result. The details pane below lists every check.
4. Optionally export loudness-conformed copies. Choose the processing mode, the output **format**
   (*Same as source* or a profile such as XDCAM HD422 1080i50) and the folder, then click
   **Export conformed files**. Copies in a profile's format are checked against it afterwards.
5. **Save report…** writes TXT, CSV or JSON reports (with the format check).

Output files are named `<name>_r128.<ext>`, next to the source file unless you choose an output folder.
Source files are never overwritten.

### Command line

```
BroadcastFileChecker --cli FILES... [--profile ID|none] [--profiles-file JSON] [--list-profiles]
                     [--read-limit MBIT] [-e] [-f same|PROFILE] [-m both|loudness|limit] [-t -23] [-p -3]
                     [-o OUTDIR] [-s _r128] [-y] [--no-clip] [--dual-mono]
                     [--pairing auto|pairs|streams] [-r report.json]
                     [--peak-log peaks.csv] [--loudness-log loudness.csv] [--graph GRAPH_DIR]
```

Without `-e` it only checks. With `-e -f xdcam-hd422-1080i50` the copies are written as XDCAM HD422;
the copy's check then decides the exit code. `-t`/`-p`/`--tolerance` override the profile's loudness target.
The exit code is 0 when every file passes, 3 when something fails (format or loudness), and 1 on errors.

## Loudness meter and normaliser

- Desktop app: import files by drag & drop, files or whole folders (WAV/BWF, FLAC, MP3, AAC/M4A,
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
- **Same format out** (unless a target format is chosen, see above): same container and audio
  codec, bitrate, sample rate, channel layout and bit depth. Video, subtitles, chapters, metadata, languages and dispositions are copied untouched.
  Streams that need no change are stream-copied rather than re-encoded.
- **Verified output**: every export is measured again. If a lossy encoder (AAC, MP3, AC-3, …)
  pushes the true peak over the ceiling or moves the loudness, the app corrects and re-exports
  (up to 4 passes) and keeps the best pass.
- Reports in TXT (with the peak log), CSV or JSON (everything, including the peak log), and a
  details pane for the selected files.

## Downloads / building

Pre-built Linux and Windows packages are produced by GitHub Actions (`.github/workflows/build.yml`).
Pushing a `v*` tag publishes them as a release. The same workflow builds and tests the Docker image
of the watch-folder service (`docker/server.Dockerfile`, a Python slim image with the same FFmpeg
build and no other dependencies). For `v*` tags it pushes the image to the GitHub Container Registry
(`ghcr.io/<owner>/<repo>`).

The app is compiled with **[Nuitka](https://nuitka.net)**. The Python code is translated to C and
compiled to a native executable, so **no source code (.py/.pyc) ships** in the package; the build
script checks for this. The package is a folder holding the executable, the Qt runtime and a
bundled FFmpeg, so users don't need to install anything.

**Build both platforms locally (Docker), the same way GitHub Actions does:**

```bash
tools/docker-build.sh            # Linux + Windows
tools/docker-build.sh linux      # or just one of them
```

This produces `dist/BroadcastFileChecker-<version>-linux-x64.tar.gz` and `dist/BroadcastFileChecker-<version>-windows-x64.zip`.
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
python -m broadcastchecker          # GUI;  add --cli --help or --server --help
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
