# Linux build environment. Ubuntu 22.04 (glibc 2.35) so the binary also runs on older distros.
FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
RUN apt-get update \
 && apt-get install -y --no-install-recommends software-properties-common gpg-agent ca-certificates curl xz-utils \
 && add-apt-repository -y ppa:deadsnakes/ppa \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      python3.12 python3.12-dev python3.12-venv gcc g++ make ccache zlib1g-dev \
      libegl1 libgl1 libxkbcommon0 libxkbcommon-x11-0 libfontconfig1 libfreetype6 libdbus-1-3 libglib2.0-0 \
      libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 \
      libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 libx11-xcb1 libxrender1 libxi6 \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-build.txt /tmp/req/
RUN python3.12 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r /tmp/req/requirements-build.txt
ENV PATH=/opt/venv/bin:$PATH
