#!/bin/sh
# Build BroadcastFileChecker for Linux and/or Windows in Docker - the same images and steps as GitHub Actions.
#   tools/docker-build.sh            # both
#   tools/docker-build.sh linux      # only Linux
#   tools/docker-build.sh windows    # only Windows
# Results: dist/BroadcastFileChecker-<version>-linux-x64.tar.gz, dist/BroadcastFileChecker-<version>-windows-x64.zip
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGETS="${*:-linux windows}"
for plat in $TARGETS; do
  case "$plat" in linux|windows) ;; *) echo "unknown target: $plat" >&2; exit 2 ;; esac
  image="bfc-build-$plat"
  if [ -z "${SKIP_IMAGE_BUILD:-}" ]; then  # CI builds the image itself (with layer caching)
    echo "==> building image $image"
    docker build -t "$image" -f "$ROOT/docker/$plat.Dockerfile" "$ROOT"
  fi
  echo "==> building BroadcastFileChecker for $plat"
  mkdir -p "$ROOT/.cache/linux"
  # Linux: persistent Nuitka/ccache cache. Windows: the MinGW toolchain is already baked into the image.
  cache=""
  [ "$plat" = linux ] && cache="-v $ROOT/.cache/linux:/cache -e NUITKA_CACHE_DIR=/cache"
  # shellcheck disable=SC2086
  docker run --rm -v "$ROOT:/src" $cache \
    -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
    "$image" /src/docker/build.sh "$plat"
  if [ "$plat" = linux ]; then
    echo "==> GUI start-up test on a bare Debian (real X11 platform plugin)"
    "$ROOT/docker/test-linux-gui.sh" "$ROOT/dist/linux/BroadcastFileChecker"
  fi
done
ls -la "$ROOT"/dist/*.tar.gz "$ROOT"/dist/*.zip 2>/dev/null || true
