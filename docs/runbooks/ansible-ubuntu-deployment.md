# Runbook: Native Linux and Azure Ubuntu VM deployment

Deploy one ELSPETH web process to Ubuntu 24.04 or 22.04 with the portable
systemd bundle. Use the same procedure for exactly one Azure Ubuntu VM,
optionally behind Azure Front Door. The commands are suitable for translation
into idempotent Ansible tasks, but this repository does not ship an Ansible
role.

This path deliberately performs a stop-before-start replacement. It trades a
short availability interruption for the guarantee that two ELSPETH web
processes never run concurrently.

## Supported shape

- one persistent Ubuntu host;
- `deploy/linux-systemd/elspeth-web.service`;
- `ELSPETH_WEB__DEPLOYMENT_TARGET=linux-systemd`;
- `WEB_CONCURRENCY=1` and one web process;
- `/var/lib/elspeth` on persistent host storage; and
- either SQLite on that single host or distinct external PostgreSQL databases.

Azure production requires external Azure Database for PostgreSQL. Azure VM
SQLite is supported only for explicitly non-production use on one persistent
host, and operators must back up its local databases with the payload store.
For Azure Container Apps, use the separate
[Container Apps deployment procedure](azure-container-apps-cold-install.md).

The ELSPETH release image contains PostgreSQL clients, not a PostgreSQL server.
Native installs include the same two drivers: `postgresql+psycopg://` selects
psycopg v3 and `postgresql+psycopg2://` selects psycopg2. PostgreSQL itself is
an operator-owned external service on this path.

Payload persistence under `/var/lib/elspeth/payloads` is separate from database
persistence. Preserve both across upgrades and restore them as one consistent
recovery point.

## Prerequisites

- Root or sudo access to the VM. The shell running `cd /opt/elspeth` needs
  access to the checkout, which is mode 0750 and owned by `elspeth:elspeth`.
- A dedicated `elspeth` system user and group.
- `git`, `curl`, and `uv` installed from reviewed sources.
- Node.js 24 with npm 11 installed from a reviewed source. If your organization
  approves NodeSource, use the NodeSource Node 24.x apt repository
  (`https://deb.nodesource.com/node_24.x`) and pin its signing key.
- An immutable, release-specific Git tag or commit. If you build an image for
  another environment, use an immutable, release-specific image tag or digest.
- TLS termination at Caddy, another reverse proxy, or Azure Front Door.
- For external state, two existing PostgreSQL databases and an approved
  schema-owner credential for first initialization. Use a separate runtime
  principal after initialization.
- Backups for the database and payload store.

For Azure Front Door, configure the VM as one origin and choose an origin host
name whose certificate the VM presents. Restrict direct origin access with
network controls and validate the expected Front Door identifier at the
origin. Do not add a second VM for availability; ELSPETH does not yet support
that topology.

## Release compatibility

