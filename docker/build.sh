#!/bin/sh
# Runs inside the build containers (locally via tools/docker-build.sh and in GitHub Actions).
#   docker/build.sh linux|windows
set -eu
PLAT="$1"
cd /src
# hand the results back to the invoking user - also when the build fails
restore_owner() {
  if [ -n "${HOST_UID:-}" ]; then
    chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" dist build vendor .cache 2>/dev/null || true
  fi
}
trap restore_owner EXIT
python3_host() { if command -v python3.12 >/dev/null; then python3.12 "$@"; else python3 "$@"; fi; }
# FFmpeg is fetched with the container's Linux Python (HTTPS under Wine is unreliable).
python3_host tools/fetch_ffmpeg.py "$PLAT"
if [ "$PLAT" = linux ]; then
  python -m pytest -q tests
  python build.py
else
  # build.py runs under Wine with the Windows Python.
  $PY 'Z:\src\build.py'
  wineserver -w || true
  # Smoke test of the built exe under Wine: measure + export (CLI) and GUI start-up.
  APP='Z:\src\dist\windows\BroadcastFileChecker'
  T=/tmp/smoke; rm -rf "$T"; mkdir -p "$T"
  wine "$APP\ffmpeg\bin\ffmpeg.exe" -v error -f lavfi -i "sine=f=1000:d=5" -af "pan=stereo|c0=c0|c1=c0" \
       -c:a pcm_s24le 'Z:\tmp\smoke\test.wav'
  wine "$APP\BroadcastFileChecker.exe" --cli 'Z:\tmp\smoke\test.wav' --profile none -e -o 'Z:\tmp\smoke\out' \
       -r 'Z:\tmp\smoke\out\report.json' > "$T/cli.txt" 2>&1 || { cat "$T/cli.txt"; exit 1; }
  grep -q '"output_conforms": true' "$T/out/report.json" || { cat "$T/cli.txt"; exit 1; }
  echo "Windows smoke test passed under Wine (CLI measure + export conforms)"
  # The GUI cannot be checked under Wine: Qt 6 colour management calls
  # mscms.dll!WcsCreateIccProfile, which Wine does not implement. GitHub Actions starts
  # the GUI on a real Windows machine instead (job smoke-test-windows).
fi
