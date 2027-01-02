# Docker Deployment Guide

This guide covers running ELSPETH in Docker containers for development and production deployments.

## Table of Contents

- [Quick Start](#quick-start)
- [Standalone Web Server](#standalone-web-server)
- [Volume Mounts](#volume-mounts)
- [Environment Variables](#environment-variables)
- [Common Commands](#common-commands)
- [Using docker-compose](#using-docker-compose)
- [Health Checks](#health-checks)
- [Image Tags](#image-tags)
- [Container Registries](#container-registries)
- [Pipeline Configuration](#pipeline-configuration)
- [Building Locally](#building-locally)
- [Runtime Image Contract](#runtime-image-contract)
- [Troubleshooting](#troubleshooting)

---

## Quick Start

ELSPETH containers follow a **CLI-first design** - arguments are passed directly to the `elspeth` CLI:

```bash
: "${IMAGE_TAG:?export an exact published sha-* or v* image tag}"
# Confirm the tag exists before use
docker buildx imagetools inspect \
  "ghcr.io/dta-au/elspeth:${IMAGE_TAG}" >/dev/null

# Show help
docker run ghcr.io/dta-au/elspeth:${IMAGE_TAG} --help

# Check version
docker run ghcr.io/dta-au/elspeth:${IMAGE_TAG} --version

# List available plugins
docker run ghcr.io/dta-au/elspeth:${IMAGE_TAG} plugins list
```

Do not infer an image tag from the Python package version. A source release and
a registry publication are separate events.

---

## Standalone Web Server

The published image runs as UID/GID 1654. A bind mount hides the directories
created in the image, so prepare the web data roots on the host and make them
writable by that identity:

```bash
mkdir -p ./data/blobs ./data/outputs
sudo chown -R 1654:1654 ./data
sudo chmod 0700 ./data ./data/blobs ./data/outputs
```

For a new installation, generate both signing keys once in your secret store.
For example, have the store capture `openssl rand -hex 32` for `ELSPETH_WEB__SECRET_KEY`
and `openssl rand -base64 32` for `ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY`
without displaying either result. Export both variables and provide your [models, credentials and prompt
guards](../reference/environment-variables.md#web-llm-configuration) through an
owner-only Docker environment file named by `WEB_ENV_FILE`. The durable Composer job budget is five minutes, independent of the transport idle ceiling.
The declared ceiling is six minutes; any proxy in front must support that ceiling:

```bash
: "${ELSPETH_WEB__SECRET_KEY:?load the saved key}"
: "${ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY:?load the saved key}"
docker run --rm --name elspeth-web \
  -p 8451:8451 \
  --env-file "${WEB_ENV_FILE:?set the file path}" \
  -e ELSPETH_WEB__DATA_DIR=/app/data \
  -e ELSPETH_WEB__SECRET_KEY \
  -e ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY \
  -e ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS=15 \
  -e ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS=200000 \
  -e ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS=10 \
  -e ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS=300.0 \
  -e ELSPETH_WEB__COMPOSER_TRANSPORT_IDLE_CEILING_SECONDS=360.0 \
  -e ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE=60 \
  -v "$(pwd)/data:/app/data" \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  web --host 0.0.0.0 --port 8451
```

`ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` is required; `200000` is a
placeholder. Set it to your model gateway's prompt-token limit, reserving room for completion tokens and provider overhead. See [Web deployment variables](../reference/environment-variables.md#web-deployment-variables) for history and request limits.

The explicit `0.0.0.0` bind is required for Docker's published port to reach
the process; the native CLI keeps its safer `127.0.0.1` default. From another
terminal, check readiness with:

```bash
curl -fsS http://127.0.0.1:8451/api/ready
```

For a new installation with local sign-in, create the first administrator
in the running container. Choose a private password at the prompt.

```bash
docker exec -it elspeth-web elspeth composer users add admin1 \
  --display-name "Administrator" --email admin1@example.com --data-dir /app/data
docker exec elspeth-web elspeth composer users bootstrap-admin local admin1 \
  --note "First administrator" --data-dir /app/data
```

Sign in as `admin1`. In **People & access**, create a separate local account
and admit it with the `user` role to build and run pipelines.

Reuse both keys across restarts. Rotating `ELSPETH_WEB__SECRET_KEY` invalidates
sessions; rotating `ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY` invalidates
existing shareable links. Never bake either key into an image or commit it.

---

## Volume Mounts

Mount your configuration and data directories to standard container paths:

| Host Path | Container Path | Mode | Purpose |
|-----------|----------------|------|---------|
| `./config` | `/app/config` | `ro` | Pipeline YAML, settings |
| `./input` | `/app/input` | `ro` | Source data files (CSV, JSON, etc.) |
| `./output` | `/app/output` | `rw` | Sink output files |
| `./data` | `/app/data` | `rw` | SQLite audit DB, checkpoints, payloads |
| `./secrets` | `/app/secrets` | `ro` | Sensitive config files (optional) |

**Example:**

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  run --settings /app/config/pipeline.yaml --execute
```

---

## Environment Variables

Pass secrets and configuration via environment variables. See the [Environment Variables Reference](../reference/environment-variables.md) for the complete list.

The image contains PostgreSQL clients, not a PostgreSQL server or the `psql`
command. These clients are the psycopg v3 and psycopg2 Python drivers. The
image supports
`postgresql+psycopg://` with psycopg v3 and
`postgresql+psycopg2://` with psycopg2. Compose provisions a PostgreSQL
container. The tracked AWS ECS Terraform package provisions Aurora PostgreSQL
outside the application task. Azure production and BYO Kubernetes deployments
require operator-provided external PostgreSQL. Native Linux may use SQLite on
one persistent host. Azure production requires external Azure Database for
PostgreSQL. Azure VM SQLite is supported only for explicitly non-production use
on one persistent host.

Load both keys from the secret store. A live OpenRouter pipeline sends row
content to OpenRouter and the model provider at your account’s expense.

```bash
docker run --rm \
  -e DATABASE_URL="sqlite:////app/data/audit.db" \
  -e OPENROUTER_API_KEY \
  -e ELSPETH_FINGERPRINT_KEY \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  run --settings /app/config/pipeline.yaml --execute
```

**Key variables for Docker:**

| Variable | Purpose |
|----------|---------|
| `ELSPETH_FINGERPRINT_KEY` | Secret fingerprinting (required if config contains API keys) |
| `OPENROUTER_API_KEY` | LLM provider API key |
| `DATABASE_URL` | Database for `health` and for pipelines that reference `${DATABASE_URL}` in `landscape.url` |

For PostgreSQL, ELSPETH also accepts bare `postgresql://...`, which uses the
bundled psycopg2 driver. Images built with the `postgres` extra contain both
PostgreSQL clients. The official generic image is built
with `INSTALL_EXTRAS=all`; verify an artifact's selected profile before
promotion with:

```bash
IMAGE="ghcr.io/dta-au/elspeth:${IMAGE_TAG}"
docker image inspect --format '{{ index .Config.Labels "io.elspeth.install-extras" }}' "$IMAGE"
```

---

## Common Commands

For complete CLI reference including all options and flags, see [User Manual - CLI Commands](user-manual.md#cli-commands).

### Run a Pipeline

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  run --settings /app/config/pipeline.yaml --execute
```

### Validate Configuration

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  validate --settings /app/config/pipeline.yaml
```

### Explain a Row

Set `ROW_ID` to a Landscape row ID from the latest run, for example:

```bash
ROW_ID=$(docker run --rm --entrypoint python -v "$(pwd)/data:/app/data" \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} -c '
import sqlite3
db = sqlite3.connect("file:/app/data/audit.db?mode=ro", uri=True)
print(db.execute("SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) ORDER BY ingest_sequence LIMIT 1").fetchone()[0])')
```

For interactive exploration, mount the state and use the TUI (requires `-it`):

```bash
docker run -it --rm \
  -v $(pwd)/data:/app/data:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  explain --run latest --row "$ROW_ID" --database /app/data/audit.db
```

For non-interactive environments (CI/CD), use text or JSON explain output:

```bash
docker run --rm \
  -v $(pwd)/data:/app/data:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  explain --run latest --row "$ROW_ID" --no-tui --database /app/data/audit.db

docker run --rm \
  -v $(pwd)/data:/app/data:ro \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  explain --run latest --row "$ROW_ID" --json --database /app/data/audit.db
```

### Resume an Interrupted Run

```bash
docker run --rm \
  -v $(pwd)/config:/app/config:ro \
  -v $(pwd)/input:/app/input:ro \
  -v $(pwd)/output:/app/output \
  -v $(pwd)/data:/app/data \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  resume abc123 --execute --settings /app/config/pipeline.yaml
```

---

## Using docker-compose

For easier management, use docker-compose:

```yaml
# docker-compose.yaml
services:
  elspeth:
    image: ghcr.io/dta-au/elspeth:${IMAGE_TAG:?set IMAGE_TAG to sha-<commit> or v*}
    environment:
      - DATABASE_URL=${DATABASE_URL:-sqlite:////app/data/audit.db}
      - OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}
      - ELSPETH_FINGERPRINT_KEY=${ELSPETH_FINGERPRINT_KEY:-}
    volumes:
      - ./config:/app/config:ro
      - ./input:/app/input:ro
      - ./output:/app/output
      - ./data:/app/data
    command: ["--help"]
```

### docker-compose Commands

```bash
# Run a pipeline
docker compose run --rm elspeth run --settings /app/config/pipeline.yaml --execute

# Validate config
docker compose run --rm elspeth validate --settings /app/config/pipeline.yaml

# Check health
docker compose run --rm elspeth health --verbose

# Explain a decision (interactive TUI)
ROW_ID=$(docker compose run --rm -T --entrypoint python elspeth -c '
import sqlite3
db = sqlite3.connect("file:/app/data/audit.db?mode=ro", uri=True)
print(db.execute("SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) ORDER BY ingest_sequence LIMIT 1").fetchone()[0])')
docker compose run --rm elspeth explain --run latest --row "$ROW_ID" --database /app/data/audit.db
```

### Production Docker Compose

Run the shipped bundle from the repository root. It starts one web process,
PostgreSQL 16, distinct session and Landscape databases, schema initialization,
and separate PostgreSQL and ELSPETH state volumes.
The `web-init` service runs `doctor deployment --init-schema` before the web
service starts, using separate session and Landscape schema owners. The web
process receives only separate non-owner runtime credentials with table DML,
sequence usage, and application-function execution privileges. Neither runtime
can create databases, roles, schemas, or tables, disable audit triggers, or
connect to the other application database. The operator CLI service uses the
Landscape schema owner so the two-file CLI bundle can initialize its own store.
The cluster administrator credential stays in PostgreSQL and its bootstrap job.
This bundle requires a dedicated PostgreSQL cluster containing only its two
application databases and PostgreSQL's `postgres`, `template0`, and `template1`
databases. Bootstrap refuses unrelated databases without changing them. It
revokes PUBLIC access to the administrative/template databases, keeping access
with their bootstrap administrator owner; application credentials can connect
only to their respective application database.
Application objects live in `public`; unexpected extension schemas and
privilege expansions also stop bootstrap and require operator repair or
investigation while preserving the existing stores.
Bootstrap is a maintenance step: stop web and CLI processes before rerunning
it. It disables login for the four application roles, terminates their prior
connections, and reseals credentials and grants. Login is restored only after
both stores pass admission and grant sealing; a later failure leaves login
disabled until bootstrap succeeds. Start application services afterward; they
must establish fresh connections.

1. Create the repository-root `.env`:

   ```bash
   umask 077
   cp deploy/compose/.env.example .env
   chmod 600 .env
   ```

2. Have your secret store capture `openssl rand -hex 24` independently for
   each password without displaying the results.

   Store distinct results in `.env` as `POSTGRES_PASSWORD`,
   `POSTGRES_SESSION_SCHEMA_PASSWORD`, `POSTGRES_LANDSCAPE_SCHEMA_PASSWORD`,
   `POSTGRES_SESSION_RUNTIME_PASSWORD`, and `POSTGRES_LANDSCAPE_RUNTIME_PASSWORD`.
   Each must remain a 48-character lowercase hexadecimal value. Bootstrap
   rejects shared or malformed passwords before changing state. These
   URL-unreserved values enter the role passwords and connection URLs; do not
   paste an arbitrary unencoded password into a database URL. Complete the
   other required secrets and set `IMAGE_TAG` to an immutable `sha-*` or `v*`
   release tag.

3. Start the exact three-file bundle:

   ```bash
   docker compose --env-file .env \
     -f docker-compose.yaml \
     -f deploy/compose/postgres.yaml \
     -f deploy/compose/web-postgres.yaml up -d
   ```

4. Verify the one-shot schema gate and readiness:

   ```bash
   docker compose --env-file .env \
     -f docker-compose.yaml \
     -f deploy/compose/postgres.yaml \
     -f deploy/compose/web-postgres.yaml run --rm web-init \
     doctor deployment
   curl -fsS http://127.0.0.1:8451/api/ready
   ```

The `postgres_data` volume is database persistence. The `elspeth_state`
volume holds payload persistence and local data. Back up and restore them as
separate stores. Do not scale `web` beyond one replica or run more than one
web process.

Existing volumes from the former shared-superuser bundle fail closed with
`compose_database_legacy_owner`. Unexpected privileged role memberships or
object ownership also stop bootstrap. During the temporary pre-release
compatibility window, unsupported stores are refused rather than upgraded.
Keep existing persisted and user stores intact: do not delete, recreate,
restamp, or convert them to make this bundle start. Leave an incompatible
deployment on its compatible application version while its data is preserved.
For a fresh installation, provision a separate new PostgreSQL volume without
overwriting existing stores. Any later transition of existing data requires a
separate operator decision; this guide supplies no migration procedure.
Preserve `elspeth_state`, payloads, and unrelated volumes as well. Do not use
`down -v`: it deletes all project volumes. A compliant volume can be reused;
bootstrap reapplies scoped grants and initializes a missing application database.

### TLS proxy and WebSocket acceptance

The Compose backend publishes port 8451 on host loopback only. For host nginx, use the tracked
[`deploy/compose/nginx.conf`](../../deploy/compose/nginx.conf) as an include
inside nginx's `http` context, such as `/etc/nginx/conf.d/elspeth.conf`.
Provision a certificate valid for the public hostname and its private key at
`/etc/nginx/tls/elspeth/fullchain.pem` and `privkey.pem` first. Keep the Compose
port binding `127.0.0.1:8451:8451`; public access must go through nginx.
Set the public hostname in `server_name` and configure
the application's allowed origins for that HTTPS origin.

The overlay pins its private network to `172.30.85.0/24`, gateway
`172.30.85.1`, and sets `ELSPETH_WEB__TRUSTED_PROXY_HOSTS` to that gateway alone.
Host nginx reaches the app through this gateway, allowing the application to
use each real client address for authentication quotas and audit events.
nginx overwrites `X-Forwarded-For` with `$remote_addr`; it must not append a
client-supplied chain at this public ingress. Other containers are not trusted
forwarders. Local host processes share the host proxy's trust boundary, so host
access must remain restricted to trusted operators.

If this network overlaps an existing route, set `ELSPETH_COMPOSE_SUBNET` and
`ELSPETH_COMPOSE_GATEWAY` together in the repository-root `.env` before creating
the network. The trusted peer setting follows the selected gateway. An existing
Compose network must be recreated during an operator maintenance window to
change its IPAM configuration; preserve the named state volumes. For a different
ingress topology, configure its actual numeric proxy peers explicitly and block
direct public backend access. Forwarding is disabled by default outside this
overlay, and the ambient Uvicorn `FORWARDED_ALLOW_IPS` variable is ignored.

For an existing deployment, review the installed configuration against this
template and carry the changes into its owning Ansible or deployment source.
This repository does not ship an Ansible role. Validate with `nginx -t` after
provisioning certificates; service reload remains an operator deployment step.
Do not install another proxy or overwrite an existing TLS configuration blindly.

The HTTP-scope map and upstream `Upgrade`/`Connection` headers preserve
WebSocket negotiation through `/ws/runs/...`; ordinary authenticated requests
continue through the same proxy. A healthy `/api/ready` does not prove upgrade
works. Both nginx proxy timeouts are 360 seconds, matching the bundle's declared
transport ceiling. The durable composer job retains its 300-second budget,
independent of observer sockets. Any additional CDN or load balancer must be
reflected in the smallest declared transport ceiling, which must remain above
30 seconds for synchronous request headroom. The 15/10 turn settings are upper
bounds, not a promise that all 25 provider turns fit inside 300 seconds.

Composer shows safe live progress and then the completed durable answer, independent of the transport idle ceiling.

The nginx access log uses `$uri` without query strings and records status and
timings. Stock nginx error logs can include the full request with a one-use
WebSocket ticket; this template disables that server's error log because it
cannot redact those credentials. Diagnose failures using safe access status and
timing fields plus application telemetry. Do not enable raw request/error logging
on this endpoint to investigate a ticket failure.

After an operator deploys the configuration, use a small canary run owned by the
authenticated user. Store that user's existing session bearer token in a private
file (mode 0600); never put it in command-line arguments or a shared log. The
probe uses normal ticket authorization and does not create or cancel runs:

```bash
python -m scripts.probe_websocket_ingress \
  --origin https://elspeth.example.org \
  --run-id "$CANARY_RUN_ID" \
  --bearer-file "$PRIVATE_BEARER_FILE" \
  --timeout 240
```

It requires a first event through public WSS, rejection of ticket reuse, a fresh
ticket, replay from sequence zero through the terminal event, and clean closure.
Only status, event sequences and an exception class on failure are printed.
Keep the returned JSON and exit code as ingress acceptance evidence. Unit tests
of the backend alone do not establish that the deployed proxy passes this probe.

---

## Health Checks

The `health` command verifies system readiness:

```bash
# Basic health check
docker run --rm ghcr.io/dta-au/elspeth:${IMAGE_TAG} health

# Verbose output
docker run --rm ghcr.io/dta-au/elspeth:${IMAGE_TAG} health --verbose

# JSON output (for automation)
docker run --rm ghcr.io/dta-au/elspeth:${IMAGE_TAG} health --json
```

### Example JSON Output

Exact plugin counts and the Python patch version vary by release. A generic
image without `DATABASE_URL` reports the database check as skipped:

```json
{
  "status": "healthy",
  "version": "0.8.22",
  "commit": "unavailable",
  "checks": {
    "version": {"status": "ok", "value": "0.8.22"},
    "commit": {"status": "warn", "value": "unavailable"},
    "python": {"status": "ok", "value": "3.14.10"},
    "database": {"status": "skip", "value": "DATABASE_URL not set"},
    "config_dir": {"status": "ok", "value": "/app/config"},
    "output_dir": {"status": "ok", "value": "/app/output"},
    "plugins": {"status": "ok", "value": "10 sources, 41 transforms, 9 sinks"},
    "web": {"status": "skip", "value": "skipped via --skip-web"}
  }
}
```

### Kubernetes

This release does not ship Kubernetes manifests. BYO manifests must use one
web process in one replica, `strategy: Recreate`, external PostgreSQL, and
persistent payload storage. See the
[deployment platform contract](../reference/deployment-platforms.md#kubernetes).

---

## Image Tags

| Tag Pattern | Example | Use Case |
|-------------|---------|----------|
| `sha-<commit>` | `sha-<full-commit>` | CI/CD deployments (immutable, recommended) |
| `v<version>` | `v<released-version>` | Published release versions |

Use `sha-<commit>` tags for immutable deployments. The build workflow does not
publish `latest`. Always inspect the selected registry tag before using it.

---

## Container Registries

Images are published to:

- **GitHub Container Registry**: `ghcr.io/dta-au/elspeth`
- **Azure Container Registry**: `<your-acr>.azurecr.io/elspeth` (if configured)

### Pulling from Private Registry

```bash
# GitHub Container Registry
printf '%s' "$GITHUB_TOKEN" \
  | docker login ghcr.io -u "$GITHUB_USERNAME" --password-stdin
docker pull ghcr.io/dta-au/elspeth:${IMAGE_TAG}

# Azure Container Registry
az acr login --name your-acr
docker pull your-acr.azurecr.io/elspeth:${IMAGE_TAG}
```

---

## Pipeline Configuration

Pipeline configurations in containers should use **absolute container paths**:

```yaml
# config/pipeline.yaml
sources:
  primary:
    plugin: csv
    on_success: output            # Route rows directly to sink
    options:
      path: /app/input/data.csv   # Container path, not host path
      schema:
        mode: observed
      on_validation_failure: discard

sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: /app/output/results.csv  # Container path
      schema:
        mode: observed

landscape:
  url: ${DATABASE_URL:-sqlite:////app/data/audit.db}

payload_store:
  base_path: /app/data/payloads
```

**Common mistake:** Using a host path outside the mounts instead of the container path `/app/input/data.csv`.

---

## Building Locally

```bash
# Build the generic release profile
docker build \
  --build-arg INSTALL_EXTRAS=all \
  --label "org.opencontainers.image.revision=$(git rev-parse HEAD)" \
  -t elspeth:local .

# Run locally built image
docker run --rm elspeth:local --version

# Build the lean AWS/PostgreSQL profile
docker build \
  --build-arg INSTALL_EXTRAS="webui llm aws postgres" \
  --label "org.opencontainers.image.revision=$(git rev-parse HEAD)" \
  -t elspeth:aws-postgres .
```

The Dockerfile sets `PYTHON_VERSION` as a build argument and pins the Node
image directly. `.node-version` pins the local Node version. Update those reviewed version surfaces
and their contract tests together when intentionally changing a toolchain.

## Runtime Image Contract

The release Dockerfile uses three stages:

1. a pinned Node.js 24 builder runs `npm ci` and creates the React bundle;
2. a pinned Debian 13 builder installs CPython 3.14 through the pinned uv
   (a checksummed, self-contained build under `/opt/python`), installs the
   locked Python extras and ELSPETH non-editably into `/opt/venv`, normalizes
   generated frontend directories to `0755` and files to `0644`, and prepares
   the runtime filesystem; and
3. a pinned `gcr.io/distroless/cc-debian13:debug-nonroot` image receives only
   the prepared runtime, including Debian's `tini` with its licence and package
   metadata. The interpreter and venv keep their builder paths, `/opt/python`
   and `/opt/venv`, so the CLI uses the same Python 3.14 installation.

The default entrypoint starts `tini -s` as the container's init. It passes the
arguments to ELSPETH, forwards signals, reaps children and returns ELSPETH's
exit status. A Web server stopped with `docker stop` ends with 143. With
`docker run --init`, Tini runs under Docker's init. A platform that sets its own
entrypoint needs its own init. On ECS, set `linuxParameters.initProcessEnabled`
to `true` for the web container.

The final image runs as UID/GID 1654, contains no package manager or OS build
toolchain, and does not contain `psql`. The debug-nonroot variant deliberately
retains BusyBox `/bin/sh` compatibility for the shipped Compose initialization
step and the existing ECS entrypoint wrapper. Treat that shell as a narrow
launch/diagnostic dependency, not as an invitation to mutate a running
container.

Verify the built artifact rather than inferring its contents from the
Dockerfile:

```bash
IMAGE=elspeth:local

test "$(docker image inspect "$IMAGE" --format '{{.Config.User}}')" = "elspeth"
test "$(docker run --rm --entrypoint id "$IMAGE" -u)" = "1654"
test "$(docker run --rm --entrypoint id "$IMAGE" -g)" = "1654"
docker run --rm --entrypoint /bin/sh "$IMAGE" -c \
  'test -x /usr/bin/tini &&
   test -s /usr/share/doc/tini/copyright &&
   test -s /var/lib/dpkg/status.d/tini &&
   test -d /app/data/blobs &&
   test -d /app/data/outputs &&
   test -r /opt/venv/lib/python3.14/site-packages/elspeth/web/frontend/dist/index.html &&
   test ! -e /usr/bin/apt-get &&
   test ! -e /usr/bin/psql &&
   test ! -e /usr/bin/python3'
```

---

## Troubleshooting

For general ELSPETH troubleshooting (API errors, configuration issues, etc.), see the [Troubleshooting Guide](troubleshooting.md). Below are Docker-specific issues.

### Common Docker Errors

- **"File not found"** - See [File Not Found Errors](troubleshooting.md#file-not-found-errors) (verify volume mounts and container paths)
- **"Permission denied"** - The published image runs as UID/GID 1654. Create
  the bind-mounted directory and assign it to that identity, for example
  `mkdir -p ./output && sudo chown 1654:1654 ./output && sudo chmod 0700 ./output`.
  Do not make deployment data world-writable.

### Database connection refused

**Symptom:** `OperationalError: could not connect to server`

**Cause:** PostgreSQL not accessible from container.

**Fix:**
- In the shipped three-file Compose bundle, use the service name `postgres`,
  not `localhost`
- Standalone: Use `--network host` or ensure container can reach database

### Secrets not fingerprinted

**Symptom:** `ELSPETH_FINGERPRINT_KEY is not set`

**Cause:** Missing required environment variable.

**Fix:** Load the original `ELSPETH_FINGERPRINT_KEY` from your secret store.
For a new installation, generate it once with `openssl rand -hex 32` and
save it for every run and resume. Export it before starting the container.

```bash
: "${ELSPETH_FINGERPRINT_KEY:?load the saved key}"
: "${IMAGE_TAG:?set the confirmed published image tag}"
docker run --rm \
  -e ELSPETH_FINGERPRINT_KEY \
  -v "$(pwd)/config:/app/config:ro" \
  -v "$(pwd)/input:/app/input:ro" \
  -v "$(pwd)/output:/app/output" \
  -v "$(pwd)/data:/app/data" \
  ghcr.io/dta-au/elspeth:${IMAGE_TAG} \
  run --settings /app/config/pipeline.yaml --execute
```

## See Also

- [Deployment Platforms](../reference/deployment-platforms.md) - Maintained and BYO support boundaries
- [AWS ECS Cold Install](../runbooks/aws-ecs-cold-install.md) - Complete disposable stack with Aurora, monitoring, and Bedrock
- [AWS ECS Existing-Service Redeploy](../runbooks/aws-ecs-existing-service-redeploy.md) - Everyday immutable image redeploy
- [AWS ECS Full Acceptance Runbook](../runbooks/aws-ecs-deployment.md) - On hold in 0.8.22. Read the stop notice first
- [Azure Container Apps Cold Install](../runbooks/azure-container-apps-cold-install.md) - Bicep environment with external PostgreSQL and NFS Azure Files
- [Azure Container Apps Existing-Service Redeploy](../runbooks/azure-container-apps-existing-service-redeploy.md) - On hold in 0.8.22. Read the notice first
- [Azure Container Apps Full Acceptance Runbook](../runbooks/azure-container-apps-deployment.md) - Live acceptance is on hold in 0.8.22
- [Your First Pipeline](your-first-pipeline.md) - Getting started guide
- [Configuration Reference](../reference/configuration.md) - Complete config options
- [Runbooks](../runbooks/) - Operational procedures
