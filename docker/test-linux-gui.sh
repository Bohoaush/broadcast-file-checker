#!/bin/sh
# Start the built Linux app with the real X11 (xcb) Qt plugin on a deliberately bare system:
# a fresh Debian with only baseline desktop libraries (X11/xcb core, OpenGL/EGL, fontconfig, dbus)
# and a virtual X server - none of the xcb-util libraries Qt also needs.
#   docker/test-linux-gui.sh [dist/linux/BroadcastFileChecker]
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$(cd "${1:-$ROOT/dist/linux/BroadcastFileChecker}" && pwd)"
docker run --rm -v "$APP:/app:ro" debian:12-slim sh -c '
  set -e
  apt-get update -qq >/dev/null
  apt-get install -y -qq --no-install-recommends xvfb xauth libxcb1 libx11-6 libx11-xcb1 libgl1 libegl1 \
      libfontconfig1 libfreetype6 libdbus-1-3 libglib2.0-0 fonts-dejavu-core >/dev/null
  missing=$(ldd /app/PySide6/qt-plugins/platforms/libqxcb.so | grep "not found" || true)
  if [ -n "$missing" ]; then echo "xcb plugin dependencies missing:"; echo "$missing"; exit 1; fi
  set +e
  QT_QPA_PLATFORM=xcb timeout 15 xvfb-run -a /app/BroadcastFileChecker > /tmp/gui.log 2>&1
  rc=$?
  set -e
  if [ "$rc" != 124 ]; then echo "GUI exited early (code $rc):"; cat /tmp/gui.log; exit 1; fi
  echo "Linux GUI started on X11 (xcb) on a bare Debian 12"'
