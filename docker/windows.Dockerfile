# Windows build environment: Wine + official Windows CPython (NuGet package) + Nuitka with MinGW64.
# Nuitka cannot cross-compile, so the Windows toolchain itself runs under Wine.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg unzip xz-utils python3 python3-pefile \
      gcc-mingw-w64-x86-64 xvfb xauth \
 && mkdir -pm755 /etc/apt/keyrings \
 && curl -fsSL https://dl.winehq.org/wine-builds/winehq.key | gpg --dearmor -o /etc/apt/keyrings/winehq-archive.key \
 && curl -fsSL -o /etc/apt/sources.list.d/winehq-noble.sources https://dl.winehq.org/wine-builds/ubuntu/dists/noble/winehq-noble.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends winehq-stable \
 && rm -rf /var/lib/apt/lists/*

ENV WINEPREFIX=/opt/wine WINEARCH=win64 WINEDEBUG=-all WINEDLLOVERRIDES="mscoree,mshtml=" XDG_RUNTIME_DIR=/tmp/xdg
RUN mkdir -p -m 700 /tmp/xdg
RUN wineboot --init && wineserver -w

# Last CPython 3.12 release with official Windows binaries.
ARG PYTHON_VERSION=3.12.10
RUN curl -fsSL -o /tmp/python.nupkg "https://www.nuget.org/api/v2/package/python/${PYTHON_VERSION}" \
 && mkdir -p /tmp/py && unzip -q /tmp/python.nupkg 'tools/*' -d /tmp/py \
 && mkdir -p "$WINEPREFIX/drive_c/Python" && cp -r /tmp/py/tools/. "$WINEPREFIX/drive_c/Python/" \
 && rm -rf /tmp/py /tmp/python.nupkg
ENV PY="wine C:\\Python\\python.exe"

COPY requirements.txt requirements-build.txt /tmp/req/
RUN $PY -m ensurepip --upgrade >/dev/null \
 && $PY -m pip install --no-cache-dir --disable-pip-version-check -r 'Z:\tmp\req\requirements-build.txt' \
 && wineserver -w

# Qt for Windows needs the Windows system ICU, which Wine lacks: install a build-time stub
# into System32 (see docker/make_icu_stub.py - never part of the built application).
COPY docker/make_icu_stub.py /tmp/icu/
RUN python3 /tmp/icu/make_icu_stub.py "$WINEPREFIX/drive_c/Python/Lib/site-packages/PySide6" /tmp/icu \
 && for c in /tmp/icu/*.c; do \
      x86_64-w64-mingw32-gcc -shared -O2 -o "$WINEPREFIX/drive_c/windows/system32/$(basename "$c" .c).dll" "$c"; \
    done \
 && $PY -c "import PySide6.QtCore, PySide6.QtGui, PySide6.QtWidgets; print('Qt', PySide6.QtCore.qVersion())" \
 && wineserver -w && rm -rf /tmp/icu

# Warm up Nuitka: downloads the MinGW64 compiler into the image and proves the toolchain works.
COPY docker/hello.py /tmp/hello/hello.py
RUN cd /tmp/hello && $PY -m nuitka --mingw64 --assume-yes-for-downloads --experimental=force-dependencies-pefile \
      --standalone 'Z:\tmp\hello\hello.py' \
 && wine 'Z:\tmp\hello\hello.dist\hello.exe' && wineserver -w && rm -rf /tmp/hello
