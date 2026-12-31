# Mise as one container: the site, plus the Cloudflare tunnel when MISE_TUNNEL=on.
# Build from the root of the commit to run:  docker build -f ops/container/Dockerfile -t mise:<commit> .
FROM cloudflare/cloudflared:2026.6.0@sha256:ba461b8aa9c042156dbd39c38657fe7431bafa063220eab8d5330a523863da9f AS cloudflared

FROM python:3.12.13-slim-trixie@sha256:229a2c5bfa27522db7815ea81f9bed70af17ccb9de9fc7ad142b1877b5830d36
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared

# Same path as the systemd install, so any path stored in the database still resolves.
WORKDIR /opt/mise
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
# Named folders only: a stray .env or data/ in the build folder never enters the image.
COPY app ./app
COPY migrations ./migrations
COPY static ./static
COPY templates ./templates
COPY ops/container/start.sh /usr/local/bin/mise-start
COPY ops/container/backup.py /usr/local/lib/mise-backup.py

# TMPDIR: large uploads spool to the data disk, not to memory.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=America/New_York TMPDIR=/opt/mise/data/tmp
USER 1000:1000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8400/healthz', timeout=4)"]
ENTRYPOINT ["tini", "-g", "--", "mise-start"]
