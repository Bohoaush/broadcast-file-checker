#!/bin/sh
# Adds LoudnessOffline to the desktop application menu for the current user.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$APPS"
cat > "$APPS/loudnessoffline.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=LoudnessOffline
Comment=EBU R128 loudness meter and normaliser
Exec="$DIR/LoudnessOffline" %F
Icon=$DIR/icon.png
Terminal=false
Categories=AudioVideo;Audio;
MimeType=audio/x-wav;audio/flac;audio/mpeg;audio/mp4;audio/ogg;video/mp4;video/quicktime;video/x-matroska;video/mxf;video/mp2t;
DESKTOP
echo "Installed menu entry: $APPS/loudnessoffline.desktop"