ELSPETH does not migrate stores before 1.0. A release refuses a store whose
schema it does not support and leaves it unchanged. Keep that store, its
sidecar files and its payload folder for the release that wrote them, and give
the new release new, empty targets, as the
[store compatibility runbook](staging-session-db-recreation.md#current-procedure)
describes. For SQLite, follow
[Upgrade validation: SQLite](#upgrade-validation-sqlite). For external
PostgreSQL, the database owner provides two new databases; then use
[Initialize external schemas once](#initialize-external-schemas-once) with
schema-owner URLs and return to runtime URLs before traffic.

If the old Sessions store has identity administration, export its identity,
grant and approver-edge cohort from the stopped store, re-admit the eligible
people in the new store, and send the notice after verifying admission. The
[identity workflow cutover handoff](identity-workflow-cutover.md) has these
steps. There is no in-place VM rebuild. Do not start the previous release
against the new stores.

## Install the immutable release

The examples use `/opt/elspeth` for the checked-out release:

```bash
: "${ELSPETH_RELEASE_REF:?set the approved full 40-character Git commit SHA}"
[[ "$ELSPETH_RELEASE_REF" =~ ^[0-9a-f]{40}$ ]]
sudo install -d -o elspeth -g elspeth -m 0750 /opt/elspeth
if [ ! -d /opt/elspeth/.git ]; then
  sudo -u elspeth git clone --filter=blob:none \
    https://github.com/dta-au/elspeth.git /opt/elspeth
fi
sudo -u elspeth git -C /opt/elspeth fetch --tags --force
sudo -u elspeth git -C /opt/elspeth checkout --detach "$ELSPETH_RELEASE_REF"
test "$(sudo -u elspeth git -C /opt/elspeth rev-parse HEAD)" = "$ELSPETH_RELEASE_REF"
cd /opt/elspeth
sudo --preserve-env=ELSPETH_JUDGE_METADATA_HMAC_KEY -u elspeth \
  uv run --frozen --extra dev elspeth-lints check --rules trust_tier.tier_model \
  --root src/elspeth --allowlist-dir config/cicd/enforce_tier_model
sudo -u elspeth uv sync --frozen --extra webui --extra azure --extra llm --extra aws --extra postgres
node --version  # must report v24.x
npm --version   # must report 11.x
sudo -u elspeth npm --prefix src/elspeth/web/frontend ci
sudo -u elspeth npm --prefix src/elspeth/web/frontend run build
```

The supported gate payload is
`elspeth-lints check --rules trust_tier.tier_model --root src/elspeth --allowlist-dir config/cicd/enforce_tier_model`;
invoke it through the `uv run --frozen --extra dev` command above so its
declared dependency is present.

Record `sudo -u elspeth git -C /opt/elspeth rev-parse HEAD` in the deployment log. Do not
deploy a moving branch. Supply `ELSPETH_JUDGE_METADATA_HMAC_KEY` from the
operator's protected secret store before the gate; never print or retain it in
the deployment log. The final exact `uv sync` removes the development-only
gate dependencies and leaves the production environment with only the five
listed runtime extras. Stop if the gate or sync fails.

Install the portable service and its environment file:

```bash
sudo install -D -o root -g root -m 0644 \
  deploy/linux-systemd/elspeth-web.service \
  /etc/systemd/system/elspeth-web.service
sudo install -d -o root -g elspeth -m 0750 /etc/elspeth
sudo install -o root -g elspeth -m 0640 \
  deploy/linux-systemd/elspeth-web.env.example \
  /etc/elspeth/elspeth-web.env
sudo systemctl daemon-reload
```

Edit `/etc/elspeth/elspeth-web.env` locally. Generate real application secrets;
never copy a credential into a tracked file.

### SQLite single-host configuration

Keep these values from the example:

```dotenv
ELSPETH_WEB__DEPLOYMENT_TARGET=linux-systemd
ELSPETH_WEB__DEPLOYMENT_STATE_MODE=sqlite-single
ELSPETH_WEB__DATA_DIR=/var/lib/elspeth/data
ELSPETH_WEB__PAYLOAD_STORE_PATH=/var/lib/elspeth/payloads
```

Do not place the SQLite files on ephemeral OS storage. Snapshot them only while
the service is stopped, and coordinate that snapshot with the payload backup.

### External PostgreSQL configuration

Use distinct session and Landscape databases:

```dotenv
ELSPETH_WEB__DEPLOYMENT_TARGET=linux-systemd
ELSPETH_WEB__DEPLOYMENT_STATE_MODE=external-postgresql
ELSPETH_WEB__SESSION_DB_URL=postgresql+psycopg://elspeth@postgresql.example.invalid:5432/elspeth_sessions
ELSPETH_WEB__LANDSCAPE_URL=postgresql+psycopg://elspeth@postgresql.example.invalid:5432/elspeth_landscape
ELSPETH_WEB__DATA_DIR=/var/lib/elspeth/data
ELSPETH_WEB__PAYLOAD_STORE_PATH=/var/lib/elspeth/payloads
```

The psycopg2 spelling is also supported:
`postgresql+psycopg2://elspeth@postgresql.example.invalid:5432/elspeth_sessions`.
Store credentials in an operator secret system and render them only on the VM.
For Azure production, make these URLs point to Azure Database for PostgreSQL.

### Web LLM configuration

The example file ships the web LLM configuration commented out. Uncomment and
set `ELSPETH_WEB__COMPOSER_MODEL`, `ELSPETH_WEB__COMPOSER_ADVISOR_MODEL`,
`ELSPETH_WEB__LLM_PROFILES`, and `ELSPETH_WEB__DEFAULT_LLM_PROFILE`, and
supply the provider API key each choice requires, plus
`ELSPETH_FINGERPRINT_KEY`, which server-scoped profile credentials need to
resolve. Configure both [Composer prompt guards](../reference/composer-prompt-guard.md)
for authoring. With the example unchanged, the service
boots with development-default Composer models whose OpenAI and Anthropic
keys this file does not provide — the Composer stays unavailable — and with
zero LLM profiles, so the web surface offers no `llm` nodes and no user gets
the first-run tutorial. See
[Web LLM Configuration](../reference/environment-variables.md#web-llm-configuration)
for the full contract.

## Initialize external schemas once

Web startup never creates external schemas. Before the first start, temporarily
supply the database-operator-approved schema-owner URLs. Create the configured
directories before running doctor. For a fresh install with the default paths:

```bash
sudo install -d -o elspeth -g elspeth -m 0700 \
  /var/lib/elspeth /var/lib/elspeth/data \
  /var/lib/elspeth/data/blobs /var/lib/elspeth/payloads
sudo -u elspeth env -i PATH=/opt/elspeth/.venv/bin:/usr/bin:/bin \
  /bin/bash -c 'set -a; . /etc/elspeth/elspeth-web.env; exec elspeth doctor deployment --init-schema'
```

Replace the schema-owner URLs with the least-privileged runtime URLs
immediately after success. Then run the read-only form:

```bash
sudo -u elspeth env -i PATH=/opt/elspeth/.venv/bin:/usr/bin:/bin \
  /bin/bash -c 'set -a; . /etc/elspeth/elspeth-web.env; exec elspeth doctor deployment'
```

Stop if either command fails. Doctor validates both databases and the
persistent directories without starting the web listener.

## First start

```bash
sudo systemctl enable --now elspeth-web.service
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

Success requires an active unit and HTTP 200 from both endpoints. Check logs
without printing the environment file:

```bash
sudo journalctl -u elspeth-web.service --since=-10m --no-pager
```

Fatal membership heartbeat or orphan-sweeper failure marks the instance as
draining and sends SIGTERM to Uvicorn. The host stops accepting requests,
drains execution, records membership stopped, flushes telemetry and closes
workers and database resources before exiting. The portable unit includes
`RestartForceExitStatus=SIGTERM` so this exit triggers replacement even though
`Restart=on-failure` normally treats SIGTERM as clean. Use
`sudo systemctl stop elspeth-web.service` for an intentional stop: an explicit
systemd stop suppresses automatic restart. These restart semantics are
defined by [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html#RestartForceExitStatus=).

## Stop-before-start upgrade

Every upgrade has a deliberate availability interruption. Do not start the
replacement until the old process is gone.

1. [Finish work and export pipelines](../../CHANGELOG.md#before-stopping-0820).
   **Drain the public origin.** If Azure Front Door is present, remove or
   disable the VM origin in its route, wait for existing requests to drain,
   and confirm the public endpoint no longer reaches this VM. For a direct VM,
   enable the reverse proxy's maintenance response and drain connections.
2. **Stop and prove zero processes.**

   ```bash
   sudo systemctl stop elspeth-web.service
   ! sudo systemctl is-active --quiet elspeth-web.service
   ! pgrep -u elspeth -f '/opt/elspeth/.venv/bin/elspeth web'
   ```

3. **Back up state.** Stop all other clients. Back up both databases, change
   journals and the configured data and payload directories together. Record
   one recovery-point identifier. For local sign-in, take a self-contained
   `auth.db` [backup](backup-and-recovery.md#sqlite-backup). If Sessions holds
   admissions, [export them now](identity-workflow-cutover.md#export-the-people-from-the-stopped-old-store).
   For managed SQLite continue with the [managed installation](../../deploy/linux-systemd/README.md)
   on a fresh host instead of step 4.
4. **Install the reviewed release.** Record the current commit for rollback
   and set the approved immutable ref. Move the old environment aside so
   `uv sync` creates a fresh Python 3.14 environment for 0.8.21.
   Stop if `/opt/elspeth/.venv.previous` already exists.

   ```bash
   : "${ELSPETH_RELEASE_REF:?set the approved full 40-character Git commit SHA}"
   [[ "$ELSPETH_RELEASE_REF" =~ ^[0-9a-f]{40}$ ]]
   sudo -u elspeth git -C /opt/elspeth rev-parse HEAD
   sudo -u elspeth git -C /opt/elspeth fetch --tags --force
   sudo -u elspeth mv -T /opt/elspeth/.venv /opt/elspeth/.venv.previous
   sudo -u elspeth git -C /opt/elspeth checkout --detach "$ELSPETH_RELEASE_REF"
   test "$(sudo -u elspeth git -C /opt/elspeth rev-parse HEAD)" = "$ELSPETH_RELEASE_REF"
   cd /opt/elspeth
   sudo -u elspeth uv sync --frozen --extra webui --extra azure --extra llm --extra aws --extra postgres
   sudo -u elspeth node --version  # must report v24.x
   sudo -u elspeth npm --version   # must report 11.x
   sudo -u elspeth npm --prefix src/elspeth/web/frontend ci
   sudo -u elspeth npm --prefix src/elspeth/web/frontend run build
   sudo install -D -o root -g root -m 0644 \
     deploy/linux-systemd/elspeth-web.service \
     /etc/systemd/system/elspeth-web.service
   sudo systemctl daemon-reload
   ```

   Stop if any command fails. Git does not replace the ignored
   `src/elspeth/web/frontend/dist` tree, so every release checkout must rebuild
   it before the service starts.

Choose exactly one validation branch from the configured state mode.

### Upgrade validation: external PostgreSQL

From 0.8.20, follow steps 1–4 of [SQLite validation](#upgrade-validation-sqlite)
for the new directories and point both database URLs at distinct, empty
PostgreSQL databases. Follow [Initialize external schemas once](#initialize-external-schemas-once)
through the switch back to runtime URLs. Run the read-only doctor below and
require exit 0 and `OK landscape_commit_route` before starting Web.

```bash
sudo -u elspeth env -i PATH=/opt/elspeth/.venv/bin:/usr/bin:/bin \
  /bin/bash -c 'set -a; . /etc/elspeth/elspeth-web.env; exec elspeth doctor deployment'
sudo systemctl start elspeth-web.service
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

### Upgrade validation: SQLite

First compare the store versions named in the upgrade notes with your
databases. This needs the `sqlite3` command:

```bash
sudo -u elspeth sqlite3 -readonly /var/lib/elspeth/data/sessions.db 'PRAGMA user_version;'
sudo -u elspeth sqlite3 -readonly /var/lib/elspeth/data/runs/audit.db 'PRAGMA user_version;'
```

If both match, continue with the checks below. If one differs, the new release
refuses that store. Leave both databases and the payload folder in place and
give the new release new folders:

1. Keep a copy of `/etc/elspeth/elspeth-web.env` for a rollback.
2. Create new data and payload folders below `/var/lib/elspeth`, where the
   service may write. The service unit creates only the default folders. Choose
   your own suffix; the payload folder must be empty:

   ```bash
   sudo install -d -o elspeth -g elspeth -m 0700 \
     /var/lib/elspeth/data-new \
     /var/lib/elspeth/data-new/blobs \
     /var/lib/elspeth/payloads-new
   ```

3. Set `ELSPETH_WEB__DATA_DIR` and `ELSPETH_WEB__PAYLOAD_STORE_PATH` to the new
   folders. If the file also sets `ELSPETH_WEB__SESSION_DB_URL` or
   `ELSPETH_WEB__LANDSCAPE_URL`, point each at a new database.
4. For local sign-in, set `BACKUP_DIR` to the directory containing the
   `auth.db` backup. The release refuses an unsupported credential schema.

   ```bash
   sudo install -o elspeth -g elspeth -m 0600 \
     "${BACKUP_DIR:?}/auth.db" /var/lib/elspeth/data-new/auth.db
   ```

5. Use the new paths in the checks below. `sessions.db` and `runs/audit.db`
   exist only after the first start, so check these two after it.

The provider-neutral external-state doctor rejects SQLite, so skip it. Start
the replacement and wait for readiness before checking the configured paths.
The example uses the new folders from step 2.

```bash
sudo systemctl start elspeth-web.service
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
for path in \
  /var/lib/elspeth/data-new/sessions.db \
  /var/lib/elspeth/data-new/runs/audit.db \
  /var/lib/elspeth/payloads-new; do
  sudo -u elspeth test -r "$path"
  sudo -u elspeth test -w "$path"
  test "$(sudo stat -c '%U:%G' "$path")" = "elspeth:elspeth"
done
```

### Restore public service

For either branch with new stores, [admit people again](identity-workflow-cutover.md#admit-people-again-in-the-new-store)
after readiness and before restoring traffic. For SQLite name the new data
folder with `--data-dir` when you run `elspeth composer users bootstrap-admin`.

Only after the selected validation branch and `/api/ready` succeed, re-enable
the reverse-proxy route or Front Door origin. Verify the public `/api/ready`
endpoint and one representative authenticated workflow.

If any validation fails, leave the origin drained. Do not restore public
service merely because the process started.

## Rollback

Rollback is also stop-before-start:

1. Drain the origin.
2. Stop the service and prove zero ELSPETH web processes.
3. If the upgrade moved to new stores, put the previous
   `/etc/elspeth/elspeth-web.env` back too, so that the previous release opens
   its own databases and payload folder. Work done in the new stores stays
   there. Then check whether the previous release supports the schema of the
   databases that the file names. If it does not, keep the service drained and
   repair forward.
4. Restore the coordinated database and payload recovery point when required.
5. Check out the recorded commit and restore its Python environment.
   Stop if `/opt/elspeth/.venv.failed` already exists.

   ```bash
   : "${ELSPETH_ROLLBACK_REF:?set the approved full 40-character rollback commit SHA}"
   [[ "$ELSPETH_ROLLBACK_REF" =~ ^[0-9a-f]{40}$ ]]
   sudo -u elspeth git -C /opt/elspeth fetch --tags --force
   sudo -u elspeth git -C /opt/elspeth checkout --detach "$ELSPETH_ROLLBACK_REF"
   test "$(sudo -u elspeth git -C /opt/elspeth rev-parse HEAD)" = "$ELSPETH_ROLLBACK_REF"
   cd /opt/elspeth
   if [ -d .venv ]; then sudo -u elspeth mv -T .venv .venv.failed; fi
   sudo -u elspeth mv -T .venv.previous .venv
   sudo -u elspeth uv sync --frozen --extra webui --extra azure --extra llm --extra aws --extra postgres
   sudo -u elspeth node --version  # must report v24.x
   sudo -u elspeth npm --version   # must report 11.x
   sudo -u elspeth npm --prefix src/elspeth/web/frontend ci
   sudo -u elspeth npm --prefix src/elspeth/web/frontend run build
   sudo install -D -o root -g root -m 0644 \
     deploy/linux-systemd/elspeth-web.service \
     /etc/systemd/system/elspeth-web.service
   sudo systemctl daemon-reload
   ```

   Stop if the previous release's frozen Python environment or frontend build
   fails.

Choose the branch matching the restored state mode.

### Rollback validation: external PostgreSQL

```bash
sudo -u elspeth env -i PATH=/opt/elspeth/.venv/bin:/usr/bin:/bin \
  /bin/bash -c 'set -a; . /etc/elspeth/elspeth-web.env; exec elspeth doctor deployment'
sudo systemctl start elspeth-web.service
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

### Rollback validation: SQLite

```bash
for path in \
  /var/lib/elspeth/data/sessions.db \
  /var/lib/elspeth/data/runs/audit.db \
  /var/lib/elspeth/payloads; do
  sudo -u elspeth test -r "$path"
  sudo -u elspeth test -w "$path"
  test "$(sudo stat -c '%U:%G' "$path")" = "elspeth:elspeth"
done
sudo systemctl start elspeth-web.service
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

### Restore the rollback

Restore the origin only after the selected branch succeeds. Verify public
readiness and one representative authenticated workflow.

Never run old and new releases together against the same state.

## Troubleshooting

### External PostgreSQL doctor reports a schema mismatch

Keep the service stopped. Confirm the candidate release and database target.
Use `--init-schema` only for a new empty database with the approved schema-owner
credential; it is not an in-place migration command.

### Service cannot write payloads

Check the systemd-managed paths and ownership:

```bash
sudo namei -l /var/lib/elspeth/data/blobs
sudo namei -l /var/lib/elspeth/payloads
sudo -u elspeth test -w /var/lib/elspeth/data/blobs
sudo -u elspeth test -w /var/lib/elspeth/payloads
```

The service unit creates these paths for the `elspeth` account with mode 0700.
Do not weaken permissions to make a displaced or ephemeral mount appear valid.

### Front Door is healthy but the application is unavailable

Probe `http://127.0.0.1:8451/api/ready` on the VM first. Then verify the origin
host name, TLS certificate, route association, health-probe path, and origin
network restrictions. Restore Front Door only after the local readiness gate
passes.

## Completion checklist

### External PostgreSQL completion

```bash
sudo -u elspeth env -i PATH=/opt/elspeth/.venv/bin:/usr/bin:/bin \
  /bin/bash -c 'set -a; . /etc/elspeth/elspeth-web.env; exec elspeth doctor deployment'
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

- [ ] Immutable release commit recorded.
- [ ] Exactly one `elspeth web` process runs with `WEB_CONCURRENCY=1`.
- [ ] `elspeth doctor deployment` passes with the runtime principal.
- [ ] Local `/api/health` and `/api/ready` return HTTP 200.
- [ ] Database and payload backups share a recovery-point record.
- [ ] Public routing was restored only after readiness passed.
- [ ] Deployment log records the availability interruption.

### SQLite completion

If the upgrade moved to new folders, use their paths here and in the checklist.

```bash
for path in \
  /var/lib/elspeth/data/sessions.db \
  /var/lib/elspeth/data/runs/audit.db \
  /var/lib/elspeth/payloads; do
  sudo -u elspeth test -r "$path"
  sudo -u elspeth test -w "$path"
  test "$(sudo stat -c '%U:%G' "$path")" = "elspeth:elspeth"
done
sudo systemctl is-active --quiet elspeth-web.service
curl -fsS http://127.0.0.1:8451/api/health
curl -fsS http://127.0.0.1:8451/api/ready
```

- [ ] Immutable release commit recorded.
- [ ] Exactly one `elspeth web` process runs with `WEB_CONCURRENCY=1`.
- [ ] `/var/lib/elspeth/data/sessions.db` and
  `/var/lib/elspeth/data/runs/audit.db` are readable, writable, and owned by
  `elspeth:elspeth`.
- [ ] `/var/lib/elspeth/payloads` is readable, writable, and owned by
  `elspeth:elspeth`.
- [ ] Local `/api/health` and `/api/ready` return HTTP 200 after the service
  starts.
- [ ] SQLite and payload backups share a recovery-point record.
- [ ] Public routing was restored only after readiness passed.
- [ ] Deployment log records the availability interruption.

## See also

- [Deployment platforms](../reference/deployment-platforms.md)
- [Environment variables](../reference/environment-variables.md#web-deployment-variables)
- [Docker deployment](../guides/docker.md)
- [AWS ECS deployment](aws-ecs-deployment.md)
- [Configure Azure Key Vault](configure-keyvault-secrets.md)
