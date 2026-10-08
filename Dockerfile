# Debian 13 "trixie" base: current chrony, OpenSSH and SRT tools.
FROM python:3.13-slim-trixie

# FFmpeg release branch to install (static GPL build by BtbN, linked from ffmpeg.org's download
# page): includes libsrt, libx264, AAC, tee/HLS/DASH/RTP muxers and the analysis filters.
# "latest" follows the newest point release of the branch (9.0.x). For a fully reproducible image,
# set FFMPEG_TAG to a dated release tag, e.g. autobuild-2026-10-06-12-55.
ARG FFMPEG_BRANCH=9.0
ARG FFMPEG_TAG=latest
ARG TARGETARCH

# srt-tools = srt-live-transmit (byte-transparent SRT <-> UDP/multicast with link stats)
# openssl   = self-signed HTTPS certificate + backup encryption
# chrony    = NTP client (primary/backup servers); openssh-client = ssh/scp for remote backups
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends srt-tools tini ca-certificates openssl chrony openssh-client \
        curl xz-utils; \
    case "${TARGETARCH:-amd64}" in \
        amd64) arch=linux64 ;; \
        arm64) arch=linuxarm64 ;; \
        *) echo "unsupported architecture: ${TARGETARCH}"; exit 1 ;; \
    esac; \
    name="ffmpeg-n${FFMPEG_BRANCH}-latest-${arch}-gpl-${FFMPEG_BRANCH}"; \
    base="https://github.com/BtbN/FFmpeg-Builds/releases/download/${FFMPEG_TAG}"; \
    cd /tmp; \
    curl -fsSL -o "${name}.tar.xz" "${base}/${name}.tar.xz"; \
    curl -fsSL -o checksums.sha256 "${base}/checksums.sha256"; \
    grep " ${name}.tar.xz\$" checksums.sha256 | sha256sum -c -; \
    tar -xJf "${name}.tar.xz"; \
    install -m 0755 "${name}/bin/ffmpeg" "${name}/bin/ffprobe" /usr/local/bin/; \
    rm -rf /tmp/ffmpeg-* /tmp/checksums.sha256; \
    apt-get purge -y --auto-remove curl xz-utils; \
    rm -rf /var/lib/apt/lists/*; \
    ffmpeg -hide_banner -version | head -1; \
    ffmpeg -hide_banner -protocols | grep -qw srt; \
    ffmpeg -hide_banner -encoders | grep -qw libx264; \
    command -v srt-live-transmit chronyd chronyc ssh ssh-keygen ssh-keyscan

# Unprivileged account the app drops to after fixing folder ownership (PUID/PGID can change the ids;
# app/privdrop.py adds a matching account at start if needed).
RUN groupadd -g 1000 streamcaster && \
    useradd -u 1000 -g 1000 -d /data/db -M -s /usr/sbin/nologin streamcaster

WORKDIR /opt/streamcaster
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

ENV MEDIA_ROOT=/media \
    OUTPUT_ROOT=/data/out \
    DB_PATH=/data/db/streamcaster.db \
    HTTP_HOST=0.0.0.0 \
    HTTP_PORT=8080 \
    HTTPS_PORT=8443 \
    TLS_CERT=/certs/cert.pem \
    TLS_KEY=/certs/key.pem \
    MAX_STREAMS=20 \
    MAX_MBPS=500 \
    PUID=1000 \
    PGID=1000 \
    PYTHONUNBUFFERED=1

HEALTHCHECK --interval=30s --timeout=6s --start-period=15s CMD ["python", "-m", "app.health"]

# Starts as root only to chown its own folders, then switches to PUID/PGID (app/privdrop.py).
# tini reaps the ffmpeg children and forwards SIGTERM so playouts shut down cleanly.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.run"]
