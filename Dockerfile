# Dockerfile for ELSPETH - Auditable Sense/Decide/Act Pipelines
#
# Multi-stage build for minimal runtime image.
# Default builds bundle all plugins; INSTALL_EXTRAS selects a lean plugin set.
#
# The default command shows help. Specify an operation (web, run, etc.).
# Container orchestrators should configure appropriate health checks per deployment.
#
# Usage:
#   docker build -t elspeth .
#   docker run elspeth --help                                                # Show available commands
#   docker run elspeth --version                                             # Show version
#   docker run -v "$PWD/config:/app/config:ro" elspeth run --settings /app/config/pipeline.yaml --execute
#   docker run -p 8451:8451 <required-web-env> elspeth web --host 0.0.0.0   # Start web server

# One canonical build selection is threaded through every stage. The runtime
# label makes the selected extras inspectable on the final artifact; official
# generic GHCR/ACR builds set this explicitly to "all".
ARG INSTALL_EXTRAS="all"

# SHA-256 of the reviewed AWS RDS global trust bundle baked into the image.
# Must match deploy/aws-ecs/trust/global-bundle.pem.sha256; the builder-stage
# COPY below fails the build if the checked-in file drifts from this pin.
ARG RDS_CA_BUNDLE_SHA256="e5bb2084ccf45087bda1c9bffdea0eb15ee67f0b91646106e466714f9de3c7e3"

# =============================================================================
# Stage 1: Frontend Builder
# =============================================================================
FROM node:24.18.0-bookworm-slim@sha256:6f7b03f7c2c8e2e784dcf9295400527b9b1270fd37b7e9a7285cf83b6951452d AS frontend-builder

WORKDIR /frontend

# Keep the package manager as reproducible as the Node base on every target
# architecture, and fail the build immediately if either runtime drifts.
RUN npm install --global npm@11.6.2 && \
    test "$(node --version)" = "v24.18.0" && \
    test "$(npm --version)" = "11.6.2"

# Install frontend dependencies from the lockfile first (layer caching)
COPY src/elspeth/web/frontend/package.json src/elspeth/web/frontend/package-lock.json ./
RUN npm ci

# Build the React SPA. The resulting dist/ is ignored by git and .dockerignore,
# so the release image must build it inside Docker.
COPY src/elspeth/web/frontend/ ./
RUN npm run build

# =============================================================================
# Stage 2: Python Builder
# =============================================================================
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS builder

# psqlparse2 builds its bundled libpg_query and Python extension from source.
# Both uv syncs compile lxml against Debian's XML stack. Keep the compiler
# and development headers in this builder stage only.
RUN apt-get update && \
    apt-get install -y --no-install-recommends make gcc libc6-dev libxml2-dev libxslt1-dev zlib1g-dev tini && \
    rm -rf /var/lib/apt/lists/*

# The pinned cc runtime already provides libc, zlib and Debian common licences.
# Preserve the target architecture's shared objects and SONAME symlinks,
# including libexslt's dependencies, package notices and scanner metadata.
RUN set -e; \
    mkdir -p /runtime-root/var/lib/dpkg/status.d; \
    cp --parents /usr/bin/tini /usr/share/doc/tini/copyright /runtime-root; \
    dpkg-query -s tini > /runtime-root/var/lib/dpkg/status.d/tini; \
    for pkg in libxml2 libxslt1.1 liblzma5 libgcrypt20 libgpg-error0; do \
        dpkg-query -L "$pkg" | grep -E '^/usr/lib/[^/]+/lib[^/]+\.so\.' | xargs cp -a --parents -t /runtime-root; \
        cp --parents "/usr/share/doc/$pkg/copyright" /runtime-root; \
        dpkg-query -s "$pkg" > "/runtime-root/var/lib/dpkg/status.d/$pkg"; \
    done

# Install uv for fast, deterministic dependency resolution
# Copy the executable from the pinned uv image.
COPY --from=ghcr.io/astral-sh/uv@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

# The interpreter ships with the image. Distroless publishes no Python 3.14
# image, so the pinned uv installs its checksummed, self-contained CPython
# build under /opt/python and the runtime stage copies that tree to the same
# path. The venv's recorded interpreter therefore resolves identically in both
# stages and nothing is rewritten when the venv moves into the runtime image.
# The web server's process watchdog needs os.pidfd_open and
# signal.pidfd_send_signal. Both are optional CPython entry points: the
# 3.14.5 build offered by uv 0.11.15 lacks them and could not start the web
# server. The venv step below refuses an interpreter without either.
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_PYTHON_DOWNLOADS=manual
ARG PYTHON_VERSION="3.14.10"
# The interpreter's own pip is never used: uv builds and fills the venv, and
# the runtime installs nothing. It vendors an old setuptools that image scans
# report, so it is removed before /opt/python is copied into the runtime.
RUN uv python install "$PYTHON_VERSION" && \
    for d in /opt/python/cpython-"$PYTHON_VERSION"-*; do \
        rm -rf "$d"/lib/python3.*/site-packages/pip "$d"/lib/python3.*/site-packages/pip-*.dist-info "$d"/bin/pip "$d"/bin/pip3 "$d"/bin/pip3.*; \
    done && \
    ! ls -d /opt/python/cpython-*/lib/python3.*/site-packages/pip 2>/dev/null

