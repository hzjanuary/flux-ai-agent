FROM ghcr.io/astral-sh/uv:0.9.7@sha256:ba4857bf2a068e9bc0e64eed8563b065908a4cd6bfb66b531a9c424c8e25e142 AS uv
# Both stages must use the same Python/musl environment. The digest pins the
# upstream base; version floors require patched packages from Alpine 3.24.
FROM python:3.12-alpine3.24@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 AS python-base
RUN apk add --no-cache --upgrade \
    'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32' \
    'krb5-libs>=1.22.3-r0' 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' \
    'zlib>=1.4-r0' 'sqlite-libs>=3.54.1-r0'

FROM python-base AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE NOTICE ./
COPY flux ./flux
RUN uv sync --locked --no-dev --extra telegram --no-editable

FROM python-base
ARG SOURCE_REVISION=unreviewed
LABEL org.opencontainers.image.source="https://github.com/hzjanuary/flux-ai-agent" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.revision=$SOURCE_REVISION
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/flux
RUN addgroup -g 10001 flux && adduser -D -u 10001 -G flux -h /home/flux flux && \
    mkdir /data && chown flux:flux /data && chmod 0700 /data /home/flux
WORKDIR /app
RUN python -m pip uninstall --yes pip && \
    python -c "import ensurepip, pathlib, shutil; shutil.rmtree(pathlib.Path(ensurepip.__file__).parent)"
COPY --from=builder /app/.venv /app/.venv
COPY LICENSE NOTICE requirements.lock /app/
COPY docs/release/third-party-licenses.json /app/third-party-licenses.json
USER 10001:10001
VOLUME ["/data"]
ENTRYPOINT ["flux", "--config", "/data/config.json"]
CMD ["doctor"]
