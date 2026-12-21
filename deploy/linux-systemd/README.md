# Managed Web on one Linux host

The [ordinary installation](../../docs/runbooks/ansible-ubuntu-deployment.md)
uses [elspeth-web.service](elspeth-web.service) alone. The following opt-in
procedure is for a **fresh, offline, single-host SQLite installation** on
persistent local ext4, XFS or Btrfs storage. It cannot adopt existing data.
It does not qualify PostgreSQL, shared storage or multiple hosts.

## Prepare the host

Keep the service disabled, stop all schedules and drain every existing
reader, writer and maintenance process. Use a clean host with no previous
units, overrides or data at these paths. Follow the native runbook for the
release build, provider configuration, network restrictions and TLS. Use
these installation steps in place of its unit, storage and startup steps.

Provision a private group `elspeth-managed` with two dedicated non-login
system accounts, `elspeth-managed` for Web and `elspeth-enroll` for the offline
operator. Only these accounts and the operator may access their respective
private paths. Reserve those identities for the reviewed units. Exclude
other jobs, interactive commands, old executables and remote mounts.
Make the release at `/opt/elspeth`, including its interpreter and dependencies,
operator-owned and readable and executable by both accounts. Neither
account may modify the release or the units. Keep it independent of user
home directories.

From the release root, run the following once. Stop on any failure.
The two `mkdir` calls must create new directories.

```bash
set -e
sudo mkdir -m 0700 /var/lib/elspeth-managed
sudo mkdir -m 0700 /var/lib/elspeth-control
sudo chown elspeth-enroll:elspeth-managed /var/lib/elspeth-managed /var/lib/elspeth-control
sudo chmod 2750 /var/lib/elspeth-control
sudo install -d -o root -g root -m 0700 /etc/elspeth
sudo install -m 0600 deploy/linux-systemd/elspeth-web.env.example /etc/elspeth/managed-web.env
sudo install -m 0600 deploy/linux-systemd/activation.env.example /etc/elspeth/activation.env
sudo install -m 0644 deploy/linux-systemd/elspeth-web.service /etc/systemd/system/
sudo install -m 0644 deploy/linux-systemd/elspeth-enroll.service /etc/systemd/system/
sudo install -D -m 0644 deploy/linux-systemd/managed.conf /etc/systemd/system/elspeth-web.service.d/managed.conf
sudo systemctl daemon-reload
sudo systemctl cat elspeth-web.service elspeth-enroll.service
```

Review the effective units. Both must require the same two root-owned
environment files. Supply the [Web settings](elspeth-web.env.example)
and real secrets privately in `managed-web.env`. Leave database URLs
unset and keep the chosen authentication provider fixed. For local authentication
with closed registration set `ELSPETH_WEB__AUTH_PROVIDER=local` and
`ELSPETH_WEB__REGISTRATION_MODE=closed` before enrollment. In
[activation.env](activation.env.example), assign a unique deployment ID
of 1–64 ASCII letters, digits, underscores or hyphens. Keep generation 1
for first enrollment. This file takes precedence for storage paths,
deployment mode and worker count. Keep both files and the permanent
control directory outside every data backup and restore.

## Enroll once and start

Run `sudo systemctl start elspeth-enroll.service` manually while Web stays
offline. The one-shot service runs `python -m elspeth.web.enroll`. It
creates fresh stores without creating users. On failure or interruption,
preserve everything offline for operator inspection. Never retry against
partial state or edit the activation record.

Only after successful enrollment, transfer the fresh data tree to Web.
Leave the control directory with the offline operator. Its setgid mode
keeps each replacement record group-readable at 0640. Verify ownership
and access before starting.

```bash
set -e
sudo chown -R elspeth-managed:elspeth-managed /var/lib/elspeth-managed
sudo stat -c '%a %U:%G %n' /var/lib/elspeth-managed /var/lib/elspeth-control /var/lib/elspeth-control/activation.json
sudo -u elspeth-managed test -r /var/lib/elspeth-control/activation.json
if sudo -u elspeth-managed test -w /var/lib/elspeth-control || sudo -u elspeth-managed test -w /var/lib/elspeth-control/activation.json; then
    exit 1
fi
```

Expect the data directory at 0700 and local `data/auth.db`, if used, at
0600 owned by Web. Expect the control directory and record to belong to
`elspeth-enroll:elspeth-managed`. Confirm ordinary accounts cannot enter
either private tree. Keep Web stopped through first-user setup.