# Set up working directory
WORKDIR /build

# Copy only dependency specification first (layer caching)
COPY pyproject.toml uv.lock ./
COPY elspeth-lints/ ./elspeth-lints/

# Create virtual environment and sync the selected locked dependencies.
# The default "all" preserves the shared GHCR/ACR image behavior.
ARG INSTALL_EXTRAS
RUN uv venv --python "$PYTHON_VERSION" /opt/venv && \
    grep -q '^home = /opt/python/' /opt/venv/pyvenv.cfg && \
    test "$(/opt/venv/bin/python -c 'import platform; print(platform.python_version())')" = "$PYTHON_VERSION" && \
    /opt/venv/bin/python -c 'import os, signal, sys; missing = [name for module, name in ((os, "pidfd_open"), (signal, "pidfd_send_signal")) if not hasattr(module, name)]; sys.exit(f"interpreter lacks {missing}; the web process watchdog needs both" if missing else 0)' && \
    . /opt/venv/bin/activate && \
    test -n "$INSTALL_EXTRAS" && \
    set -f && \
    set -- && \
    for e in $INSTALL_EXTRAS; do \
        case "$e" in [a-z0-9]*) ;; *) exit 2 ;; esac; \
        case "$e" in *[!a-z0-9-]*) exit 2 ;; esac; \
        set -- "$@" --extra "$e"; \
    done && \
    test "$#" -gt 0 && \
    uv sync --frozen "$@" --no-install-project --active --no-binary-package lxml

# Copy source code
COPY src/ ./src/

# Hatch requires the project readme while building metadata. Use fixed content
# and an epoch timestamp so public README edits cannot alter release images.
RUN printf '%s\n' '# ELSPETH package metadata' > README.md && \
    touch --date=@0 README.md

# Install the project from the lockfile (non-editable) with the same selected extras.
RUN . /opt/venv/bin/activate && \
    test -n "$INSTALL_EXTRAS" && \
    set -f && \
    set -- && \
    for e in $INSTALL_EXTRAS; do \
        case "$e" in [a-z0-9]*) ;; *) exit 2 ;; esac; \
        case "$e" in *[!a-z0-9-]*) exit 2 ;; esac; \
        set -- "$@" --extra "$e"; \
    done && \
    test "$#" -gt 0 && \
    uv sync --frozen "$@" --no-editable --active --no-binary-package lxml

# Copy built SPA assets into the installed package, where app.py looks for
# elspeth/web/frontend/dist at runtime.
COPY --from=frontend-builder /frontend/dist /tmp/frontend-dist/
RUN find /tmp/frontend-dist -type d -exec chmod 0755 {} + && \
    find /tmp/frontend-dist -type f -exec chmod 0644 {} + && \
    . /opt/venv/bin/activate && \
    python -c 'from pathlib import Path; import shutil; import elspeth.web; target = Path(elspeth.web.__file__).parent / "frontend" / "dist"; shutil.rmtree(target, ignore_errors=True); target.parent.mkdir(parents=True, exist_ok=True); shutil.copytree("/tmp/frontend-dist", target)' && \
    rm -rf /tmp/frontend-dist

# Bake the reviewed AWS RDS global trust bundle into the runtime root,
# root-owned and read-only, with a build-time digest check so a tampered or
# stale checked-in bundle fails the build instead of shipping silently.
ARG RDS_CA_BUNDLE_SHA256
COPY deploy/aws-ecs/trust/global-bundle.pem /runtime-root/etc/elspeth/rds/global-bundle.pem
COPY deploy/aws-ecs/trust/global-bundle.pem.sha256 /runtime-root/etc/elspeth/rds/global-bundle.pem.sha256
RUN test "$(sha256sum /runtime-root/etc/elspeth/rds/global-bundle.pem | cut -d' ' -f1)" = "$RDS_CA_BUNDLE_SHA256" && \
    chown -R 0:0 /runtime-root/etc/elspeth && \
    find /runtime-root/etc/elspeth -type d -exec chmod 0755 {} + && \
    find /runtime-root/etc/elspeth -type f -exec chmod 0444 {} +

