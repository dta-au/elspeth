# syntax=docker/dockerfile:1
#
# Multi-stage build: the builder takes uv from an immutable image digest, uses
# the lock for both the build tools and runtime graph, then installs the exact
# local wheel without dependency resolution. The final stage copies only the
# runtime venv onto a fresh, pinned base and runs as a non-root UID with no
# further installation. There is no shell entrypoint or build tool at runtime.
#
# Base image is pinned by digest (not just the ``3.14-alpine`` tag) so a
# repository push behind that tag can never silently change what this
# image is built FROM.
FROM python:3.14-alpine@sha256:a18b20ad69e74df6cf6d2e1b1a260d7a1ecf5380fd83b310f83ba88c461cf894 AS builder

ARG GATEWAY_REVISION
RUN test -n "$GATEWAY_REVISION"

# The binary comes from the same digest-pinned source as the root release
# image. A mutable uv tag must never participate in this build.
COPY --from=ghcr.io/astral-sh/uv@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /build
COPY pyproject.toml uv.lock ./

# Install the locked runtime and build graphs before copying source so
# source-only changes can reuse this layer. The separate build venv keeps the
# pinned backend out of the shipped runtime environment.
RUN uv venv /build-venv && \
    VIRTUAL_ENV=/build-venv UV_PROJECT_ENVIRONMENT=/build-venv PATH="/build-venv/bin:$PATH" uv sync \
      --directory /build \
      --frozen \
      --no-default-groups \
      --group container-build \
      --no-install-project \
      --active

COPY LICENSE /build/LICENSE
COPY src /build/src

# Build with the backend already installed from the lock. Then create a clean
# runtime venv, sync only its locked third-party graph, and add the exact local
# wheel without dependency resolution.
RUN VIRTUAL_ENV=/build-venv PATH="/build-venv/bin:$PATH" uv build \
      --directory /build \
      --no-build-isolation \
      --wheel \
      --out-dir /dist && \
    uv venv /venv && \
    VIRTUAL_ENV=/venv UV_PROJECT_ENVIRONMENT=/venv PATH="/venv/bin:$PATH" uv sync \
      --directory /build \
      --frozen \
      --no-default-groups \
      --no-install-project \
      --active && \
    uv pip install --python /venv/bin/python --no-deps /dist/elspeth_llm_gateway-*.whl

COPY compiled_notices/ ./compiled_notices/
RUN --network=none /venv/bin/python -B -m compiled_notices.generate \
    compiled_notices/data /usr/share/doc/elspeth/compiled && \
    find /usr/share/doc/elspeth -type d -exec chmod 0755 {} + && \
    find /usr/share/doc/elspeth -type f -exec chmod 0444 {} +

FROM python:3.14-alpine@sha256:a18b20ad69e74df6cf6d2e1b1a260d7a1ecf5380fd83b310f83ba88c461cf894

ARG GATEWAY_REVISION
LABEL org.opencontainers.image.revision="${GATEWAY_REVISION}" \
    io.elspeth.llm-gateway.runtime-identity="elspeth-llm-gateway" \
    io.elspeth.llm-gateway.runtime-version="0.1.0" \
    io.elspeth.llm-gateway.contract-major="1" \
    io.elspeth.llm-gateway.adapter-name="reference_v1_invoke" \
    io.elspeth.llm-gateway.adapter-version="0.1.0" \
    io.elspeth.llm-gateway.adapter-api-major="1" \
    io.elspeth.llm-gateway.adapter-fingerprint="c808f926a4363ea458c481db1268d7104aa449e65f63c69e63c2cc3a3a06097f"

# PYTHONDONTWRITEBYTECODE: this image runs read-only (no writes outside
# /tmp); the interpreter must never attempt to write .pyc files next to the
# venv's site-packages. PATH puts the venv's absolute python/uvicorn ahead
# of the base image's system interpreter.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PATH="/venv/bin:$PATH"

# Temporary. The pinned base carries HIGH advisories in three system package
# groups: OpenSSL 3.5.9-r0 (CVE-2026-124709, fixed in 3.5.9-r2), BusyBox
# 1.37.0-r31 (CVE-2026-140044, fixed in 1.37.0-r32) and SQLite 3.53.4-r0
# (CVE-2026-119373, CVE-2026-119374 and CVE-2026-119379, fixed in 3.54.1-r0).
# On 2026-12-02 the `3.14-alpine` tag still shipped the first two, so there was
# no patched base to move to. This upgrades those packages and nothing else.
# Delete it when the base image is re-pinned to a digest that carries the fixes.
RUN apk add --no-cache --upgrade \
    "libcrypto3>=3.5.9-r2" "libssl3>=3.5.9-r2" \
    "busybox>=1.37.0-r32" "busybox-binsh>=1.37.0-r32" "ssl_client>=1.37.0-r32" \
    "sqlite-libs>=3.54.1-r0"

COPY --from=builder /venv /venv
COPY --from=builder /usr/share/doc/elspeth/compiled /usr/share/doc/elspeth/compiled

# The runtime runs only /venv. The base image's system pip is never used, and
# it vendors its own urllib3, msgpack and pkg_resources, which image scans
# report as the base image's vulnerable copies; remove it while still root.
RUN rm -rf /usr/local/lib/python3.14/site-packages/pip \
      /usr/local/lib/python3.14/site-packages/pip-*.dist-info \
      /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.14

# Fixed, non-root, non-allocatable UID/GID (distroless convention) -- never
# root, and never a UID that could collide with a container-host account.
USER 65532:65532

EXPOSE 8787

# Absolute /venv/bin/python is mandatory: a bare "python" on PATH would
# still resolve to the venv first here, but an absolute path removes any
# doubt and survives a PATH override from `docker run --env PATH=...`.
# No shell entrypoint (exec form only) -- PID 1 is uvicorn itself, so
# SIGTERM reaches it directly for --timeout-graceful-shutdown to matter.
ENTRYPOINT ["/venv/bin/python", "-m", "uvicorn", "elspeth_llm_gateway.core.app:build", "--host", "0.0.0.0", "--port", "8787", "--factory", "--timeout-graceful-shutdown", "30"]