### First administrator with closed local registration

For a new local-auth installation with registration closed, use the following
reviewed transient units in an operator's Bash terminal after the ownership
transfer. Use the intended administrator's username in both commands. Enter
and confirm the password at the interactive prompt. Stop if either step fails.

```bash
managed_local_users=(
  sudo systemd-run --wait --pty --collect
  --uid=elspeth-managed --gid=elspeth-managed --working-directory=/opt/elspeth
  --property=EnvironmentFile=/etc/elspeth/managed-web.env
  --property=EnvironmentFile=/etc/elspeth/activation.env
  --property=UMask=0077 --property=NoNewPrivileges=yes
  --property=ProtectSystem=strict --property=ReadWritePaths=/var/lib/elspeth-managed
  /opt/elspeth/.venv/bin/elspeth --managed composer users
)
"${managed_local_users[@]}" add alice &&
  "${managed_local_users[@]}" bootstrap-admin local alice --note 'Initial installation'
```

Bootstrap checks that this is the first administrator. If setting an allowance,
supply both `--quota-tokens-per-day` and `--quota-storage-bytes` on the
bootstrap command. Otherwise omit both. Leave registration closed. Managed
commands use the enrolled paths and environment. Omit path and URL overrides
and `--env-file`. Managed mode excludes `composer users remove`.

### Start and recover Web

Start with `sudo systemctl start elspeth-web.service` and check application
readiness before admitting traffic.

The managed process holds its activation lease through server shutdown.
Keep boot activation and external restarts disabled. Every exit, including
a worker failure, needs operator review. Before a coordinated replacement,
keep Web and all other jobs stopped and verify all storage requests have
drained. Preserve the control directory in place. An interrupted restore
stays offline. Only after successful activation update the independent
generation pin to the returned successor, verify restored ownership and
access again, then start manually. Never derive the pin from restored
data or the record. Enrollment is solely for first installation.
Follow the [enrolled SQLite restore procedure](../../docs/runbooks/backup-and-recovery.md#restore-an-enrolled-sqlite-deployment)
before moving any files. If activation's reply is lost, keep Web offline
and confirm the same backup with the outgoing pin before updating
`ELSPETH_ACTIVATION_GENERATION` in `/etc/elspeth/activation.env`.

## Payload maintenance

Review the [retirement effects and retry rules](../../docs/runbooks/database-maintenance.md#payload-retention).
Web enrollment uses environment files. Purge also requires a complete pipeline
settings file. For the paths above, install the following as
`/opt/elspeth/managed-purge.yaml`, owned by `root:elspeth-managed`, mode 0640.
Review the retention period before use. Purge reads the settings without
running the example source or sink.

```yaml
landscape:
  backend: sqlite
  url: sqlite:////var/lib/elspeth-managed/data/runs/audit.db
payload_store:
  backend: filesystem
  base_path: /var/lib/elspeth-managed/payloads
  shared: false
  retention_days: 90
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      schema: {mode: observed}
      on_validation_failure: discard
sinks:
  output:
    plugin: csv
    on_write_failure: discard
    options:
      path: output.csv
      schema: {mode: observed}
```

Drain traffic, stop Web and all other managed clients, then run this reviewed
transient systemd unit from an operator's Bash shell. The system manager
reads both private files in service order. The command runs as the owner
of the Web stores, including local credentials.

```bash
sudo systemctl stop elspeth-web.service || exit 1
managed_web_purge=(
  sudo systemd-run --wait --pipe --collect --unit=elspeth-managed-purge
  --uid=elspeth-managed --gid=elspeth-managed --working-directory=/opt/elspeth
  --property=EnvironmentFile=/etc/elspeth/managed-web.env
  --property=EnvironmentFile=/etc/elspeth/activation.env
  --property=UMask=0077 --property=NoNewPrivileges=yes
  --property=ProtectSystem=strict --property=ReadWritePaths=/var/lib/elspeth-managed
  /opt/elspeth/.venv/bin/elspeth --managed purge --settings /opt/elspeth/managed-purge.yaml
)
"${managed_web_purge[@]}" --dry-run
```

Stop on any error. After reviewing the preview and confirming approval,
run the following in the same shell. This skips the confirmation prompt.

```bash
"${managed_web_purge[@]}" --yes
```

Save the output and review the exit status and any outstanding work before
restarting Web manually.
