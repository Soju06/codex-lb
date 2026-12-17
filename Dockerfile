# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv-bin

FROM rust:1.100.1-slim-trixie AS native-egress-build

WORKDIR /src

COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/target \
    cargo build --release --locked --package codex-lb-egress-worker --bin codex-lb-native-egress \
    && cp target/release/codex-lb-native-egress /tmp/codex-lb-native-egress

FROM oven/bun:1.4.5-alpine AS frontend-build

WORKDIR /app/frontend

COPY frontend/package.json frontend/bun.lock ./
RUN --mount=type=cache,target=/root/.bun/install/cache \
    bun install --frozen-lockfile

COPY frontend ./
RUN bun run build

FROM python:3.15-slim-trixie AS python-build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy

WORKDIR /app

COPY --from=uv-bin /uv /uvx /usr/local/bin/

RUN python -m venv --without-pip /opt/venv
ENV PATH="/opt/venv/bin:/usr/local/bin:$PATH"

COPY pyproject.toml uv.lock ./
# zstandard must build from source until it publishes CPython 3.15 wheels.
RUN --mount=type=cache,target=/root/.cache/uv \
    apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends gcc libc6-dev \
    && uv sync --frozen --no-dev --no-install-project --extra metrics --extra tracing \
    && apt-get purge -y --auto-remove gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

FROM python:3.15-slim-trixie AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --only-upgrade \
        apt bsdutils gzip libapt-pkg7.0 libblkid1 libc-bin libc6 libcap2 libmount1 libpcre2-8-0 \
        libsmartcols1 libsqlite3-0 libssl3t64 \
        libsystemd0 libudev1 libuuid1 libzstd1 login.defs openssl passwd \
        perl-base sed util-linux zlib1g \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        openssl-provider-legacy \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip uninstall -y pip setuptools wheel || true \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.* \
    && rm -rf /usr/local/lib/python*/site-packages/pip* \
        /usr/local/lib/python*/site-packages/setuptools* \
        /usr/local/lib/python*/site-packages/wheel*

RUN adduser --disabled-password --gecos "" app \
    && mkdir -p /var/lib/codex-lb \
    && chown -R app:app /var/lib/codex-lb

COPY --from=python-build /opt/venv /opt/venv
COPY --from=native-egress-build /tmp/codex-lb-native-egress /usr/local/bin/codex-lb-native-egress
COPY --chown=app:app app app
COPY --chown=app:app config config
COPY --chown=app:app scripts scripts
COPY --chown=app:app --from=frontend-build /app/app/static app/static

# The runtime image copies source files instead of installing the project, so
# recreate the console-script entry point that pyproject would normally install.
RUN chmod +x /app/scripts/docker-entrypoint.sh \
    && chmod +x /usr/local/bin/codex-lb-native-egress \
    && printf '%s\n' '#!/bin/sh' 'exec python -m app.cli "$@"' > /usr/local/bin/codex-lb \
    && chmod +x /usr/local/bin/codex-lb

USER app
RUN test -z "$(find /app/app /app/config /app/scripts -type f ! -readable -print -quit)"
EXPOSE 2455 1455

CMD ["/app/scripts/docker-entrypoint.sh"]
