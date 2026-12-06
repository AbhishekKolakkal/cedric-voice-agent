# syntax=docker/dockerfile:1
# Cedric voice agent worker (LiveKit Agents, production mode).
#   build:  docker compose build      run:  docker compose up -d
# Stage 1 builds the Python virtualenv; stage 2 is the slim runtime with
# Playwright's headless Chromium, its system libraries and fonts.

FROM python:3.12-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY requirements.txt /tmp/requirements.txt
# pytest is for development only
RUN grep -v '^pytest' /tmp/requirements.txt > /tmp/req.txt \
 && pip install -r /tmp/req.txt \
 && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} + \
 && find /opt/venv -name '*.pyc' -delete


FROM python:3.12-slim-bookworm
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    CEDRIC_ENV=production

COPY --from=build /opt/venv /opt/venv

# Chromium headless shell + every system library it needs (--with-deps), plus
# fonts so pages render like a desktop browser (Liberation, DejaVu, Noto incl.
# emoji, CJK). libatomic1 is needed by Playwright's own Node. Then drop the apt lists.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && playwright install --with-deps --only-shell chromium \
 && apt-get install -y --no-install-recommends fonts-dejavu-core fonts-noto-core \
 && rm -rf /var/lib/apt/lists/* /tmp/* \
 && chmod -R a+rX /ms-playwright

RUN useradd --create-home --uid 10001 cedric
WORKDIR /app
COPY --chown=cedric:cedric app ./app
COPY --chown=cedric:cedric knowledge ./knowledge
COPY --chown=cedric:cedric config.yaml config.production.yaml ./
RUN mkdir -p logs && chown cedric:cedric logs

USER cedric
# Model files the plugins fetch on first use, baked into the image so the
# container starts without downloads (Silero's model ships inside the package).
RUN python -m app.voice.worker download-files

# The worker's health endpoint (production mode) answers on 8081 inside the
# container; nothing is published, the worker only connects out to LiveKit.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8081/', timeout=4).status == 200 else 1)"

# "start" = production mode: idle processes are spawned (and prewarmed: Silero
# VAD + imports) as soon as the container starts.
CMD ["python", "-m", "app.voice.worker", "start"]
