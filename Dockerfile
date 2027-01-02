# RGB MoCap Linux Web Studio container image (CUDA 12.8 runtime + KasmVNC + single-port portal)
ARG BASE_IMAGE=nvidia/cuda:12.8.0-runtime-ubuntu24.04
FROM ${BASE_IMAGE}

ARG INSTALL_ALGO=flow
ARG WITH_BLENDER=0
ARG KASMVNC_VERSION=1.5.2
ARG PREINSTALL_RUNTIME=0

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    RGB_MOCAP_DATA=/data \
    PATH="/root/.local/bin:${PATH}"

# Core runtime, X11/Openbox kiosk, fonts, audio, and build prerequisites
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    git \
    curl \
    zstd \
    ffmpeg \
    cmake \
    build-essential \
    openbox \
    xvfb \
    x11-utils \
    x11-xserver-utils \
    mesa-utils \
    fonts-noto-cjk \
    fonts-wqy-microhei \
    xterm \
    openssl \
    iproute2 \
    pulseaudio \
    pulseaudio-utils \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install KasmVNC .deb matching the detected Ubuntu codename and dpkg architecture
RUN set -eux; \
    CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME}")"; \
    ARCH="$(dpkg --print-architecture)"; \
    DEB_URL="$(python3 -c "import json, sys, urllib.request; \
ver, codename, arch = sys.argv[1], sys.argv[2], sys.argv[3]; \
fallback = f'https://github.com/kasmtech/KasmVNC/releases/download/v{ver}/kasmvncserver_{codename}_{ver}_{arch}.deb'; \
url = fallback; \
\
exec(\"try:\\n req = urllib.request.Request(f'https://api.github.com/repos/kasmtech/KasmVNC/releases/tags/v{ver}', headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'RGBMocap4linux-Docker'})\\n assets = json.load(urllib.request.urlopen(req, timeout=20)).get('assets', [])\\n matches = [a['browser_download_url'] for a in assets if a.get('name', '').startswith('kasmvncserver_') and a.get('name', '').endswith(f'_{arch}.deb') and codename in a.get('name', '') and 'dbgsym' not in a.get('name', '')]\\n exact = [u for u in matches if f'kasmvncserver_{codename}_{ver}_{arch}.deb' in u]\\n url = exact[0] if exact else (matches[0] if matches else fallback)\\nexcept Exception:\\n pass\"); \
print(url)" "${KASMVNC_VERSION}" "${CODENAME}" "${ARCH}")"; \
    echo "Downloading KasmVNC from: ${DEB_URL}"; \
    curl -fL --retry 3 -o /tmp/kasmvncserver.deb "${DEB_URL}"; \
    apt-get update; \
    apt-get install -y --no-install-recommends /tmp/kasmvncserver.deb; \
    rm -f /tmp/kasmvncserver.deb; \
    rm -rf /var/lib/apt/lists/*

# Install uv package manager
RUN curl -LsSf https://astral.sh/uv/install.sh | sh

WORKDIR /workspace/RGBMocap4linux
COPY . /workspace/RGBMocap4linux

# Optional pre-installation of Python/PyTorch algorithm runtime(s)
RUN if [ "${PREINSTALL_RUNTIME}" = "1" ]; then \
        EXTRA_FLAGS=""; \
        if [ "${WITH_BLENDER}" != "1" ]; then EXTRA_FLAGS="--skip-blender"; fi; \
        ./scripts/setup/install_linux.sh --algo "${INSTALL_ALGO}" ${EXTRA_FLAGS}; \
    fi

RUN mkdir -p /data

EXPOSE 6900 6901 6902

CMD ["./scripts/web/rgbmocap-web.sh", "start", "--single-port", "--listen-all", "--foreground"]
