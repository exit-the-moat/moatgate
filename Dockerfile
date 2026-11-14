# syntax=docker/dockerfile:1.7
# Drawbridge image, multi-stage (plan section 7).
#
#   docker build --target fake -t drawbridge:fake .     # slim fake-mode image (no cards): UI + control plane
#   docker build --target tt   -t drawbridge:tt   .     # card image: TODO, needs the tt-metal base (phase 1a)
#
# The default target (last stage) is `fake` until the tt-metal runtime layer exists.
# Weights, caches, plugins, DB and logs never go into the image: everything with state lives on /data.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm-slim

# ---------------------------------------------------------------- 1. web UI (static files)
FROM ${NODE_IMAGE} AS ui
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build -- --outDir /static --emptyOutDir

# ---------------------------------------------------------------- 2. control plane wheel
FROM ${PYTHON_IMAGE} AS wheel
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY --from=ui /static ./src/drawbridge/static
RUN pip wheel --no-deps --wheel-dir /wheels .

# ---------------------------------------------------------------- 3. runtime base (shared by fake and tt)
FROM ${PYTHON_IMAGE} AS runtime-base
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini curl git ca-certificates util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system drawbridge && useradd --system --gid drawbridge --home /data --shell /usr/sbin/nologin drawbridge \
 && useradd --system --gid drawbridge --home /nonexistent --shell /usr/sbin/nologin runner \
 && useradd --system --home /nonexistent --shell /usr/sbin/nologin builder
# The control plane gets its own venv so it never disturbs the tt-metal Python env of the card image.
RUN python -m venv /opt/drawbridge/venv
COPY --from=wheel /wheels /wheels
RUN /opt/drawbridge/venv/bin/pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
COPY deploy/entrypoint.sh /usr/local/bin/drawbridge-entrypoint
COPY LICENSE /licenses/drawbridge/LICENSE
ENV PATH=/opt/drawbridge/venv/bin:$PATH \
    DRAWBRIDGE_DATA=/data \
    DRAWBRIDGE_HOST=0.0.0.0 \
    DRAWBRIDGE_PORT=8090 \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=4 \
  CMD curl -fsS http://127.0.0.1:8090/api/health || exit 1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/drawbridge-entrypoint"]
CMD ["python", "-m", "drawbridge"]

# ---------------------------------------------------------------- 4. card image (STUB)
# TODO(phase 1a): base this stage on the tt-metal release chosen in phase 0 (v0.82.0 if final, else v0.81.1):
#   either a Tenstorrent release image/wheel of that tag, or our own tt-metal build in a builder stage.
#   It needs: tt-metal + ttnn Python env, tt-smi, ffmpeg (mp3 for TTS), faster-whisper (CPU STT), and the licence
#   notices of everything in the image under /licenses. Don't build tt-metal here until phase 1a decides the base.
FROM runtime-base AS tt
LABEL org.opencontainers.image.description="Drawbridge card image (stub: no tt-metal runtime yet)"
ENV DRAWBRIDGE_TT_METAL=none

# ---------------------------------------------------------------- 5. fake mode (default)
FROM runtime-base AS fake
LABEL org.opencontainers.image.title="drawbridge" \
      org.opencontainers.image.description="Drawbridge in fake mode: control plane, gateway and web UI without cards" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/exit-the-moat/drawbridge"
ENV DRAWBRIDGE_FAKE=1
