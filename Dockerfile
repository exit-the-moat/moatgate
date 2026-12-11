# syntax=docker/dockerfile:1.7
# Moatgate image, multi-stage (plan section 7).
#
#   docker build --target fake -t moatgate:fake .     # slim fake-mode image (no cards): UI + control plane
#   docker build --target tt   -t moatgate:tt   .     # card image: TODO, needs the tt-metal base (phase 1a)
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
COPY --from=ui /static ./src/moatgate/static
RUN pip wheel --no-deps --wheel-dir /wheels .

# ---------------------------------------------------------------- 3. runtime base (shared by fake and tt)
FROM ${PYTHON_IMAGE} AS runtime-base
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini curl git ca-certificates util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system moatgate && useradd --system --gid moatgate --home /data --shell /usr/sbin/nologin moatgate \
 && useradd --system --gid moatgate --home /nonexistent --shell /usr/sbin/nologin runner \
 && useradd --system --home /nonexistent --shell /usr/sbin/nologin builder
# The control plane gets its own venv so it never disturbs the tt-metal Python env of the card image.
RUN python -m venv /opt/moatgate/venv
COPY --from=wheel /wheels /wheels
RUN /opt/moatgate/venv/bin/pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
COPY deploy/entrypoint.sh /usr/local/bin/moatgate-entrypoint
COPY LICENSE /licenses/moatgate/LICENSE
ENV PATH=/opt/moatgate/venv/bin:$PATH \
    MOATGATE_DATA=/data \
    MOATGATE_HOST=0.0.0.0 \
    MOATGATE_PORT=8090 \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=4 \
  CMD curl -fsS http://127.0.0.1:8090/api/health || exit 1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/moatgate-entrypoint"]
CMD ["python", "-m", "moatgate"]

# ---------------------------------------------------------------- 4. card image (Tenstorrent Blackhole tt-metal base)
ARG TT_BASE_IMAGE=ghcr.io/tenstorrent/tt-inference-server/vllm-tt-metal-src-release-ubuntu-22.04-amd64:0.20.0-de59f8a-03fa3af
FROM ${TT_BASE_IMAGE} AS tt
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini curl git ca-certificates util-linux ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && (getent group moatgate >/dev/null || groupadd --system moatgate) \
 && (id -u moatgate >/dev/null 2>&1 || useradd --system --gid moatgate --home /data --shell /usr/sbin/nologin moatgate) \
 && (id -u runner >/dev/null 2>&1 || useradd --system --gid moatgate --home /nonexistent --shell /usr/sbin/nologin runner) \
 && (id -u builder >/dev/null 2>&1 || useradd --system --home /nonexistent --shell /usr/sbin/nologin builder)
COPY --from=runtime-base /opt/moatgate/venv /opt/moatgate/venv
COPY deploy/entrypoint.sh /usr/local/bin/moatgate-entrypoint
COPY LICENSE /licenses/moatgate/LICENSE
ENV PATH=/opt/moatgate/venv/bin:$PATH \
    MOATGATE_DATA=/data \
    MOATGATE_HOST=0.0.0.0 \
    MOATGATE_PORT=8090 \
    MOATGATE_FAKE=0 \
    MOATGATE_TT_METAL=de59f8a \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8090
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=4 \
  CMD curl -fsS http://127.0.0.1:8090/api/health || exit 1
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/moatgate-entrypoint"]
CMD ["python", "-m", "moatgate"]

# ---------------------------------------------------------------- 5. fake mode (default)
FROM runtime-base AS fake
LABEL org.opencontainers.image.title="moatgate" \
      org.opencontainers.image.description="Moatgate in fake mode: control plane, gateway and web UI without cards" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/exit-the-moat/moatgate"
ENV MOATGATE_FAKE=1