# Ship the licence texts of bundled dependencies whose installed files carry
# none. tests/unit/cicd/test_third_party_licence_notices.py checks each
# upstream file against the version and digest in the licence policy.
COPY deploy/third-party-licences/ /runtime-root/usr/share/doc/elspeth/third-party/
# Measure the installed native artifacts after the final sync. Only the
# selected notices leave this stage. Keep generation offline.
COPY gateway/compiled_notices/*.py ./compiled_notices/
COPY deploy/compiled-licences/ ./notice-data/
RUN --network=none /opt/venv/bin/python -B -m compiled_notices.generate \
    notice-data /runtime-root/usr/share/doc/elspeth/compiled --extras "$INSTALL_EXTRAS"
RUN chown -R 0:0 /runtime-root/usr/share/doc/elspeth && \
    find /runtime-root/usr/share/doc/elspeth -type d -exec chmod 0755 {} + && \
    find /runtime-root/usr/share/doc/elspeth -type f -exec chmod 0444 {} +

# Prepare everything the final stage would otherwise need to manufacture.
# The debug distroless variant retains BusyBox utilities for the documented
# Docker smoke and the AWS ECS launch wrapper, while the application identity
# and writable roots stay unchanged.
RUN groupadd --gid 1654 elspeth && \
    useradd --uid 1654 --gid elspeth --shell /bin/sh --home-dir /home/elspeth elspeth && \
    mkdir -p \
        /runtime-root/app/config \
        /runtime-root/app/data/blobs \
        /runtime-root/app/data/outputs \
        /runtime-root/app/input \
        /runtime-root/app/ops \
        /runtime-root/app/output \
        /runtime-root/app/secrets \
        /runtime-root/app/state \
        /runtime-root/etc \
        /runtime-root/home/elspeth \
        /runtime-root/usr/bin && \
    ln -s /busybox/sh /runtime-root/usr/bin/sh && \
    cp /etc/passwd /runtime-root/etc/passwd && \
    cp /etc/group /runtime-root/etc/group && \
    chown -R 1654:1654 /runtime-root/app /runtime-root/home/elspeth

# =============================================================================
# Stage 3: Runtime
# =============================================================================
FROM gcr.io/distroless/cc-debian13:debug-nonroot@sha256:c366020d90478ea2a9deee4bc99aac7517a43728d717cf3b5e1c9b61a996b68f AS runtime

ARG INSTALL_EXTRAS
ARG RDS_CA_BUNDLE_SHA256

# Labels for container registry
LABEL org.opencontainers.image.title="ELSPETH"
LABEL org.opencontainers.image.description="Auditable Sense/Decide/Act Pipelines"
LABEL org.opencontainers.image.source="https://github.com/dta-au/elspeth"
LABEL org.opencontainers.image.licenses="MIT"
LABEL io.elspeth.aws-ecs-config-contract="elspeth.aws-ecs.runtime.v1"
LABEL io.elspeth.install-extras="$INSTALL_EXTRAS"
LABEL io.elspeth.runtime-uid="1654"
LABEL io.elspeth.runtime-gid="1654"
LABEL io.elspeth.rds-ca-bundle-sha256="$RDS_CA_BUNDLE_SHA256"
LABEL io.elspeth.rds-ca-certificate-identifier="rds-ca-rsa2048-g1"

# Copy the prepared identity, home, application roots, and virtual environment.
COPY --from=builder /runtime-root/ /
COPY --from=builder /opt/python /opt/python
COPY --from=builder /opt/venv /opt/venv

# Set up PATH to use venv
ENV PATH="/opt/venv/bin:$PATH"
ENV HOME="/home/elspeth"
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /app

# Switch to non-root user
USER elspeth

# Expose web interface port (used when running `elspeth web`)
EXPOSE 8451

# No image-level HEALTHCHECK - container orchestrators should configure
# appropriate health checks per deployment type:
#
#   Web task definitions: loopback GET /api/health
#   ALB target groups:     GET /api/ready
#   Batch tasks:           process exit code (no persistent health endpoint)
#
# An image-level probe would mark batch containers unhealthy even when their
# process-exit contract is working correctly.

# Tini forwards signals to the CLI and reaps children, including under a platform init.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/opt/venv/bin/elspeth"]

# Default command shows help - explicit command required for all operations.
# The web server requires ELSPETH_WEB__SECRET_KEY for non-loopback hosts,
# so we don't default to `web` which would fail without configuration.
CMD ["--help"]
