# Changelog

All notable changes to ELSPETH are documented here. The current release is
recorded in full. Older entries are summarised: each keeps what the release
was and what an upgrader still needs (upgrade actions, breaking changes,
schema-epoch cutovers, required or renamed settings and removed features).
The full history is in the repository's releases and commit history.

---

## 0.8.21 - 2026-12-28

Upgrading from 0.8.20 requires new databases and a new payload directory.
Every routing gate needs an error route. Runs report when a source stopped
short, even if it discards invalid rows. Web servers can continue
interrupted runs.
Review [payload storage and capacity](docs/runbooks/database-maintenance.md#payload-retention) before upgrading.

### Upgrade notes

1. Finish work and preserve stores for [0.8.20](#before-stopping-0820) or [earlier 0.8.21 builds](#earlier-0821-builds) before step 2.
2. [Install the matching release on every host](#installation).
3. [Choose fresh storage paths and check database settings](#databases-and-storage).
4. [Check settings files and the launch environment](#settings-and-launch).
5. [Update gates, sources, collectors and outputs](#pipeline-validation).
6. [Check connections, service rates and request budgets](#services-and-retries).
7. [Update extensions and audit readers](#extensions-and-audit-readers).
8. [Prepare for replay and verification](#replay-and-verification).
9. [Validate settings and enrol if needed](#payload-retention-and-restore).
10. [Set up Web, update clients and rebuild saved work](#web-and-composer).
11. [Update stop and recovery procedures](#stopping-and-recovering-runs).
12. [Check the first run and its report](#first-run-and-reporting).

#### Before stopping 0.8.20

If coming from 0.8.19 or earlier, follow the intervening upgrade notes first.
Skip their steps for opening existing stores. This upgrade starts with new ones.
Stop schedules and drain Web runs. With the original release and settings,
preview any interrupted work.

- For a run use `elspeth resume <run_id> --settings settings.yaml --format json`.
  Add `--execute` only if `can_resume` is true.
- For a pending export use
  `elspeth export-resume <run_id> --settings settings.yaml --format json`.
  Add `--execute` only if `eligible` is true. Confirm that `export_status`
  is `completed`.

Leave unfinished work in the old store. Check for writes already made before
starting a replacement run. Finish any replay or verification you need.
Finish open Composer drafts. Resolve open reviews and validation errors
before you export them. Keep the exported YAML and the input, prompt and
lookup files it needs.

Stop all clients. Keep a consistent backup of the old databases, payloads,
change journals and Web data with the application that wrote them. Keep that
application for reading old conversations, runs and export bundles. Old share
links and library entries do not carry over. There is no automatic migration.
Do not restamp a store or open the new stores with an earlier release.

#### Earlier 0.8.21 builds

Finish pending imports and other work with the build that started them.
Before stopping Web, export readable drafts that pass export checks.
Keep the YAML and its input, prompt and lookup files even if you get
409 `session_conversation_earlier_release`.

**Sessions epoch 85.** Rebuild library entries whose step, source or output
options took text from an uploaded file. Have a curator other than the
publisher recall each entry. Put the text into the pipeline itself and
publish again on the new build following the
[library publication instructions](#web-and-composer).

Stop checking for the `payloads_purged` resume reason. Remove
`elspeth --managed purge` and `elspeth --managed reconcile-payloads`
from scheduled jobs. Both exit 2.

Stop clients and preserve the installation with its databases and files.
Replace Landscape epochs 52–56, the payload folder and Sessions epochs
80–85 together. Even an earlier epoch-85 Sessions store needs replacement
because `shared_imports` changed. Use a fresh activation record for a new
managed deployment.
If the new build refuses a current Landscape store solely for missing additive
indexes, back it up, apply the statements it prints and reopen the store.
This cannot change the epoch.

When [rebuilding work on the new installation](#web-and-composer), import
the YAML in a new session, recreate proposals and answer any reopened
review cards.

#### Installation

Install 0.8.21 in a fresh Python 3.14 environment with your plugin extras.
Include `postgres` for PostgreSQL, `security` for SQLCipher and `webui` for
Web. Install the same release and plugins for leaders, `elspeth join`
followers and Web workers. On every host check that `elspeth --version`
prints `elspeth version 0.8.21`. Resume requires a matching engine version
in the run manifest. Plugin hashes have also changed.

Match application files, installed packages and versions, Python build,
machine type and C library version across Web workers.

For Composer MCP install `mcp` and `webui`. Keep old sessions with their
`*.events.jsonl` files. Include `sessionless.events.jsonl` and inspect
`*.events.recovered.jsonl` if the server cannot open an event file.
The verifier expects the current result format and ordered `set_pipeline`
arguments. Read saved evaluations with their original release and capture
fresh message responses with tool rows for new evaluations.

#### Databases and storage

From 0.8.20 replace **Sessions epoch 79 with 85** and **Landscape epoch 51 with 57**.
0.8.21 refuses every run database that an earlier release or an earlier
0.8.21 build wrote. It opens only Landscape epoch 57.
Choose empty stores and a separate empty or absent payload directory for
each Landscape database. The CLI defaults to `sqlite:///./data/audit.db`
and `.elspeth/payloads`. Set `landscape.url` and `payload_store.base_path`
to new locations. Web defaults to `sessions.db`, `runs/audit.db` and
`payloads` under `data_dir`. Choose a new `ELSPETH_WEB__DATA_DIR` and
check any `ELSPETH_WEB__PAYLOAD_STORE_PATH` override. Leave the folder
empty so Web can create its `shares/` directory. Only version 3 review
links work. Discard old links and share the rebuilt pipelines again.

**For managed SQLite leave the paths unused.** Even an empty database
file prevents enrolment. Leave the database files and their `-wal`, `-shm`
and `-journal` files absent. Enrol before checking writes, starting Web
or creating accounts.

- **SQLite.** Use a URL such as `sqlite:///data/audit.db`. For writable
  unencrypted Landscape and Sessions stores use plain paths without query
  options or symlink targets. SQLite writes use full synchronous
  commits. Allow for slower writes.
- **SQLCipher.** Use a SQLite URL. Set `landscape.backend` to `sqlcipher`
  and export the passphrase in the variable named by
  `landscape.encryption_key_env` (default `ELSPETH_AUDIT_KEY`).
  Web uses `ELSPETH_WEB__LANDSCAPE_PASSPHRASE`.
- **PostgreSQL.** Set `landscape.backend` to `postgresql` and connect to
  the primary. On ordinary PostgreSQL run `SHOW fsync` and
  `SHOW full_page_writes`. Both must return `on`. Run `SHOW synchronous_commit`
  and require `on`, `local`, `remote_write` or `remote_apply`. On Aurora
  PostgreSQL use the writer and `synchronous_commit=on`.
  `SELECT pg_is_in_recovery()` must return false. After failover check
  recent commits on the new primary before resuming work.
  During a run Landscape replaces the URL's `application_name`. Update
  monitoring filters for `elspeth:<run id>:<process>`. Long or unusual
  IDs are shortened or replaced in part.
  Landscape and Sessions use TCP keepalives. Explicit URL values take priority.
- **URLs.** Use `sqlite`, `sqlite+pysqlite`, `postgresql`,
  `postgresql+psycopg2` or `postgresql+psycopg`. Web database outputs and
  Azure Container Apps acceptance checks require PostgreSQL.
  A CLI SQLite output can use `timeout` on a plain path. For
  SQLite URI options such as `cache` use a `file:` URI with `uri=true`.
  Percent-encode delimiters in database usernames and passwords. Remove
  surrounding spaces, control characters and `=`, `;`, `{` or `}` from URL
  parameter names. For Azure Container Apps remove literal tabs and line
  breaks from both database URLs.

For external PostgreSQL Web deployments set
`ELSPETH_WEB__DEPLOYMENT_STATE_MODE=external-postgresql`. Give
`ELSPETH_WEB__SESSION_DB_URL` and `ELSPETH_WEB__LANDSCAPE_URL` distinct
targets. Set `ELSPETH_WEB__DATA_DIR` and `ELSPETH_WEB__PAYLOAD_STORE_PATH`
explicitly. On Azure Container Apps include `sslmode=verify-full` and
`sslrootcert` once each in both URLs. Set `sslrootcert` to `system` or
an absolute CA path.
Remove `dsn`, `conninfo` and `requiressl`. Omit `gssencmode` or set it
to `disable`.

To keep a change journal set `landscape.dump_to_jsonl` to `true` (default
`false`). For PostgreSQL set `landscape.dump_to_jsonl_path` explicitly.
For SQLite keep the journal in the database directory or below it.
Relative paths start there. With journalling enabled, `--execute` refuses
a `--database` override that would share another database's journal.
Use a separate settings file for the selected database. The `--execute`
forms of `resume`, `export-resume` and `abandon` recover and write the journal.
Keep [journals with their backups](docs/runbooks/backup-and-recovery.md#cli-change-journal-backup-and-restore).

#### Settings and launch

Use UTF-8 YAML. Relative `--settings` paths start in the working directory.
Move values from sibling `<name>.local.yaml` files, Dynaconf hooks, includes and
`DYNACONF_*` or `*_FOR_DYNACONF` variables into the named settings file or
`ELSPETH_*` overrides. Replace markers that refer to Dynaconf's own
settings, such as `@jinja {{ this.current_env }}`, with the intended value.
The loader no longer fills them in from Dynaconf's environment.

For ordinary CLI commands put `.env` in the working directory or name it with
`elspeth --env-file /path/to/.env run ...`. The CLI reports the loaded path
on stderr. `--no-dotenv` skips loading. Export variables for MCP and Web
servers started directly. LiteLLM defaults to production mode. If you need
`LITELLM_MODE=DEV`, export it before starting ELSPETH. Setting it in the
CLI's dotenv file has no effect. `scripts/skill_rgr/run.py` loads a file
only with `--env-file`.

Remove every `ELSPETH_ACTIVATION_*` variable from ordinary CLI environments
and dotenv files. Even one requires managed launch. Supply activation
variables through the managed process environment.

Remove duplicate YAML keys and names that differ only in case where settings
are normalised. Check source, queue and output names and nested `ELSPETH_*`
overrides. Keep just one environment variable per setting. A variable can
still override a file value. Remove `${NAME}` and `${NAME:-default}`
placeholders from inline `lookup` data on `llm` sources and transforms
and from `field_mapping` on `dataverse` outputs. Supply the lookup data
and column names directly.

Remove trailing line breaks from component names, route labels and
destinations. Review earlier outputs if names collided. Check every
`depends_on` path, including paths through a shared dependency. The
top-level file counts towards the limit of three files in a chain.

#### Pipeline validation

**Add `on_error` to every entry in `gates`**, including Web imports.
Leave `commencement_gates` unchanged. Use a named sink to keep the
original row, `discard` for no output, or the eligible closer of the
enclosing region inside a branch. An expression error, null result or
unknown route affects that row. For example, a gate with
`on_error: gate_errors` needs a `gate_errors` sink.

- Keep total growth across one expression within 4,194,304 characters or
  items. Count each operation's increase over its longest input, including
  nested items. Keep integer products within 4,300 digits. A refusal takes
  the error route.
- Check `guaranteed_fields` and required fields. A `text` or `blob_rows`
  source that cannot produce them fails validation. A missing guarantee on
  an input row follows `on_validation_failure`. A missing field promised by
  the step's configured schema follows `on_error`. A batch or collector can
  fail as a whole. A plugin breaking its own output contract can stop the run.
- Keep one result per enclosing member for a collector nested in another
  scope or on a branch ending at a coalesce or row union. Use a single
  summary, such as `batch_stats` without `group_by`, and replicate after the
  merge. Validation checks the declaration and execution checks the count.
- Use separate output paths and a separate audit export path. For numbered
  local files use `mode: write` with `collision_policy: auto_increment`.
  To collect rows in one file use `mode: append` with
  `collision_policy: append_or_create`. If any writer appends, all must
  use the same format. Check old CSV append boundaries for joined records
  and repair unfinished quoted cells. Allow space to stage the whole file.
  Storage quotas and the 10,000,000-row limit per write still apply.
- For local and Azure CSV allow at most 1,000,000 decoded characters per
  field and 10,000,000 per record. S3 uses `max_record_chars` for records.
  A complete oversized CSV or S3 JSON Lines data record can follow
  `on_validation_failure` when the next boundary is known. An oversized
  item in an S3 JSON document stops the read.
- For Web uploads use a non-empty filename other than `.` or `..`, without
  NUL. Keep it within 200 UTF-8 bytes to avoid shortening. Use CSV headers
  that remain distinct after normalisation. For headerless data set `columns`.
  Composer rejects `field_mapping` keys absent from a complete CSV header.
- Use valid UTF-8 text in decoded fields and column names. An unencodable
  CSV header stops the source. A bad JSON key can reject one row. With
  `hz`, `iso2022_*` or `utf-7`, an undecodable record can end the read
  because line boundaries are uncertain. For accurate rejected record bytes
  from a UTF-16 or UTF-32 pipe, send the whole byte-order mark together.
- Check the size reported for existing S3 and Azure Blob outputs. It must
  be a whole number from 0 to 9,007,199,254,740,991 bytes.
- The CLI has no file staging command. For HTTP input use `blob_fetch`
  and pass its `blob_ref` to the reader. For `blob_rows` supply an existing
  registered digest as `payload_ref` in each file entry. Scripts that supply
  their own files need a [preparation run](examples/prepare_payloads.py).
  Register the files after
  [validation and any enrolment](#payload-retention-and-restore), before
  starting the pipeline. The preparation run processes no rows and appears
  as `empty` in the run list.
  A step reading an invalid or unregistered reference gets a row error.
  The decision stays with that row across resume. Correct the reference
  and start a new run. For Web runs supply the file under the account and
  sign-in provider that will run the pipeline. A file still missing after
  shared storage retries can fail one row. A missing file for `blob_rows`
  stops the run before the first row. Restore access and start again.
  Missing local files or damaged registered content can stop the run.
  Each run records `payload_missing` or `payload_damaged` in the audit
  trail once per registered file and failure kind, even across retries and resumes.

#### Services and retries

Replace sample connection values with deployment values. Check database
tables, S3 buckets, Dataverse environments, Power Automate triggers, Azure
storage accounts, endpoints and search indexes. Validation rejects marked
example values with `unfilled_placeholder_option`.

Check `composer_model` and `composer_advisor_model`. Startup rejects a
mismatch when ELSPETH recognises the provider and LiteLLM resolves another one.
Prefix a custom OpenAI-compatible model with
`openai/`. Check shared `OPENAI_*` and `LITELLM_*` variables too. Use
nonblank endpoint keys and printable ASCII header values without leading or
trailing spaces. For OTLP use gRPC text metadata names. Remove `-bin` entries
and duplicate names, including case variants.

Unset `AZURE_OPENAI_AD_TOKEN` when an Azure Composer role has an explicit
endpoint key or an Azure `llm` source or transform supplies `api_key`. For
Bedrock with an explicit AWS key pair, unset a nonempty
`AWS_BEARER_TOKEN_BEDROCK`.

Set `ELSPETH_FINGERPRINT_KEY` before running with credentials in fixed URL
queries. Check `web_scrape`, `blob_fetch`, Azure LLM endpoints and Dataverse
URLs. Include row values, document URLs and redirects that need fingerprints.
In `web_scrape` a function key or `jwt` belongs in the fixed `url`,
outside `query` and `query_fields`. Keep the same key and credentials until
the run finishes. Changes can alter step IDs and prevent resume.

Review what your deployment may store or send to the advisor. Remove
unnecessary personal data. Use `{secret_ref: NAME}` for authorised Web
credential options. Check each `secret_wiring_allowlist` path against the
plugin's permitted destinations, including nested options.

Two changes to `secret_wiring_allowlist` apply only to Azure Blob. Web pipelines
can use a SAS token, a service principal or the server's managed identity
only at a storage account address the operator permits.

- For each `azure_blob` source or sink rule with `option_key` set to
  `sas_token` or `client_secret`, add `origin`. Use the HTTPS address of the
  storage account, for example `https://name.blob.core.windows.net`.
  Without it the Web server does not start and names the rule.
- For managed identity add a rule for each storage account address and
  component type. Set `component_type` to `source` or `sink`. Include
  `plugin: azure_blob`, `option_key: use_managed_identity` and `origin`.
  Omit `secret`. Without a matching rule, validation and launch refuse
  the pipeline and show an example rule.

Remove rules for options written to output and for paths inside those
options. Use `origin` only for the Azure Blob options listed above.
Omit it for `connection_string`. These rule changes require no store migration.

A Web pipeline that calls a Power Automate flow with managed identity or
a service principal needs the flow's current address. If the host is
`logic.azure.com` or a subdomain, copy the current address from the trigger
in Power Automate. Update `trigger_url` and `allowed_origin` and permit the
new origin in `power_automate_allowed_origins`. Signed addresses are unchanged.

For CLI pipelines set overrides under `rate_limit.services.<service>`.
For Web set `ELSPETH_WEB__EXECUTION_RATE_LIMIT` to JSON such as
`{"services":{"openrouter":{"requests_per_minute":60,"limiter_wait_seconds":30}}}`.
LLM profiles using the same provider share its limit.
A service without `requests_per_minute` inherits `default_requests_per_minute`
(default 60). Set the service to 60 explicitly to keep its former rate if
your default differs. Waiting for capacity has no default time limit, including
for Textract. Set `default_limiter_wait_seconds` or a service's
`limiter_wait_seconds` to a finite positive number to cap each wait. Provider
timeouts exclude this wait.

A wait refusal before the first send records `request_sent=false` and no
provider latency. For `LimiterRetryNotSent` the sink sent earlier requests.
Read `request_sent=true` for the operation and `retry.request_sent=false`
for the refused retry. A transform sends `limiter_wait_exceeded` to
`on_error` without retry.
Preflight and source refusals fail the run. Check sink failure handling,
including the new Power Automate failure code of the same name.

Allow for extra model calls. `retry.max_attempts` includes the first attempt
and defaults to three. Set it to one to disable generation retries. The
`llm` source retries transient provider errors. Transforms can retry empty,
malformed or invalid structured answers. A length stop is retryable for
structured output. A provider refusal or content filter ends the query.
Only the affected query is repeated in a multi-query step. Budget separately
for capacity retries. In a sequential multi-query step these can continue
up to `max_capacity_retry_seconds` before the first rejected generation.
In Composer allow up to two further provider calls after a retryable
malformed reply, including during ordinary editing.

Review `fields: all` on `keyword_filter`, `azure_content_safety` and
`azure_prompt_shield`. It includes text and keys inside objects and lists.
The Azure plugins treat each such field as one text. Each text must fit
10,000 characters. A longer text fails the row before any call for that row.
Use named text fields to select what to send.

Web validation limits `web_scrape` responses to 10 MiB both before and
after decoding. Under `http` keep `max_body_bytes`, `max_encoded_body_bytes`
and `max_decoded_body_bytes` at or below 10,485,760.

Recheck `web_scrape` selectors and pagination against saved pages. The HTML
parser is lxml. The switch from html2text to markdownify can change
spacing, lists, tables and links. Reduce the page size for parsing limits or
use text output for Markdown limits. Correct invalid `url_field` values in
`web_scrape` and `blob_fetch`. Use forward slashes and encode spaces as
`%20`. A malformed address takes `on_error` with cause `malformed_url`.

#### Extensions and audit readers

Rebuild custom plugins against the [current interfaces](#plugin-and-audit-contracts).
Update audit consumers for export v4 and source snapshot v3. Remove
`landscape.export.serialization_version` or set it to `audit-export-v4`.
Update row and call readers to handle `missing` instead of `purged` when
a referenced file is absent. The hash remains. Reproducibility grades
are `full_reproducible` and `replay_reproducible`. Remove any dependency
on `attributable_only`.

Update Landscape queries that read `sink_effect_streams.role`. That column
is gone. Each output has one stream for both roles. Read `primary` or
`failsink` from `sink_effects.role` for each write.

For Composer MCP use `elspeth-composer --scratch-dir <new-directory>`.
Check [Composer integrations](#composer-integrations) against fresh data.
Read `order_changed` when present in `diff_pipeline`. Accept `sources_order`
and a merge's `branches_order` in `get_pipeline_state` changes.

#### Replay and verification

**New in 0.8.21.** Plan a fresh capture in the new Landscape store.
Keep its stored payloads. Put `payload_store` in YAML and remove
`ELSPETH_PAYLOAD_STORE` and its nested overrides. Run the queries in
each multi-query LLM step in sequence. Set `pool_size: 1` on the step
or its profile. Profile queries with `query_input_mode: ordered` already
run in sequence.

**As in 0.8.20**, use supported built-in plugins without Key Vault.
Put `run_mode`, `landscape.url`, concurrency and plugin settings in YAML.
Remove environment overrides for these and for `replay_from`, dependencies,
probes, commencement gates and telemetry. Set `telemetry.enabled` and
`landscape.export.enabled` to `false`. Leave out `depends_on`,
`collection_probes` and `commencement_gates`. Omit LLM tracing or set
`tracing: {provider: none}`.

For replay or verification, choose a capture with a completion time and
status `completed`, `completed_with_failures` or `empty`. Set `replay_from`
to its literal run ID and `run_mode` to `replay` or `verify`. Set
`concurrency.max_workers: 1` even if the capture used more workers.
Keep all other effective settings, plugins and routes the same as in the
capture. Do not join or resume a replay or verification run.

Capture again if the source needed substitutions in quarantined rows or
the required call evidence is missing. Replay uses the source run's call
records as its inventory. It checks where each required call belongs and
that it is used exactly once. Textract needs the recorded attempt
and the bucket check each call joined. Replay can repeat a recorded
`BatchDeliveryTimeout` after confirmed worker success. An unconfirmed
completion cannot supply that replay. Verify uses live responses.

#### Payload retention and restore

For CLI reads on shared storage set `payload_store.shared: true` to retry
files that take time to appear. It defaults to `false`.

Remove `payload_store.retention_days` from pipeline YAML,
`payload_store_retention_days` from Web settings and
`ELSPETH_WEB__PAYLOAD_STORE_RETENTION_DAYS` from the environment.
Even the old default of 90 is refused. Disable scheduled cleanup jobs.
**0.8.21 never removes a file from the payload directory.** The directory
only grows, so plan disk space for it. Do not delete files from it by hand.
`elspeth purge` exits 2 without a preview or a purge. Remove calls to
`PurgeManager` and payload store deletion methods from scripts.

For ordinary CLI pipelines run `elspeth validate --settings settings.yaml`.
Both validation commands in this section print
`✅ Pipeline configuration valid!` and exit 0 on success.

**For managed deployments, enrol before first use.** Existing stores cannot be
adopted. Use one Linux host with local ext4, XFS or Btrfs storage. Mount a
local volume in containers. Follow the [Web systemd procedure](deploy/linux-systemd/README.md)
for Web. Set `deployment_target: linux-systemd` and
`deployment_state_mode: sqlite-single`. Use one process (`WEB_CONCURRENCY=1`).
Leave database URLs unset for the systemd installation. Before enrolment,
set the Web configuration, including any LLM profiles the deployment uses.
If you set `default_llm_profile`, name a configured profile.

With Web stopped run `sudo systemctl start elspeth-enroll.service`.
After success transfer the data tree and complete the linked ownership
checks. Keep Web stopped during account setup. For closed local
registration follow the
[service account commands](deploy/linux-systemd/README.md#first-administrator-with-closed-local-registration).
Under `elspeth --managed composer users` run `add <username>` then
`bootstrap-admin local <username> --note 'Initial installation'`.
Omit storage overrides and use the administrator's visible username
of at most 256 characters.

For managed CLI set `landscape.url` explicitly. For SQLite or SQLCipher
use an unused plain file path without URL options. For PostgreSQL use
an empty database and include the host and database name. The only
PostgreSQL URL options allowed are `sslmode`, `sslrootcert` and
`connect_timeout`. Use `payload_store.backend: filesystem` and
`payload_store.shared: false`.
Export the pipeline settings and credentials first. Before setting the
activation variables run `elspeth --no-dotenv validate --settings settings.yaml`.
After activation the CLI requires `--managed`, which excludes `validate`.

For [CLI enrolment](docs/runbooks/database-maintenance.md#enroll-before-first-use),
create a private permanent control directory on local storage outside the
data and backup trees. Export all three activation variables.
Set `ELSPETH_ACTIVATION_RECORD` to an absolute path for a new record there.
Set `ELSPETH_ACTIVATION_DEPLOYMENT` to a unique ID of 1–64 ASCII letters,
digits, hyphens or underscores and `ELSPETH_ACTIVATION_GENERATION` to `1`.
Run `python -m elspeth.enroll --settings settings.yaml` once offline.
Continue only on exit 0. Otherwise preserve the installation offline for inspection.
Keep those three variables and the same working directory afterwards. Put
`--managed` before the command. Supply
`--settings` explicitly for managed `run`, `join`, `explain`, `resume`,
`abandon` and `export-resume`. For `explain` also supply `--database`
with the enrolled SQLite file path. `explain` cannot open a managed
PostgreSQL database. Managed commands skip dotenv files and refuse
`--env-file`.

Back up the databases and payloads together. Restore them from the same
backup. Keep the activation record in place. Follow the
[enrolled SQLite restore procedure](docs/runbooks/backup-and-recovery.md#restore-an-enrolled-sqlite-deployment)
and set the returned generation before restarting. Never re-enrol restored
stores. Keep an enrolled PostgreSQL deployment offline if it needs restore.

#### Web and Composer

For unmanaged Web configure profiles before starting the server.
For external PostgreSQL Web deployments run
`elspeth doctor deployment --init-schema` against the fresh targets.
Then run `elspeth doctor deployment`. Require exit 0 and
`OK landscape_commit_route`.

New stores hold no people or roles. Complete managed account setup before
starting Web. If you appointed the administrator during enrolment, skip
bootstrap here.

For unmanaged Web use the server's database URLs and data directory.
Set `username` to the administrator's username. For closed local
registration, create the account with the first command. Use the second
command to appoint the administrator once. For another sign-in provider,
run only the second command. Replace `local` with the provider's name and
`"$username"` with the person's provider subject.

```sh
elspeth composer users add "$username" --data-dir "$ELSPETH_WEB__DATA_DIR"
elspeth composer users bootstrap-admin local "$username" \
  --note 'Initial installation' --data-dir "$ELSPETH_WEB__DATA_DIR"
```

After provisioning, check that Sessions accepts writes. If the store
refuses the initial recovery pass, the server does not start. A server
already running retries the pass. Start Web. For managed Web use
`sudo systemctl start elspeth-web.service`. Require HTTP 200 and
`ready: true` from `GET /api/ready`. Before opening access, update
clients from `/openapi.json` and check the [Web API changes](#web-api-changes).

Admit everyone else again. Give people who build or run pipelines the role
`user`. An administrator cannot hold that role as well, so use a second
account.

Keep a separate Web import copy of the YAML. As in 0.8.20, omit `checkpoint`,
`collection_probes`, `commencement_gates`, `concurrency`, `depends_on`,
`max_bound_region_depth`, `max_expand_group_width`, `rate_limit`, `retry`,
`run_mode`, `replay_from`, `telemetry`, `metadata`, `llm_profiles` and
`default_llm_profile`.
Use named `sources` and lower case for source, queue and output names.
Quote IDs outside ±9,007,199,254,740,991. Import refuses keys that would
merge when saved. Correct invalid Unicode, dates, tags and nesting beyond
64 levels. Remove reviews from sinks and use registered decision terms.
Web ignores a `payload_store` with only `base_path`, `backend: filesystem`
or both. Remove other payload settings. The deployment supplies the store.

Start new sessions and import the edited copies. Rebuild unreadable graphs
from the original inputs. **Import YAML** lists missing inputs, prompts
and output paths. Supply the files listed for source, step and output
options. Check lookup data and re-enter other options marked `Not exported`.
Keep file comments in step with renamed or removed components. If a query
can use the step's common prompt, supply its file or choose that prompt
explicitly. Otherwise fill in any missing prompts before running.

Check the order of sources, branches and routes before sharing again. Web
runs, shared copies, paged reads and MCP files keep declaration order.
Old copies can still be sorted by name. Compare old results where source order
matters or `merge: union` has competing values. For `union_collision_policy`,
both `last_wins` (the default) and `first_wins` follow branch order. In the
old audit store inspect
`nodes.sequence_in_pipeline` and the `union_field_collisions` and
`union_field_origins` in `node_states.context_after_json`. Correct the order
before rerunning affected pipelines.

Ask the planner to include every required prompt shield and content safety
step. Check each queue input and every output that receives model answers.

- Cover earlier copies of a model answer by name or use `fields: all`.
  Composer refuses a draft if a step changes a protected answer field and
  a required output control misses a copy that still carries the answer.
  You can also write the changed value into a new field so the protected
  answer reaches the control unchanged.
- When joining branches into one row, cover every copy made before the
  join, changed or not.
- After a join with `merge: nested`, use `fields: all`. If the control
  lacks that option, lift the texts into fields and drop the branch
  objects with a `field_mapper` that has `select_only: true`.

Complete open reviews before execution or library publication. Check the
fields, queries, lookup data, images and answer format on prompt cards.
Changes to these, term definitions or upstream paths can reopen decisions.
After **Stop reviewing**, answer any outstanding cards, including those
for prompt files, request identity and prompt shields. For library publication
put file-backed option content in the pipeline and use profile-bound sources.
Remove `file_inject` steps that use uploads. On 409 `library_reserved_option`
rename the field or correct the file reference before publishing again.

Edit structured prompts in `prompt_template_parts`. Give each new definition
an `interpretation_ref` and a fresh review. Keep template expressions in the
prompt. For plain text omit definitions and send the new `prompt_template`
with `prompt_template_parts: null`. Validate after saving a prompt file.

Keep messages and edits within **10,000 characters**, including whitespace
and the text Composer adds to file requests. For an unavailable graph,
copy unsent text, then choose **Recover draft**. Confirm the offered
version or start empty if no version is editable. Check the restored graph
before resending. Review every rebuilt gate's condition and routes before
running. The session retains its history.

Before launch, check the storage account address shown when you
approve an Azure Blob SAS token or client secret.

#### Stopping and recovering runs

For new runs keep `checkpoint.enabled` true. If you need unread rows from
a single `csv` or `json` source, keep `snapshot_for_resume: true`. The
64 MiB limit still applies. A snapshot can supply unread rows only after
capture finishes.
If input stopped without a complete copy, start a new run.

CLI resume refuses JSON array, document, S3 and Azure Blob outputs and
`web_scrape` with `method: POST`. The startup warning lists unsupported
outputs in the directly launched pipeline. Check POST steps and dependent
pipelines separately. Check remote results before starting again.
Before resuming a `mode: write` output, check that nothing else has
written to that file since the stop. The resume can replace it.
With `--format json`, `run` and `resume` can report `output_unavailable`
on stderr and exit 1. Read `plugin` and `cause`. Restore access to the
output before retrying. For a Dataverse write marked `UNKNOWN`,
[check the destination before starting a new run](docs/runbooks/sink-effect-recovery.md#finish-the-work-after-unknown).

**Stopping.** CLI Ctrl-C or a termination signal normally pauses work with
exit 3. Completed work keeps its result. To write finished rows, allow
about 90 more seconds for one wait on the SQLite Landscape write lock or five
seconds for a local output file lock. A second Ctrl-C can end the wait. Web allows
30 seconds for process recovery. If the final write fails, check again
after the leader's lease expires. Expiry alone leaves the status unchanged.

For `elspeth join --format json`, accept `interrupted` without `worker_id`
if the worker stopped before joining. A follower can exit 1 with
`payload_error` on stderr and `error_type` set to `RunTakenOverError`.
Another worker has taken over the run.

**Web recovery.** The new server cannot continue unfinished Web runs
accepted before the upgrade. Submit that work again after the
[checks on the old installation](#before-stopping-0820).

Keep the runtime, allowed plugins, profiles, credentials,
fingerprint key, rate limits and settings stable. Changing even an unused
plugin can end recovery. Web checks eligible runs at startup and every
`orphan_run_check_interval_seconds` (default 300). Recovery ends after
20 consecutive leaderships without progress. A gap of at least 24 hours
between leaderships resets that count. Three counted handovers at one
leader epoch in one process also end recovery. Check the server log.

- For `run_recovery_deferred` read `cause` and `operator_action`. Restore
  any missing store or credential. Web retries automatically.
- For `run_not_continued_for_its_owner` check for an inactive account or
  archived session. Once active, the owner can stop the run and start again.
- For `run_pipeline_recovery_required` check `runs.saga_state` and
  `runs.recovery_required_reason` in Sessions. A run in `recovery_required`
  needs intervention. Check external writes and the owner before cancelling.
- On `run_recovery_continuations_used_up` check outputs before starting again.
- On `run_recovery_record_damaged` arrange repair. For replacement work
  start a new session.

**CLI takeover.** Stop Web recovery first. Use matching settings and stores.
On enrolled installations put `--managed` immediately after `elspeth`. Undecided
rows can repeat steps and provider calls. When resuming a Web run, the CLI
can read only the recorded user's own files and those the run already accepted.

1. Check Landscape. For `interrupted` or `failed` go straight to step 3.
   For a Web run still `running`, wait for the leader to leave or its lease
   to expire. A live leader gives `leader_live`. If the other resume checks
   pass, `--format json` then reports `run_owned_by_admitting_service`.
2. Preview `elspeth abandon <run_id> --settings settings.yaml --format json`.
   Abandonment can permanently settle outstanding work. Proceed only if
   `admissible` is true, `forecast_abandoned_tokens` is null and
   `resume_reason` identifies Web ownership as the only obstacle.
   Only then repeat the command with `--execute` and confirm that
   `run_status` is `interrupted`. In the `abandon` result, `abandoned_tokens`
   can be null if the whole-run count could not be read. On
   `abandon_seat_release_failed` the command exits 1 after recording
   `interrupted`. Check the run and the leader's lease before continuing.
3. Run `elspeth resume <run_id> --settings settings.yaml --format json`.
   This preview checks the graph. If `can_resume` is true, repeat with
   `--execute`.
   For an interrupted audit export use `export-resume` instead.

After Ctrl-C during CLI resume, the next Web recovery pass can continue
the run when Web restarts if the session's run is still open. Use **Cancel**
on the run page to end it. Cancellation may wait for a lock or recovery.
It cannot undo a completed result.

#### First run and reporting

Use a small known-good input and separate test outputs. Validate Web
pipelines in Composer before running. If enrolled, put `--managed` before
`run` in the following CLI command.
`elspeth run --settings settings.yaml --execute --format json`.
For a clean one-to-one pipeline expect exit 0 and `completed` in
`run_completed`. Check that `total_rows`
and `succeeded` match the input count, `discarded_by_source` and
`sent_to_fallback` are zero and `sources_cut_short` is empty. Check outputs,
error routes and [run results](#run-results) before restarting schedules.

For `elspeth health --json` check `checks.database.status` for failure.
`checks.database.value` gives the exception name for connection errors
and a message for invalid URLs or SQLite filenames.

`scripts/acceptance_battery.py run-graph` expects `completed`. Use
`--expect-status` for another result. Handle exit 1 for an unexpected
result, a failed status poll or HTTP 403, and exit 3 on polling timeout.

### Web API changes

For the request and response formats see the
[desktop API changes](docs/reference/remote-desktop-api/0.8.21.md).

- Complete `POST /api/auth/sso/complete` with the cookies of the browser
  that began sign-in. `POST /api/auth/verify-email` returns
  `{"status":"verified"}`. Sign in with the password afterwards.
- Local password sign-in failures return HTTP 401 with
  `{"detail":"Invalid credentials"}` for every reason. The authentication
  audit record has the category.
- An open Web page keeps using the account it shows when another tab
  signs in. Reload the page to pick up the latest stored sign-in.
- When setting `freeform_intro_dismissed_at` or `tutorial_completed_at`
  with `PATCH /api/composer-preferences`, include `Z` or an offset. A time
  without a zone returns 422. SQLite-backed Web responses give UTC offsets.
- Send only `yaml` to `POST /api/sessions/{id}/state/yaml/missing-files`.
  Upload any files the session still needs with
  `POST /api/sessions/{id}/blobs`, one multipart `file` per request.
  Use each uploaded file's ID once its status is `ready`.
  Then send `yaml` to `POST /api/sessions/{id}/state/yaml` with the applicable
  `source_blob_ids` or `source_blob_rows`, `inline_blob_bindings`,
  `common_prompt_queries` and `sink_path_bindings`. An unanswered choice
  between a missing prompt file and a common prompt returns 400
  `import_prompt_files_missing`. HTTP 400 also names a sink with
  `interpretation_requirements` or a component with an unregistered decision
  term, and an `llm` step with a prompt that is neither text nor a prompt file.
  Correct the YAML and import again.
- A shared view or import returns 422 `shared_pipeline_name_not_text` or
  `shared_pipeline_unreadable` for a bad name or snapshot. Correct the
  original and share again. For execution errors
  `literal_credential_not_durable` or `environment_reference_not_durable`
  (422), replace the value with a supported Web reference before retrying.
- For `POST /api/sessions/shared/{token}/import`, omit `Idempotency-Key`
  for a new import each time. To retry one import, send a canonical UUID
  on the first request and reuse it with the same recipient and exact link.
  An invalid key returns 422, a pending decision or conflicting link 409,
  and a deleted destination or discarded transfer 410.
- On 409 `composition_state_unavailable` confirm the offered target, then
  send `POST /api/sessions/{id}/state/revert` with a fresh canonical UUID
  in `operation_id`. Set `state_id` to `revert_target.state_id` or `"empty"`
  when offered. Set `expected_current_state_id` to the unavailable version's
  ID. Reload and confirm again after a conflict.
- `GET /api/sessions/{id}/state/versions` can return an entry with only
  `id`, `session_id`, `version`, `created_at` and `error_type`. Check for
  this form before opening a version. It has no graph, validation result
  or milestone.
- A turn can report `stored_graph_unavailable`. Execution, message listing
  and forking can return 500 `audit_integrity_error`. Stop retrying and
  report the affected session.
- A graph proposal made before the first draft can return
  409 `proposal_base_state_changed` and stay pending if a draft has since
  been saved. A tool ineligible for approval returns 422
  `proposal_tool_not_eligible` and the proposal is rejected. Another
  acceptance returns 409. Refresh the draft and request a new proposal.
- On 422 `proposal_required_controls_changed`, read `detail.missing_controls`.
  The pending proposal is rejected. Ask Composer to propose the change
  again with those controls.
- With `include_tool_rows=true` use `stored_payload_hash`,
  `stored_display_arguments_hash` and `stored_display_result_hash`.
  On fallback receipts use `stored_arguments_hash`, `stored_result_hash`
  and, when present, `stored_authority_arguments_hash`. These identify the
  stored data. Rendered hints can change the displayed text.
- Handle `waiting` as a separate WebSocket frame with `run_id`, `event_type`
  and `since`. A null `since` clears the wait. There is no sequence number,
  timestamp or `data` envelope. Read `sources_cut_short` from run accounting
  and `transform_details_error` from the discard summary.
- `POST /api/runs/{id}/cancel` can return 409 after recording the
  cancellation. If the response says the request was kept, arrange repair
  of the run record. The request takes effect after repair.
- In discard summaries, `transform_validation` can occur several times for
  one step, once per reason. Read `reason`, `reason_text` and the sampled
  `rows`. Each sample gives `row_id`, `source_row_index` and `token_id`.

### Plugin and audit contracts

- In scripts that start runs, create `stage` with `RunPayloadContext.stage`.
  Call `stage.store.store_as` for each input, giving `field_name` and
  `critical`. Then call `begin_run` with `payload_admission=stage.admission`
  and `payload_policy=stage.store.policy`. After the run header is committed,
  call `stage.activate(token=leader_token)` with the current leader's
  coordination token before writing run payloads.
- For [custom sources](docs/contracts/plugin-protocol.md) that cannot finish,
  make `ctx.record_validation_error` the last record and lock the source
  contract. Use the returned token to raise `SourceNotReadToEndError` with
  the same reason and `error_id=token.error_id`. For quarantine pass the
  `SourceRow.quarantined(...)` for that refusal as `last_row`. Do not yield
  it separately. Omit `last_row` for discard.
  `verified_sources` maps names to `SourceReading` records containing rows
  and an optional stop.
- Outside `BaseTransform` implement `author_promised_output_fields()`.
  Return a `frozenset` of fields promised only by configuration. Set
  `flush_may_emit_multiple_rows` to `True` if a configured flush can emit
  several rows and `False` otherwise.
  Collector plugins receive start, preflight where required, completion
  and close calls on runs and resumes.
- Implement `longest_call_seconds` on custom `BatchTransformRuntime` classes.
  Include retries inside one call and exclude the local rate limiter wait.
  `BatchTransformMixin` defaults to 3,600 seconds. `batch_wait_timeout`
  must fit within the declared call time.
- Check custom sinks against `SinkProtocol`, including `write_target()`,
  `declared_display_headers()`, `bind_original_header_contract()` and
  `_log_diversions()`. Implement `reconcile_fresh_member_effect` if declaring
  `FreshMemberReconcileCapability`.
- For sinks with `supports_resume=True`, implement `configure_for_resume()`
  without changing the configured write mode or collision policy. Remove
  code that switches to append mode on resume.
- Remove uses of `SinkCapabilities.default_file_extension` and
  `FILE_SINK_REPAIR_EXTENSIONS`. Supply the output filename explicitly.
- HTTP clients should catch `HTTPResponseBodyRefused` in place of
  `HTTPResponseBodyTooLargeError` and `HTTPResponseEncodingLimitError`.
  Pass `response_classifier` to `AuditedHTTPClient.post`, `get`,
  `request_ssrf_safe` and `get_ssrf_safe`. Supply a classifier for
  admitted 2xx responses or `TransportOnly` when no service verdict is needed.
- Replace `HTTPLimiterRefusal` with `LimiterWaitExceeded` from
  `elspeth.contracts.errors`. For `HTTPPolicyError` with code
  `limiter_wait_exceeded`, read the wait budget from
  `limiter_refusal.wait_budget_seconds`.
- Supply `parse_response` on `SinkEffectHTTPPostRequest` and
  `PowerAutomateOperationClient.post_json`. It receives the response bytes.
  Include its result in `SinkEffectHTTPPostResponse.parsed`.
- Return transform errors as dictionaries with string keys and a recognised
  `reason`. Convert set views to lists. Reserve `repr`, `representation`,
  `serialization_error` and `__non_canonical__` at the root and
  `__evidence_redacted__` at every level. Invalid shapes can stop the run.
- Keep ordinary detail within 1 MiB each for error reasons, success reasons
  and completion context. Large error values can become markers, including
  individual texts above 256 KiB. Excessive success detail can fail the row,
  batch or group. An oversized error context becomes a note. Complete
  pagination and rejected-attempt lists can take a record above 1 MiB.
  Check for `__evidence_redacted__` before reading nested fields. On
  `__non_canonical__` records read `serialization_error`.
- Read `row_errors_omitted` and other `_omitted` counts
  alongside sampled lists. The shipped batch transforms retain up to 512
  row errors. For `batch_replicate` also read `quarantined_omitted`.
  Each member's disposition is still recorded. For `baseline_variant_missing`
  read `expected` as an excerpt. Labels over 200 characters can be shortened.
  Compare with `baseline_variant` in the settings.
- Use `audit_records.v4.jsonl` for CSV deliveries. Read
  `rate_limit_policy` on runs, `limiter_wait_ms` on calls and
  `claim_first_attempt` on node states. Record hashes change. Keep v3 bundles
  with their original reader. Do not relabel them.
- In v4 exports, `sink_effect_stream` records no longer have `role`.
  Read it from `sink_effect` or `sink_effect_member` records. Direct and
  diverted writes can share one stream.
- Import `RowDataState`, `RowDataResult`, `CallDataState` and `CallDataResult`
  from `elspeth.contracts.row_data` or `elspeth.core.landscape`. Remove
  calls to `update_grade_after_purge`.
- Check `run_sources.lifecycle_state` for `cut_short` and read
  `run_sources.cut_short_error_id`. Retire `loaded`. The quarantine sink
  also receives null for substituted values. Check the substitution record
  before reusing that output. Successful collector flushes record ordered
  child and payload evidence as well as counts.
- Use `ValidationErrorSchemaMode` from `elspeth.contracts.audit`. Accept
  the new values `field_normalization`, `odata_strip` and `validation`.
- Invalid lineage can stop resume, export, run diagnostics and lineage
  analysis. Callers of `can_resume` must handle `AuditIntegrityError` as
  well as a refusal. Count `StartedWorkHandedBack` as a failed attempt.
  The row remains undecided. Use its later outcome when counting failures.
- For transform failures routed to a sink or discarded and batch failures
  routed to a named sink, compare `error_hash` with the first 16 hex digits
  of SHA-256 over the recorded UTF-8 reason. `expand_width_exceeded` has no
  corresponding transform error row. Accept `db+quoted://` for encoded
  table names alongside `db://`. Recorded driver arguments can change
  configuration hashes. A declaration error with unencodable details
  can have a null `payload` and `payload_unavailable: unencodable_text`.

### Composer integrations

- Use `ComposerHint` objects for static and post-call hints. Declare the
  tools they require. `list_sources` and `list_sinks` omit `composer_hints`.
  Use `get_plugin_schema` or `get_plugin_assistance`. Catalogue and CLI
  hints remain text. Model and MCP results include applicable hints.
- Pass typed history from `elspeth.contracts.composer_messages` to the
  Python service using `UserMessage`, `AssistantMessage` and `SystemMessage`.
  Preserve the original user message ID and mark human
  text with `user_authored=True`. Planner text blocks require `type: text`
  and string `text`. The only optional field is `cache_control`, null or
  `type: ephemeral` with optional `ttl` of `5m` or `1h`. Unsupported fields
  can cause a retry and another charge.
- For argument errors read `error_code`. When `validation_errors` is
  present, read it in order. An empty location refers to the whole
  argument object. `repair_instruction` is optional.
  In `set_metadata` omit the description to retain it or send an empty
  string to clear it. Explicit null is refused. A blank name gives
  `invalid_metadata_name`.
- For `duplicate_connection_consumer`, `validation.graph_repair_suggestions`
  gives one code and reason. It no longer lists `connection` or
  `affected_consumers`. Read the connection names from
  `validation.errors[].component`.
- MCP callers should check `isError`. Inspect inline prompt targets again
  after a change, checkout or restart. `change_substring` refuses file targets.
  Composer MCP tools `list_sessions` and `delete_session` no longer return `state`.
- Update filters to lower case for planner refusal codes and the tool codes
  `schema_validation`, `discovery_only`, `duplicate_resolved_interpretation`,
  `rate_cap_per_term`, `rate_cap_per_session_day`, `blob_quota_exceeded`,
  `discovery_no_gain` and `terminal_call_not_alone`. The planner code
  `DISCOVERY_ONLY` is gone. An unoffered tool gives `arg_error` with
  `tool_not_offered`. Compare historical captures by release.
- Direct Sessions readers can find `metadata.owed_decisions` on saved
  drafts. It is absent from the API and YAML.
- Handle `failed` in `ComposerToolStatus`. A tool that completed with a
  refusal keeps its result and hash without advancing the revision.
  Argument errors still use `arg_error`.
- Tool records use `admission_reference` and can include `staged_proposal_id`.
  Read `composer.private-tool-evidence.v2`,
  `tool_proposal_created.v2` and `pipeline_proposal_created.v4` with this
  release. New advisor checkpoints omit `email_redactions`. Older
  checkpoints can contain a count or null.

### Run results

The table gives `execution_result.status` and the CLI exit code.
In `run_completed.status`, `empty` appears as `completed` and
`completed_with_failures` appears as `partial`.

| What happened | Result for an otherwise clean run |
|---|---|
| No rows were taken, including a source discarding all rejected records | `empty`, exit 0 |
| Some rows succeeded and the only other rows went from an output to its fallback | `completed`, exit 0 |
| A step failed or an output discarded a row, and some rows succeeded | `completed_with_failures`, exit 1 |
| A source quarantined rows, even if the output diverted or discarded them | `completed_with_failures`, exit 1 |
| Work was taken but nothing succeeded or counted as quarantined | `failed`, exit 2 |
| A source stopped short and some rows succeeded | `completed_with_failures`, exit 1 |
| A source stopped short and no rows succeeded | `failed`, exit 2 |

An output schema mismatch follows `on_write_failure`. If the fallback also
refuses the row, it is discarded. A step failure still counts as failed when
its error sink diverts the row again. To retain varied rows use a fallback
with `schema: {mode: observed}`. On CSV outputs `require_all_rows: true`
also stops preparation at schema refusals. Earlier writes remain.

A diverted row's `__diversion_timestamp` uses the original run's start
time in UTC, including during replay and verification. A stored start time
without an offset is treated as UTC.

For a short read, check `source_name` and `reason` in each CLI
`sources_cut_short` entry. Web run accounting gives one text entry per
source instead. Correct the input and start a new run. Rows before the
fault can already be in the outputs. A failed run does not start its
audit export.

Keep stdout and stderr separate. With `--format json` the CLI sends the
requested output to stdout. Read stderr by line. JSON log records have
`level`. Error events such as `export_resume_refused` have `event` and no
`level`. Reports using `--json` keep text logs unless you select `--json-logs`.

- `run_completed` adds `discarded_by_source`, `sent_to_fallback`,
  `rows_split_or_combined` and `sources_cut_short`. Quarantined rows are
  part of the failed count. A pipeline that splits or combines rows reports
  results. Treat null counts as unavailable.
- Progress and resume use `rows_sent_to_fallback`. Resume also reports
  `rows_discarded_by_source` and `rows_quarantined`. For failures read
  `rows_not_completed_total`, `rows_not_completed_by_reason` and up to
  five examples in `rows_not_completed`. If the failure report itself
  cannot be read, expect exit 4. An interrupted command keeps exit 3.
- Monitor telemetry logs and `events_dropped`. An internal exporter failure
  ends export for that process and leaves the command's own result intact.
  `fail_on_total_exporter_failure` still applies to connection failures.

### Added

- To recover a lost launch response, send a fresh UUID as `execution_key`
  in the body of `POST /api/sessions/{id}/execute?state_id={revision}`
  on the first request. Retry with the same identity, session, revision
  and key after a lost response or 409 `execution_admission_busy`.
  On 428, review the indicated risk and resubmit the same revision and key
  with `fanout_ack_token` or `secret_ack_token` as requested. Once the run
  has been admitted, a retry returns 202 with the original run ID. Reusing
  the key for another revision returns 409 `execution_key_conflict`.
  A key without `state_id` returns 422 `execution_key_requires_state_id`.
- The Web run page shows final counts, discards by stage, recent errors
  and waits for the audit database. Reconnecting opens at the current state.
  Browser clients can read download, preview and diagnostic headers from
  origins allowed by the deployment.

### Changed and fixed

#### Sources and outputs

- CSV, JSON, Azure Blob and S3 outputs now follow `on_write_failure` when a
  row has an undeclared field without a custom header. CSV and JSON fallback
  outputs keep unmapped fields under their own names, adding `__fallback`
  when a configured header already uses that name.
- A JSON Lines fallback output with a fixed schema can now append more rows
  after writing a diverted row.
- Power Automate now follows `on_write_failure` for a write request larger than
  `max_request_body_bytes` without sending it, even after a restart.
- CSV and S3 CSV can reject a record with undecodable bytes and carry on
  at the next known boundary. Local JSON Lines and text sources read pipes
  and standard input. Azure Blob CSV recognises a lone carriage return
  outside quotes even in files with mixed line endings.
- With explicit UTF-16 or UTF-32 byte order, CSV, JSON, JSON Lines and text
  readers, blob expansion and Composer previews consume one matching
  leading mark. CSV keeps it when adding columns.
- CSV and JSON Lines append preserve byte order and leading marks, including
  UTF-8. JSON Lines accepts a mark alone. CSV skips blank lines before the
  header, supplies a missing final newline and names the output for
  incompatible headers or records.
  File lookup errors stop a write. Direct and diverted rows for one
  output share its file. CSV adds columns for diverted rows on the right.
- Database outputs insert rows with different sets of fields and leave
  omitted columns to their defaults. Unexpected fields can reject one row.
  PostgreSQL writes with psycopg2 can exceed 1,000 rows in one operation.
- Dataverse reads require a response body. A query stops and names the
  page if its response omits the `value` array. A read stops if Dataverse
  repeats an `@odata.nextLink` the client has already followed. Stopping
  a source during a throttle or rate limiter wait interrupts the run.
- Dataverse sends the first valid row for an alternate key in one write.
  Later duplicates in that write, invalid keys, missing mappings and bad
  lookups take `on_write_failure`. Later writes can update the record.
  Resume checks existing values before sending outstanding updates.
- `blob_json_expand` routes unrepresentable projections through `on_error`.
  A fixed `blob_csv_expand` schema can reject a document with undeclared
  columns. In select mode `file_inject` tells you to quote
  `on_miss: "null"` for a null result. Bare YAML null leaves the policy unset.

#### Execution and recovery

- Local outputs stage and check files over 1 GiB in chunks. Writers wait
  for busy file locks, warning after five seconds and every minute after
  that. They can retry unanswered lease renewals while the lease is valid.
- The `composer_operation.settled` log line of a failed Composer turn also names
  the HTTP status, and the error type if it is one of the public types.
- If a directory cannot be listed, the log names it and explains why the
  storage total is incomplete or temporary upload cleanup was skipped.
  Audit export and Web blob checks close files and directories on an
  initial identity check failure and report the original error.
- Web uses recorded sizes to check stored files during copying, replacement
  and deletion, reading up to one extra byte to detect a longer file.
- Each Web server process allows four simultaneous run output downloads
  per user. Further requests wait up to 60 seconds for a place, then
  return HTTP 429 if all four downloads are still running.
- Web authentication records and several HTTP error logs use the route
  template or, before routing, at most the first two path segments.
- SQLite uses indexes to number source and output operations and to find
  a row's tokens in MCP `list_tokens`, regardless of index creation order.
- Output writes checkpoint at most once, at the first row due. Sequence
  numbers still count rows and can have gaps. Landscape records the files
  a run uses and the references refused for each row and step.
- Resume finishes open writes before new work on the same output. It
  restores pending source rejections, nested group losses, consecutive
  aggregations and rows released by a row union. A split already recorded
  by a transform can be queued without repeating the transform. A fork
  can repeat its gate and earlier work in the same attempt.
- Gates after a coalesce can route to another step. Inner branches can
  reach their join without an intervening transform. Row unions observe
  their configured deadline. A failed nested group settles the enclosing
  member. Resume checks recorded lineage, group ownership and membership.
- When a joined worker leaves after a row error the leader can retry the
  row. Followers apply `max_expand_group_width` and the run's recorded
  payload decisions. `elspeth explain` and failure reports use the deciding
  attempt.
- In MCP `get_failure_context`, `failed_node_states` lists final failures
  per token and step. `transform_errors` and `validation_errors` still
  sample the run's error records.
- In MCP `get_llm_usage_report`, accept null `total_latency_ms` and
  `avg_latency_ms` when no latency was measured. Read `total_limiter_wait_ms`
  and `avg_limiter_wait_ms` separately. These too can be null.
- For payload store delays check `payload_ledger_phase_waits_total`,
  `payload_ledger_phase_retries_total` and
  `payload_ledger_phase_budget_exhausted_total`. The phases are `start`, `settle`,
  `check` and `confirmation`. The ordinary retry budget is 30 seconds.
  During a run, work and waits for a held lock do not use that budget.
- `run_recovery_list_refused` means Sessions could not list waiting runs.
  Web reports unknown statuses even on closed or `recovery_required` runs.
  One damaged run or Composer operation no longer holds up other sessions.
  For 409 `composer_operation_damaged` archive the affected session or
  arrange repair. A stopped recovery task logs `recovery_task_cancelled`
  and the server stops.
- Web leaves files it cannot reconcile after an interrupted upload or
  session deletion. Inspect the session named in `session_upload_leftover_kept`
  or `session_archive_leftover_kept`.

#### Calls and replay

- When a row URL or redirect needs a fingerprint, a missing key fails only
  that row in `web_scrape` or `blob_fetch`. The same applies to document URLs
  in `azure_document_intelligence` and `azure_content_understanding`.
- HTTP and LLM outcomes can differ for the same request. A reply can
  arrive and fail output validation. Check rejected attempts by call ID.
  A first-send header refusal records `request_sent=false` with
  `invalid_http_header_value` for HTTP or `InvalidHTTPHeaderValue` for LLM.
  For `HeaderRetryNotSent` earlier requests were sent. Check
  `prior_statuses` and `retry.request_sent`.
- Read each `redirect_hops` entry as a `request` followed by either
  `response` or `error`. A failed hop can end the chain without a response.
- An image response that cannot be checked for recording is refused.
  Check the provider's response format before retrying. Textract reports
  an unencodable service code as `unknown` and does not retry it.
- HTTP clients check all gzip members. Blob fetch requires a status that
  permits a body. Ambiguous redirects and multiple operation locations
  fail the row. Request records preserve query spelling. Web scrape
  records `stop`, `link_evidence` and, on failure, delivered pages in
  `reason.response.pagination_pages`.
- Have Power Automate flows return UTF-8 JSON with
  `Content-Type: application/json`. If the response declares a charset,
  it must name UTF-8.
- Azure AI Search reports `key_count` for a skipped result without an ID.
  It can report `id_status` in place of the ID. The encoded ID limit is
  256 bytes. Dataverse can use a final page with an unencodable paging
  cookie, but its response is unavailable for verification.
- Replay and verification follow the attempts that decided a row, including
  repeated LLM requests, recorded retry and polling limits, pagination
  deadlines and template timeouts. Replay can repeat recorded failures
  before sending, during a redirect or while reading a response body.

#### Composer

- A proposal shows changed settings, routes and triggers. Removing a term
  from a prompt closes its card. An outstanding decision can follow a
  replacement step of the same kind.
- Composer saves edits that only reorder sources or merge branches.
  Draft comparisons show these changes and distinguish `1` from `true`.
- Messages, edits and file requests keep indentation and trailing blank lines.
- Narrative results flag partial or unavailable previews and keep readable summaries.
- The results preview recognises JSON Lines summaries in a `.json` file.
- For run explanations, Composer summarises successful steps and sends the
  model only the length and line count of each discard error message.
- Chat counts the review cards on the page without referring to their position.
- Review cards and headings name authors only when known, leaving mixed file
  and inline prompts unattributed. Forks reopen term reviews on file prompts.
  Optional prompt shield advice names fields to check or the step changing them.
- Composer checks definitions before review and refuses text edits that
  unchanged prompt parts would overwrite. Saving a prompt file keeps the
  previous validation result and marks the edit for a fresh check.
- YAML export lists file options by source, step and output. Import restores
  list positions and shows unnamed missing files alongside prompts.
  It flags a damaged options list in a file comment and asks which prompts
  to supply.
- After an incomplete import, **Import YAML** names the step and query
  missing a prompt. **Checks** and chat show them even after a reload.
  A saved import that needs only review shows a review notice.
- Before you delete a file, the **Files** panel names up to three pipeline
  steps that use it and counts any others.
- When an attachment exceeds the read limit, `get_blob_content` and
  `read_attachment` report its recorded size in bytes.
- Composer keeps files named by pending changes. It edits text files only.
  When rebinding a source to the same plugin, omit `options` to keep the
  configured settings. The file binding, reviews and settings derived from
  the previous file follow the new file. Supplying `options` replaces the
  configured set. A mismatch with the new file can return
  `source_options_file_mismatch`. Specify `format: jsonl` for JSON Lines
  when the filename suggests a JSON document. If you attach a file to an
  unknown query, Composer lists the choices and leaves the step unchanged.
- Preview reads `text` sources line by line even for CSV or JSON files.
  Links in text need no fetch step. A partial character at the sample boundary
  no longer implies binary data. JSON can reuse a rejected record's mapped name.
- CSV preview reads IDNA, recognises a quoted first header after a byte
  order mark and skips duplicate checks on partial headers. It reports
  when the sample is too short to decode the header. Composer blocks a
  CSV delimiter supplied by a file. Write the character in the source options.
- With an observed CSV schema, preview checks the selected arm of a
  constant conditional and reports gate results without a matching route.
  Gate errors and type mismatches at batch steps, transforms or outputs
  block execution only when no row can get through. Exceeding 256 field
  declarations alone never blocks a run. Preview reports incomplete checks
  and counts omitted type findings.
- When the CSV type check reaches its work limit, `preview_pipeline`
  returns `source_inspection_warning` with severity `info`. The evidence
  locator retains `max_declared_input_type_checks` and drops
  `max_declared_input_type_diagnostics`.
- Composer reports duplicate names and unknown endpoints together.
  A change from another tab can return 409 `stale_compose_state`.
  Reload before resubmitting.
- For `runtime_plugin_placement_invalid` check the step kind, trigger and
  output mode. For `runtime_plugin_instantiation_failed` check the step
  options, stored values and deployment settings.
- A daily token limit counts the usage providers report. A model call
  without usage figures, for example after a 429 or 500, no longer blocks
  the user's later calls for the rest of the UTC day. It is still recorded
  as unknown. Calls already open can take the total over the limit, and a
  provider that never reports usage is not limited. The usage view for
  administrators still shows such a day as unknown.
- Composer keeps the finished answer when an earlier model call in the same
  turn was refused with 429 or 413, or with 400 and a machine-readable size
  code. After a lost connection, a time-out or a size refusal in words only,
  the cost stays unknown and the answer can still be withheld.
- A temporary server outage offers a sign-in retry. Switching chats opens
  the latest message.
- Composer MCP allows 30 seconds for startup and two seconds for normal
  exit. Alert on `session_damaged` even when the server stays up. A null
  `session_id` identifies unsaved work. Before reporting success MCP records
  calls in the named session's history or the sessionless file. If it cannot
  confirm the deletion record after deleting a session, the error says so.
  If releasing the lock fails after deletion, Composer MCP reports the
  completed deletion and logs a warning.

### Known limits

- A recovered output refusal can show `effect-diversion:<hash>` instead
  of the original reason. Check the output and the row's audit record.
- A Web run can show **running** while it waits for a store, credential,
  active account or decision about an external write. Check the
  [recovery log messages](#stopping-and-recovering-runs) before cancelling.
- A provider may charge for calls still open at interruption. Check
  provider usage before repeating the work.
- If an interrupted row changed route between adjacent batches, collectors
  or joins, replay and verification can stop with exit 4. Check for
  unmatched source calls.
- Parts split from one row can reach the next step in a different order
  each time, even with one worker. Batches closed by `count` or a
  `batch_count` condition can then group different parts, and a `first`
  join can pick another branch. The run still ends as completed, and
  replay or verification can report the difference. Let such batches
  close at the end of the source if their groups matter.
- A replay can stop when an exact response header cannot be reproduced,
  including a next-page link with an opaque cursor. Keep the original
  evidence and capture a new run if needed.
- If a shared file was late for only some rows split from one input,
  replay can repeat the error for all of them at the same step and exit 4.
  Start a new run once the file is visible.
- Replay or verification can stop if a step creates a file reference
  that a later step reads and the original run lacks evidence for it.
  Use `field_mapper` to copy an existing reference and run again.
- A guarded chat can stay blocked while its history includes a message
  over 10,000 characters or its pipeline contains a large text. Start a
  new chat with shorter messages and keep long prompts in files.
- The model cannot restore a parked draft when its step or source
  settings or open questions differ. Open **Composition history** and
  choose **Revert** yourself.
- The Web server keeps some memory for each plugin setting that a
  Composer check refuses, until it restarts. Pipeline rows are not
  affected. Restart the server if its memory keeps growing.
- A CSV upload can fail readiness if the default separator hides required
  columns and the source discards invalid rows. Set `delimiter` on the
  source and validate again.
- If readiness finds that a source with `on_validation_failure: discard`
  would lose every row, it blocks the pipeline only when it can show that
  no source can deliver a row. Correct the header or schema, or send
  rejected rows to a named output for inspection.
- An outage of a model service can cost rows or end a resume.
  An Azure connection error the client cannot classify can fail a
  row without a retry. The same can happen when the gateway returns
  502 or 503 without its own error format. Resume checks model steps
  before processing rows. A non-retryable error or exhausted retries
  can stop resume. Send failed rows to a named output and resume
  again once the service answers.

### Dependencies and tools

- The application pins `h11==0.16.0`. The release build links lxml against
  Debian's XML libraries. The application and gateway locks use filelock
  4.3.3. The frontend uses Vite 6.4.6 for development.
- For Composer evaluations use the [planner checks](evals/composer-battery/README.md)
  and the [live acceptance runner](scripts/composer_acceptance/README.md).
  Replace old live battery and parity commands.
- Use `elspeth-lints check --rules` with an explicit selection. Remove
  `--rule-set`. Give `check-contracts` either `--census-base REF` or
  `--no-census-base`. The full-suite gate needs `origin/main` for the
  contracts stage and a virtual environment built by CI's uv version
  (0.13.8).
- `scripts/worktree-cleanup.sh` requires an explicit `--branch` or `--path`
  filter for branch deletion. It keeps protected branches and supports
  `--link-node-modules` when lock files match.
- Release branch pushes no longer start CI directly. Mark the release pull
  request into main ready for review or apply `ci:run-release`. A successful
  full run records `release-qualified` on the tested commit.
- PostgreSQL CI runs four shards, up to three at a time. Rerunning
  failed jobs keeps the successful shards from the same run and commit.

### Publication and acceptance

Automatic image publication from main remains on hold. Tagging and publication
follow required checks and the protected merge. Operator signing, live
provider acceptance and deployment remain separate.

## 0.8.20 - 2026-12-01

The Web Composer's per-row input cost estimate on LLM nodes, added in
0.8.19, is removed, and the `/validate` response no longer carries
`known_costs`. Validating a pipeline with inline LLM prompts is served from
the validation cache again, and the first validate in a process no longer
loads tokenizer files. Web server recovery honours a user's cancel, a stop
ends a run `interrupted` only when it kept the run from recorded work, a
stopped resume writes the rows it had already decided, and a merge fired by a
lost branch reaches its sink. The session epoch stays at 79
and the Landscape epoch at 51, so 0.8.19 session and Landscape stores open
unchanged. Resuming a run across a release is not supported, so finish or
abandon interrupted runs before upgrading; see the upgrade notes. The dated
entry does not establish qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.19 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.18 or earlier: apply the 0.8.19 and 0.8.18 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported. After this upgrade every interrupted web
  run is refused, and so is a CLI run with an LLM step (this release changes
  the LLM transform's source again) or with a config gate, coalesce, queue or
  row union (these record the ELSPETH version).
- **Run `elspeth join` followers on the same release as their leader.** A
  CLI settings file with `llm_profiles` now resolves to a different settings
  hash, so a follower on an earlier release is refused with `join_refused`.
- **Breaking: the `/validate` response no longer carries `known_costs`.** A
  client that reads the field must stop. There is no compatibility response.
- **`tiktoken` is no longer a direct requirement.** The `llm`, `webui` and
  `all` extras no longer declare it. It stays installed as a LiteLLM
  dependency, and no locked version changes.
- **A run fails with `AuditIntegrityError` when the recorded losses of an
  aggregation group that has no verdict yet contradict the group's record.**
  This applies to losses recorded at an aggregation (collector) group: when
  such a loss names a group that has no group record, or the group has more
  lost members than members. It is checked when a resume decides what work is
  left and restores its aggregation groups, and when a stop decides whether a
  run still owes work.

### Removed

- Web Composer: the graph view's node card for an LLM node no longer shows
  the known uncached input cost per row, and the `/validate` response no
  longer carries `known_costs`.

### Changed

- Web Composer: validating a pipeline whose LLM prompts are written inline is
  served from the validation cache again, so a change to the pipeline no
  longer runs one more full validation than needed. Secret references and
  prompt-file bindings still skip the cache.
- The first validate in each web server process no longer loads tokenizer
  files, which took about 0.2 s.

### Fixed

- An operator LLM profile can set `pool_size` to bound concurrent provider
  calls for each profile-bound LLM transform; ordered queries remain sequential.
  Concurrency applies to the queries within one row. On the web, a pooled
  multi-query transform keeps the one-hour capacity-retry budget instead of
  the 30-second bound for sequential ones.
- Web server recovery honours a user's cancel. When recovery resumes a web
  run that is pending or running and already carries a cancel, the run ends
  cancelled by the user instead of being held for recovery. This includes a
  cancel that arrives while recovery is still deciding. Recovery refuses to
  resume a run that has already ended.
- A `best_effort` coalesce that writes directly to a sink no longer fails the
  run when the merge is fired by the loss of its last branch: the merged row
  reaches the sink, as it does when an arriving branch fires the merge. Such
  a run could not be resumed either.
- A stop ends a run `interrupted` only when the run recorded work the stop
  kept it from doing. A stop that comes after all work is done ends the run
  with the status its work produced. A run whose interrupted status cannot
  be established ends `failed`, a status a resume accepts; it never ends
  `completed`.
- A resume that is stopped after its preflights writes the rows that were
  already decided and waiting for a sink before the stop, and starts no
  further work. The next resume writes everything else, and each row is
  written exactly once across the resumes. A stop that is already set when
  the resume starts writes nothing.
- A group loss that the run applied in memory is recorded as adopted in the
  same commit as the work that caused it, and a resume reads it from the
  record instead of replaying it. No column or name changes.
- `rows_coalesced` includes merges fired by a timeout or end of input at a
  terminal coalesce.
- On SQLite, the web sessions database clock keeps millisecond precision.
  LLM call times in the audit trail were anchored to a whole-second clock
  and could be recorded up to one second early. PostgreSQL is unchanged.

### Known issues

- A `require_all` coalesce that writes straight to a sink, and is not itself
  inside another fork's branch, ends its run as failed instead of completed
  with failures when one branch's row error is routed to a sink; the failed
  row is still written to that sink and nothing is merged. Workaround
  (measured): route that branch's row errors to discard instead; the failed
  row is then not written anywhere. Inside another fork's branch the same
  case ends completed with failures. (Present since at least 0.8.16; fix
  planned for 0.8.21.)
- A web run whose run record ends at the moment a resume is deciding about
  it can be left marked as needing recovery, although its run record shows
  it ended; recovery does not settle it. (Present before this release.)

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.20 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.19 - 2026-11-30

Web server recovery that settles stuck runs with a reason, a known per-row
input cost on LLM nodes, prompt-guard checks that carry the check's prompt in
every call, exact reading of large numbers in stored canonical JSON, accurate
sink-effect and collector audit records, and engine and web fixes for queued,
failed and interrupted runs. The session epoch stays at 79 and the Landscape
epoch at 51, so 0.8.18 session and Landscape stores open unchanged. Resuming a
run across a release is not supported, so finish or abandon interrupted runs
before upgrading; see the upgrade notes. The dated entry does not establish
qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.18 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.17 or earlier: apply the 0.8.18 and 0.8.17 upgrade
  notes first.**
- **Finish or abandon interrupted runs before upgrading.** Resuming a run
  across a release is not supported. After this upgrade every interrupted web
  run is refused, and so is a CLI run with an LLM step (this release changes
  the LLM transform's source) or with a config gate, coalesce, queue or row
  union (these record the ELSPETH version).
- **Runs stopped by the system now end `cancelled` with a reason.** A run that
  web server recovery settles ends with status `cancelled`, cancellation
  source `reconciler` and `settlement: stopped_by_system`, with the reason in
  `error`. Before, such a run stayed `running` and held its session until the
  user cancelled it, or was cancelled without a message. Anything that reads
  `cancelled` as a user's decision should check `cancellation_source` or
  `settlement`.
- **Runs already marked as needing recovery before the upgrade are not
  settled automatically.** They stay held until the user cancels them, which
  now frees the session in the same pass. The fix settles runs that get stuck
  after the upgrade.
- **A run interrupted while reading its input is settled even if its owner
  can no longer start runs.** If the owner was disabled (or otherwise refused
  at run start) before recovery, the run ends `cancelled` with the
  interrupted-read message and its output files are kept as found. Before, it
  ended `failed` as a refused run start, with its outputs marked failed, or
  stayed held for recovery when workflow governance is on.
- **A run that fails while it is being abandoned stays failed.** If a run
  fails at the same moment it is being abandoned, it now stays failed instead
  of being marked as interrupted; `elspeth abandon` reports that the run is no
  longer running.
- **Some interrupted runs are still cancelled without a message:** a run that
  was shut down cleanly with all its input read (on the same or a changed
  build), a run abandoned with `elspeth abandon`, and a run whose settlement
  is interrupted by a second failure before it commits.
- **Changed:** prompt-guard audit records are version 3: the version 2 fields
  plus `calls_planned`, `calls_sent`, `calls_reused`, `calls_retried`,
  `window_units` and `window_characters`. Stored records are not rewritten.
- **Changed:** a custom `PromptGuardClient` subclass must implement
  `plan_calls`, `inspect_call` and `request_context`; a subclass missing any
  of them fails when it is created. A malformed composer prompt-guard setting
  now names the Azure settings type in its error message; configuration keys
  are unchanged.
- **Changed:** when a run fails, `elspeth run` takes its outcome and routing
  counts from the audit trail recorded after the run was marked failed. If
  that summary cannot be read, the counts are reported as unknown, never as 0,
  and JSON `run_completed` events carry `outcome_counts_known`.
- **Changed:** new refused-result `response_lost` rows carry two extra keys in
  their evidence, `cause` and `refusal_type`; an external tool that parses
  that JSON strictly must accept them. Existing `response_lost` rows and their
  hashes are unchanged, and no attempt state changes.
- **Changed:** the database sink builds its result inside its write
  transaction, so a write whose result exceeds the evidence bound now fails
  and rolls back, where it previously committed rows the run could not then
  record.
- **Changed:** the TUI node detail, web run diagnostics and MCP
  `get_node_states`/`get_errors` now show a stored very large number (2**53 or
  more) in float notation, for example 1.152921504606847e+18, instead of
  integer digits.
- **Changed:** call verification refuses a recorded difference holding a
  number too large for a double (for example 1e999) when it is recorded, with
  the same error as before, instead of later. A stored verification row whose
  integer exceeds the decoder's digit limit is now reported as an
  audit-integrity error.
- **Changed:** CSV audit-export bundles that hold a very large number (2**53
  or more) now verify. A bundle frame holding a large integer that is not a
  double's canonical spelling is refused with "verified data chunk contains
  invalid JSON" (previously "verified data records must be exact canonical
  JSON objects"); the error type is unchanged.
- **Changed:** MCP `list_collisions` fingerprints a legacy collision value
  holding a very large number canonically. No release since 0.8.16 writes
  such rows.
- **Changed:** the package now declares `click`, `rich` and `soupsieve` as
  direct dependencies, and the `webui` extra declares `starlette`. The `llm`,
  `webui` and `all` extras declare `tiktoken`, which the LLM node's offline
  token counts import directly. No locked version changes. An unlocked install no longer depends on other packages to
  bring them in; before, a newer `typer` could leave `elspeth` unable to
  import its replay and verify commands.
- **Changed:** rows sent to `azure_content_understanding` whose result has
  `contents: null` or an invalid content `kind` go to the transform's
  `on_error` as `malformed_response` and are not retried. They were successful
  rows with empty markdown or a page count of zero. Results with
  `markdown: null` are unchanged (empty markdown).
- **Changed:** in the Web Composer, validating a pipeline whose LLM prompts
  are written inline, not held in prompt files, is not served from the
  validation cache, so each change to the pipeline runs one more full
  validation than before. On the test host that adds about 1.4 s per change
  for a pipeline of 25 LLM nodes with 3 queries each, and about 0.16 s for 4
  LLM nodes with 2 queries each. Pipelines whose prompts are held in prompt
  files are not affected.
- **Changed:** the first validate in each web server process loads the
  bundled tokenizer files once. On the test host that first validate took
  about 0.8 s longer than before.

### Added

- Web Composer: the graph view's node card for an LLM node shows the known
  uncached input cost per row. It counts each call's static prompt text with
  the tokenizer files bundled with LiteLLM and prices each call. It is a
  display, never a run total, budget or exact charge: when a prompt injects
  row data the figure is a floor ("At least"), and a model with no catalogue
  price shows the figure as unavailable. The figures never reach the planner.
- Web API: run responses (`RunResponse`, `RunStatusResponse`) have a new
  optional `settlement` field. The value `stopped_by_system` means recovery
  ended the run, and `error` gives the reason. The web UI shows that reason in
  the run outcome notice and the run history. The field is absent (`null`) for
  every other run.

### Changed

- Web Composer prompt guard: every call in a check carries the check's
  prompt, and already-allowed text of the same request is checked again with
  it, within a bounded window. A transport error, HTTP 429 or HTTP 5xx gets one
  retry inside the check deadline. Prompt-guard adapters now plan and run their
  own calls; the Azure adapter keeps its limits, request bytes, headers and
  decisions.
- Pricing: a model name is not looked up when the pricing library would sign
  in to the provider or query the provider's server to price it. Its node
  shows token counts with no price, and runtime cost recovery reports the cost
  as unavailable. A name the library signs in for is also never resolved for
  a routing question. Catalogued Ollama and Lemonade names, which previously
  showed $0.00, now show token counts with no price.

### Fixed

- Web server recovery: a run left stuck after its process was killed, or after
  the server was upgraded while it ran, is now settled by the next recovery
  pass instead of staying `running` and holding its session. The run ends
  `cancelled` with a message saying why, and the session can start its next
  run without the user cancelling it first.
- Web server recovery: a run stopped while it was still reading its input now
  ends `cancelled` with "This run was interrupted while reading its input; run
  it again." instead of being cancelled without a message.
- Web server recovery: a run that cannot continue because ELSPETH was updated
  while it was in progress ends `cancelled` with "ELSPETH was updated while
  this run was in progress, and the run cannot continue on the new version;
  run it again.", and a run whose runtime environment changed ends with "The
  runtime environment changed while this run was in progress, and the run
  cannot continue; run it again."
- Web server: cancelling a run that is held for recovery now ends it in the
  same recovery pass and frees the session. A user cancel made while recovery
  is settling the same run takes precedence over the settlement.
- Web server recovery: a cancelled run whose closing steps did not finish
  because of a crash, including one left that way by an earlier release, is
  closed by the next recovery pass.
- Web server recovery: a completed run whose final event cannot be recorded
  consistently is no longer retried on every pass. After 15 minutes it is
  marked for operator attention and an error is logged; its outcome stays
  `completed` and it does not block the session.
- Web server recovery: a refused run start whose run is taken over or revived
  by another process at the same moment is left for the next recovery pass,
  instead of being marked as needing recovery for a compatibility mismatch.
- Web server recovery: one run's failure no longer ends a recovery pass. The
  pass visits every run, logs each failure with its run id, and then raises
  the first failure that retrying cannot fix (anything other than a transient
  database or worker-admission error), or the first failure if every one is
  transient. At startup, every run is tried before the server refuses to
  start.
- `elspeth abandon` no longer marks a run interrupted when the run failed or
  completed after the command checked it; the command now refuses that run,
  and its own outcome stands.
- Web: a run waiting for the execution worker shows "Queued — waiting to
  start" instead of "Running", and Execute stays disabled while it waits,
  including after the page is reloaded.
- Web server: background owner loops (the archive sweep, the composer worker,
  the loss watcher and the instance heartbeat) treat a refused worker-pool
  admission as a bounded, retried failure instead of stopping.
- Web Composer prompt guard: a check whose calls end without a decision is
  recorded as unavailable (`service_error`), the request is refused, and no
  text is admitted for reuse.
- A failed run no longer reports every processed row as succeeded when its
  output was refused or rolled back.
- Engine: a collector flush that quarantined some members now completes the
  run with failures (CLI "Run PARTIAL", exit 1) instead of failing the run's
  end-of-run counter check.
- Engine: a collector flush records the plugin's success reason and context in
  the audit trail before any rows are released. A reason or context the audit
  trail cannot record fails the flush like a plugin exception, and the group's
  members stay held for the next attempt.
- Resume: a run whose process died after a collector arrival was adopted but
  before its hold opened now resumes; it was refused with "No entry in
  state_ids". An arrival whose group had already adopted a member loss is
  still refused at resume, and so is a row that a nested collector released
  into the collector around it.
- Sink effects: when a sink's write has happened but the result it returned
  cannot be recorded, the attempt is now recorded as `response_lost`, with the
  cause `result_refused` and the refusing error's type name (from a closed
  set, never the message), so the next resume reconciles it. A lost answer
  still records exactly the bytes it did before.
- Sink effects: a sink's commit or reconcile result is checked against the
  audit record's evidence rules (the 64 KiB bound and the credential-material
  scan) when it is built, so a result that builds can always be recorded.
  Other sinks than the database sink refuse at the same point as before, with
  a clearer message.
- Audit records holding an integral number of 2**53 or more now read back
  exactly as written (the returned-attempt record, member lineage, the signed
  audit-export manifest check and the final-manifest verifier, which also
  checks its input is canonical).
- Reading canonical JSON refuses an integer literal beyond the safe range
  unless it is exactly a double's canonical form, instead of rounding it.
  ELSPETH never writes such a literal, so only altered or corrupted records
  are affected.
- Web Composer planner: a tool schema holding an integral number of 2**53 or
  more no longer stops the request. No shipped tool has one.
- `web_scrape`: a CSS selector that the selector library parses but cannot
  match, such as a pseudo-element (`p::before`) or an at-rule (`@page`), is
  refused as an unsupported CSS selector when the configuration is validated.
  Web validation now reports it as a failed plugin check instead of failing
  with a server error.
- Azure Content Understanding: a completed analysis whose `contents` is null,
  or whose content item has a missing, null, non-string or unknown `kind`
  (only `document` and `audioVisual`, exact case), fails the row as
  `malformed_response` instead of producing a successful row with empty output
  or a page count of zero. The error names the type or a fixed reason, never
  the returned value.
- Web Composer: an approval request that fails pipeline validation now
  returns the same 422 response as the execute route, including its `kind`
  field.
- Web Composer: when a provider rejects a request as too large but its client
  library reports a rate limit or bad request, the recorded provider status is
  now the provider's 413.
- Release publishing: the image smoke test no longer fails when the image user
  and the CI runner are different users, so a tag publish can complete.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.19 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.18 - 2026-11-26

Canonical form v2 for new runs, worker coordination and recovery fixes in the
engine and the web server, a credential check on prompt files and each model
message, Web Composer request-size and validation fixes, a release image whose
web server starts, and the removal of the Chroma plugins. The session
epoch stays at 79 and the Landscape epoch at 51, so 0.8.17 session and
Landscape stores open unchanged. Runs started under 0.8.17 cannot be
continued after the upgrade; see the upgrade notes. The dated entry does not
establish qualification, a published tag or an image.

### Upgrade notes

- **No schema epoch change.** The session epoch stays at 79 and the Landscape
  epoch at 51, and no table, column or CHECK changes, so 0.8.17 session and
  Landscape stores open unchanged. This authorizes no migration, reset,
  restamping or downgrade.
- **Upgrading from 0.8.16 or earlier: apply the 0.8.17 and 0.8.16 upgrade
  notes first.**
- **Breaking: Chroma support is removed.** The `chroma_sink` sink, the
  `rag_retrieval` transform (whose only retrieval provider was Chroma) and the
  Chroma collection readiness probe are gone, with the `chromadb` dependency.
  A pipeline, saved Composer session or web run that names `chroma_sink` or
  `rag_retrieval` is refused because the plugin is not registered, and
  pipeline settings with a non-empty `collection_probes` list are refused at
  load. Remove those nodes and the `collection_probes` entries before
  upgrading. Retrieval from Azure AI Search (`azure_ai_search`) is unaffected.
  Existing Chroma collections are not touched; read or export them with your
  own Chroma tooling. Audit records of earlier runs that used these plugins
  stay readable with `elspeth explain`.
- **Web file uploads now accept files up to 50 MiB by default.** The default
  `max_upload_bytes` (`ELSPETH_WEB__MAX_UPLOAD_BYTES`) moves from 104857600
  to 52428800 bytes. No deployment loses capacity: every request body was
  already refused above 10 MiB before it reached the upload route, so 10 MiB
  was the effective limit whatever the setting said. A deployment that sets
  `max_upload_bytes` now gets that limit for file uploads. A reverse proxy in
  front of the server must also allow bodies of that size; the bundled nginx
  configuration allows 100 MiB.
- **Finish runs before upgrading (canonical form v2).** New runs record the
  canonical version `sha256-rfc8785-v2`: byte values are hashed as base64 text
  and mappings that use reserved keys are no longer wrapped. A run recorded
  under an earlier canonical version cannot be continued:
  - `elspeth resume` exits 1 with the `not_resumable` event and the reason
    `canonical_version_changed`.
  - `elspeth join` on such a run exits 1 with `join_refused`, naming the
    version change.
  - A replay or verify run whose source run has an earlier canonical version
    is refused as an audit-integrity error (exit 4).
  - `elspeth explain` still reads earlier runs, checks stored payloads against
    their recorded SHA-256 and keeps their recorded hashes. Export keeps each
    run's recorded canonical version.

  Let CLI runs finish before upgrading, or run them again afterwards.
- **Finish interrupted web runs before upgrading.** This release changes the
  application code a web run is bound to, so a web run admitted under 0.8.17
  is refused on resume as `IMPLEMENTATION_CHANGED` (implementation drift).
- **Sessions database: up to 12 connections per application process.** Each
  web process now has a second session-database pool of 2 connections, with
  no overflow, for lease renewal and release and the membership heartbeat.
  The main pool is unchanged (5 plus 5 overflow). On PostgreSQL, size
  `max_connections` for 12 per process across all replicas, plus Landscape,
  Jobs, probes and operator connections. These pools have no sizing setting.
  In-memory SQLite shares one engine and needs no action.
- **Changed:** when processing a row raises an audit-integrity or framework
  (Tier-1) error and the worker's claim lease, run membership or run
  leadership is found lost while that error propagates, or the membership
  fence refuses the failure bookkeeping for that row, `elspeth run`,
  `elspeth resume` and `elspeth join` exit 4 and print that error's
  traceback, with the coordination loss noted on it. No disposition is
  written for the abandoned claim.
- **Changed:** `elspeth join` refuses with `join_not_ready` (exit 1) while the
  run's graph registration is incomplete; retry once the leader has
  registered the graph. Before and after admission, join now checks the run's
  whole graph: its nodes, edges and plugin identities.
- **Changed:** the composer's credential check uses detector version 2. It is
  best effort: it matches known credential patterns. It checks each message
  sent to the model individually and checks prompt-file text before it is
  saved, as well as text entered into the pipeline. A prompt-file save
  containing credential-shaped text is refused with 422
  `credential_material_rejected`. A refusal says whether the text came from
  the model's output or from the user's or session's own content, and keeps
  the tool results and changes made earlier in the turn. Stored detector
  evidence written by this release records version `"2"`.
- **Changed:** a credential-refused composer MCP tool call is recorded as
  `ARG_ERROR` with category `credential_material` and a fixed refusal message.
  Its failed-argument evidence keeps a redaction marker, the exception class
  and the field count, and leaves out argument names and values. MCP sidecars
  written before this release are not rewritten.
- **Changed:** accepting a pipeline proposal that binds a prompt file over the
  inline limit answers 413 with `error_code` `prompt_file_too_large`, naming
  the node and the limit, and keeps the proposal pending. It used to answer
  500.
- **Changed:** a model call that a fence refuses its ordinary `calls` row (a
  lost item claim, membership or leadership) is recorded in the fence-refusal
  event's `context.refused_call`, with its identity, hashes, status, token
  usage and latency. Audit consumers that count attempted calls should read
  these refusal events as well as `calls`.
- **Changed:** the Composer's context-budget policy is now
  `composer.context-budget.v5`. Earlier turns already left out of an existing
  session stay out until the request is below 60% of the limit at the new
  rate. A model or tool dialect with no successful call yet is priced at 3.0
  bytes per token. `authored_refuted` now means the rate used differs from the
  fallback rate. Advisor review records may carry up to 3 `provider_attempts`
  (one size resend). With the byte maximum derived from the token limit (next
  entry), a token limit below 122,880 gives a byte maximum below the former
  fixed 983,040 bytes (960 KiB).
- **Changed:** `elspeth join` exits 0 when the leader finishes the run while
  the follower is still working. Before this release it could exit 4, or exit
  2 with "The run is incomplete", although the run had finished. Exit 2 now
  means there is no live leader while the run is still running. A follower
  that loses its run membership while the run is still running now exits 3,
  the eviction code in the exit-code table, where it previously exited 4. A
  script that read exit 4 from `elspeth join` as an eviction should check for 3.
- **Changed:** when `elspeth join` departs cleanly it names the run status it
  read: `run ended with status failed`, for example, where it always said
  `run completed`. The JSON `departed` event gains a `run_status` field; its
  existing field names are kept, and its `message` text changes as described.
  Exit 0 still means only that the follower departed cleanly, for any terminal
  status, so a script that needs the run's outcome should read `run_status`.
- **Changed (design change):** a pipeline that previously passed composer
  validation with only a "Contract check skipped" warning, but then failed
  when the run started, now fails composer validation. No pipeline that could
  run before is refused. Only pipelines the runtime was already refusing at
  run start are now refused earlier, at validation.
- **Changed:** when `ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES` is not
  set, the Composer's request byte maximum is now derived from
  `ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` (8 bytes per token:
  1,600,000 bytes for a 200,000-token limit) instead of the fixed 983,040.
  An explicit value is used as set. If a proxy in front of your model gateway
  limits request bodies (nginx's default is 1 MiB), set the byte maximum
  below that limit.
- **Changed:** a request that a provider or proxy refuses with HTTP 413 is
  now a size rejection: it is sent once more with earlier turns left out and
  is never resent unchanged. This includes a 413 that the client library
  reports under another status: a 429 rate limit on the OpenAI route, or a
  400 on the direct Anthropic route. A 429 or 400 without an underlying 413
  is handled as before.
- **Changed:** a request a provider or proxy refuses as too large is now
  reported as too large, without a Retry button; an administrator can raise
  that limit.
- **Changed:** the Composer's context budget now prices a request at the
  bytes per token measured on the newest successful call to the same model
  and tool dialect (a call earlier in the same turn first, otherwise the
  session's stored calls), less a 10% margin, and at 3.0 when there is no
  such call. Before, it used 3.0. In both, the rate is lowered to the density
  the provider counted on an earlier call in the same turn, when that is
  lower. A recognised size
  rejection (over the context limit, or HTTP 413) is now resent once with
  earlier turns left out for planner, optional reply, advisor review and
  last-composition requests too, not only the compose loop. If the resend is
  rejected again, a compose-loop or planner turn is refused as too large,
  the reply is reported unavailable as before, and the review is recorded as
  a rejected request.
- **Added:** each Composer call's audit record now says what recognised a
  size rejection: a structured code, the HTTP status, the client library's
  context-window exception (which it can assign from the provider's message)
  or a fixed provider wording. Each context-budget record names the call it
  was made for (compose loop, reply, planner or escape hatch) and where the
  bytes-per-token density it was priced at came from. Advisor review calls
  have no context-budget record, so they carry neither. Records written
  before this release carry none of these fields; their absence means
  unknown.
- **Changed:** when a provider call fails, the composer's main loop and planner
  decide whether a retry's wait plus 5 s still fits before the deadline (the
  request's, or the planner's own time limit when that is earlier), and retry
  only if it does. This also applies to the failures they already retried,
  including a provider 503 and LiteLLM's general API error (see the 429 entry
  under Fixed). Below, "a 503" means any of these. When the retry does not
  fit, the main loop reports the provider failure at once. The planner, after a
  503 whose retry does not fit, waits until the deadline and reports a time-out
  instead of making one last call; after a 429 whose retry does not fit, it
  reports the provider failure at once. When the failed call used the last call
  the budget allows and another attempt remains, the planner reports a
  call-budget refusal at once, after a 503 or after a 429 whose retry would
  fit. On an escape-hatch turn, the planner reports the hatch's original
  exhaustion in place of the provider failure or the call-budget refusal, as
  it did before this release; the time-out still stands. The completion review
  keeps its existing immediate retry and does not retry a 429.
- **Do not enable a composer token quota yet.** With one configured, a failed
  provider call's usage is recorded as unknown, and that refuses the user's
  later model calls ("Token accounting is unavailable") until usage is
  reconciled. A retry after a transient failure is refused the same way. Since
  a 429 is now retried, a rate-limited turn with a quota configured waits for
  the retry delay, up to 30 s, before that refusal; before this release the 429
  was reported at once.

### Removed

- The `chroma_sink` sink, the `rag_retrieval` transform and the Chroma
  collection readiness probe, with the `chromadb` package and the fifteen
  packages only it required. `chromadb` carries a critical vulnerability with
  no fixed release (CVE-2026-45829) and three more, so the release image
  failed its vulnerability scan. `collection_probes` stays in the settings
  model and must be empty; no probe provider ships.
- The `chroma_rag`, `chroma_rag_indexed` and `chroma_rag_qa` examples and
  their examples-gate cases.
- The `chromadb` entries in `.trivyignore.yaml` and the matching pip-audit
  `--ignore-vuln` entries. The dependency audit now takes no exceptions. The
  main image scans take only the two base-image OpenSSL exceptions described
  under Publication and acceptance.

### Fixed

- Web file uploads honour `max_upload_bytes`. The request-body guard that runs
  before routing refused every body over 10 MiB, so a file between 10 MiB and
  the configured upload limit was refused with "Request body too large (max
  10 MB)" before the upload route could check it. Multipart file uploads
  (`POST /api/sessions/{id}/blobs`) now take a ceiling of `max_upload_bytes`
  plus 1 MiB for the multipart envelope, and their read deadline scales with
  that ceiling at the same minimum transfer rate. At most four request bodies
  over 10 MiB are read at once; another is refused with 503 and a
  `Retry-After` header, and the browser asks the user to try again. Every
  other request, including inline blob creation, keeps the 10 MiB ceiling
  and 30 second deadline. Image and PDF uploads keep their 5 MiB ceiling.

- The release container image can start the web server again. Since 0.8.14,
  `elspeth web` in the published image stopped with `AttributeError: module
  'os' has no attribute 'pidfd_open'`, because the CPython 3.14.5 build that
  the pinned uv 0.11.15 installs lacks `os.pidfd_open` and
  `signal.pidfd_send_signal`, which the web process watchdog needs. The image
  now installs CPython 3.14.10 with uv 0.13.10, whose build has both, and the
  image build refuses an interpreter that lacks either. The gateway image uses
  the same uv. CLI pipelines and installs from source were not affected.

- The release image no longer ships the bundled interpreter's own pip, which
  nothing in the image uses and whose vendored setuptools 70.3.0 the image
  scan reported (CVE-2025-47273). The runtime base moves to the current
  distroless Debian 13.8 image, which carries the fixed zstd library.

- Composer validation now refuses a step that requires named fields when it
  sits behind a queue or row_union whose inputs do not all guarantee them. The
  runtime build already refused these pipelines; the composer reported them
  valid with a "Contract check skipped" warning, so the failure appeared only
  at run start.
- If the runtime check behind `diff_pipeline` failed internally after an
  earlier tool call in the same turn had changed the pipeline, that change was
  dropped instead of being saved with the failed turn. It is now saved, as it
  already was when a tool handler crashed.
- When a stored conversation row fails the composer's history integrity
  check, the error now names the row (id, sequence number, role), so the
  damaged row can be found.
- The composer's main loop and planner now retry a provider 429 within the
  request's deadline, after 1 s and then 2 s. Where LiteLLM keeps the
  provider's Retry-After header, which was measured only on Bedrock, they wait
  for the longer of that header and the 1 s or 2 s step, when the header is
  30 s or less; a longer Retry-After is not retried. A quota or credit refusal
  arrives as an ordinary 429, so it is retried within the same bound before it
  is reported. On the OpenAI and Anthropic routes a provider 500 and connection
  failures are still not retried, because LiteLLM reports a failure to read an
  already billed response the same way. On the OpenRouter route LiteLLM
  reports all of these as a general API error, which was already retried
  before this release and still is. On the Anthropic and Bedrock routes a 403
  in the composer's main loop now tells the user to check provider access; the
  planner still reports it as the provider being unavailable. On the OpenAI and
  OpenRouter routes LiteLLM reports a 403 as a general API error, so it is
  still retried and reported as unavailable.
- When a planner reply was withheld because the cost of an earlier model call
  in the same request could not be confirmed, the notice blamed "the existing
  request limits". It now names that cause. The withheld-reply notice also no
  longer claims "Saved draft progress remains available" when the pipeline
  draft is empty. Both corrections also apply to the existing withhold after a
  provider 503.
- A batch attempt that had already timed out and been evicted no longer stops
  later processing when its row fails late: the ordinary late failure is
  discarded and the row keeps its original disposition. A late Tier-1 error
  still stops the run.
- When a sink or failsink boundary check fails during a re-drive, only the
  batch's fresh rows fail. Rows recovered from an earlier attempt keep their
  recorded effects and outcomes.
- Web recovery treats a run whose leader seat has expired like a released
  one, so a dead owner's run is no longer held back from recovery.
- Lease renewal and the composer's poll, reap and claim loop retry a
  transient database error while another attempt still fits the lease
  window, up to five in a row, before giving up.
- A closing session operation releases its own fence after its renewal fails
  or expires, once its work has stopped, without waiting for recovery. The
  composer reaper settles its own lapsed job the same way.
- An expired fork or revert receipt no longer blocks archiving a session.
  Rejoining an archived fork parent answers 404, and the confirmation says
  archived sessions cannot be reopened.
- When an authentication audit write fails after its HTTP caller has
  disconnected, the server logs `Abandoned auth audit failed` at ERROR with
  the original exception.
- A turn that starts with an empty pipeline and fails to build no longer
  reports that the pipeline was emptied; it reports the failed build.
- The file list no longer claims a file is missing, or that the list is
  empty, before the session's list has been read. A list that failed to load
  or was cut short shows "File name unavailable". A refused upload, delete or
  download no longer disables Edit file, and the list's Retry stays with the
  list failure.
- The composer's splice refusals tell errors the insertion introduced apart
  from standing errors whose wording changed. The composer instructions and
  the `splice_transform` description say that a set or splice must leave the
  whole pipeline valid.

### Examples

- The `multi_worker` and `multi_worker_showcase` examples hold each worker's
  first row until every requested worker has joined and holds live work, for
  at most 60 seconds (less if the lease would expire sooner). `WORKERS + 1`
  must fit in the first fan-out, and a launcher stops a worker that does not
  respond to TERM within a few seconds. Run them through their `run.sh`.
- The `rate_limited_llm` example's ChaosLLM command passes `--no-burst`.
- `scripts/examples-gate.sh` runs every offline example in a sandbox without
  network access (it needs bubblewrap) and checks each documented result.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.18 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

The main image scans accept two High findings that have no fixed package:
CVE-2026-107494 and CVE-2026-124709, denial-of-service defects in OpenSSL's
QUIC implementation, in the distroless base image's Debian 13 `libssl3t64`
3.5.9-1~deb13u1. The exceptions in `.trivyignore.yaml` cover only that package
version, on both architectures, and expire on 2027-02-28. Nothing in the image
links the system `libssl`, the bundled Python uses its own OpenSSL with no
QUIC interface, and ELSPETH has no QUIC or HTTP/3 dependency. The gateway
image scans take no exceptions.

---

## 0.8.17 - 2026-11-23

A hotfix for 0.8.16: three Web Composer fixes for large pipelines and
prompts held in files. The session epoch stays at 79 and the Landscape epoch
at 51, so 0.8.16 session and Landscape stores open unchanged. The dated entry
does not establish qualification, a published tag or an image.

### Upgrade notes

- **No schema or stored-data change.** No schema epoch changed and no stored
  data is migrated, reset or rewritten. Existing 0.8.16 session and Landscape
  stores need no action. This authorizes no migration, reset, restamping or
  downgrade.
- **Upgrading from 0.8.15 or earlier: apply the 0.8.16 upgrade notes first.**
- **Finish interrupted web runs before upgrading.** A web run is bound to the
  application code it was admitted under, and this release changes that code.
  A web run admitted under 0.8.16 is refused on resume as
  `IMPLEMENTATION_CHANGED` (implementation drift): drain in-flight web runs
  before upgrading, or run them again afterwards. No plugin file changed, so
  the plugin policy hash is the same as 0.8.16's.
- **Composer tool description.** The `get_pipeline_state` description gains
  one sentence, so the planner's fixed prompt grows slightly. The composer
  still offers 48 tools.
- **Advisor instructions.** One sentence is added to the advisor's evidence
  header (below), so the advisor's fixed prompt grows by about 100
  characters.

### Fixed

- **The planner can read exact state on a large invalid pipeline.**
  `get_pipeline_state` reads that name a field, a since-start window or a
  component used to be refused once the pipeline's validation list alone was
  larger than a page, so the planner could not read the values it needed to
  repair the pipeline. Such reads now return the exact values with a short
  validation summary (the error and warning counts and the first few
  entries). A whole-state read with no arguments is still refused when it
  does not fit, and its message now tells the planner to name a component.
- **Saving prompt files in the editor reads each file once.** Saving a node
  that holds several prompt files re-read every bound file once per file
  under the session lock. The save now passes the file versions it has
  already resolved to the approval record, so the work no longer grows with
  the square of the file count. Approval records are unchanged.
- **Advisor checks no longer fail on a long prompt file.** Where the prompt
  guard enforces its per-text character limits (a guard is configured, or the
  guard mode is `required`), a bound prompt file the user did not write and
  whose text is too long to screen in one piece made every advisor check
  fail while the file stayed bound. The advisor is now told that the file is
  too long to screen (`text=unavailable:too_long_to_screen`) instead of being
  sent its text, and is instructed never to flag a step or withhold a reply
  for that reason alone. Where the limits are not enforced, the text is sent
  as in 0.8.16.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.17 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.16 - 2026-11-22

Web Composer fixes for large pipelines, long sessions and prompts held in
files, bounded advisor and prompt-guard requests, less redundant per-row engine
work, and LLM gateway logging. The session epoch stays at 79 and the Landscape
epoch at 51, so existing 0.8.15 session and Landscape stores open unchanged.
The dated entry does not establish qualification, a published tag or an image.

### Upgrade notes

Schema and stored data:

- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 79 and Landscape epoch 51 are unchanged from the previous
  release; this release adds no schema-epoch cutover, and no table is added or
  altered. Existing 0.8.15 session and Landscape stores need no action, and
  the 0.8.15 cutover guidance continues to apply to older stores. This
  authorizes no migration, reset, restamping or downgrade.
- **Upgrading from 0.8.14 or earlier: apply the 0.8.15 upgrade notes first.**
- Context-budget records written from this release carry a different
  `policy_hash` (the policy's schema string changed), and compose-loop records
  may carry `over_estimate` and `max_prompt_tokens`. The record of a compose
  call retried after a provider context-length rejection carries
  `retry_after_provider_rejection: true`, and `stubbed_tool_call_ids` is
  always empty in new records. Records written by 0.8.15 still load.
- Advisor call records now fill `max_completion_tokens_requested` with the
  completion cap that was sent (it was null on advisor rows). No field is
  added to the advisor call record.
- Prompt-guard audit records are written at `schema_version` 2, with
  `units_scanned` and `units_reused`. Version 1 records still load.
- Composer guidance and tool text grew by about 21 KB over 0.8.15 (skill
  +12,786 bytes, tool definitions about +8,500 bytes), about 7,000 estimated
  tokens on every composer request, so on very large turns history shedding
  starts correspondingly earlier. `composer_skill_hash` changes with the
  skill text; it is a provenance field on review rows and gates nothing.

Behaviour you will see:

- **Web runs admitted under 0.8.15 do not resume.** The `reference_join`
  plugin changed, and every web deployment authorizes it, so the compiled
  plugin policy hash changes. A web run admitted under 0.8.15 is refused on
  resume as `POLICY_CHANGED` (`admitted_policy_changed`): finish interrupted
  web runs before upgrading, or run them again afterwards. A run approval is
  bound to the policy hash, so one recorded under 0.8.15 must be given again.
  The stores themselves open unchanged.

- **Long inline prompts belong in files.** A Composer edit that adds or changes
  an inline LLM prompt (`system_prompt`, `prompt_template` or a query
  `template`) holding more than 100 words or 1,000 characters of prose
  (template tags are not counted) is refused with `inline_prompt_too_long`,
  and the composer puts the text in a file instead. Existing long inline
  prompts still validate and run, but the composer cannot change them in
  place: copy the text (see the new Copy button) into a file and bind it.
- **An inline prompt the template check refuses is now an error.** An inline
  prompt over the size limit for one template, nested too deeply or holding a
  number literal too long to read makes the pipeline invalid at authoring, with
  an error on that step. It used to be valid with a warning that named only an
  exception class.
- **Size limits changed.** One prompt template may now be up to 64 KiB (was
  16 KiB). A pipeline may hold up to 4 MiB of text in attached files (was
  1 MiB), counting a file once for each place it is bound; each file is still
  limited to 256 KiB. A file attached at a template position must fit the
  64 KiB template limit. The resolved configuration of a run may hold up to
  16 MiB of text, counted as text rather than as escaped YAML
  (`resolved_pipeline_config_oversized`).
- **YAML import refusals.** Importing YAML whose attached text is over a size
  limit is refused with HTTP 413 `prompt_file_too_large` and nothing is
  imported. An incomplete file marker is refused with 400
  `malformed_inline_blob_content`, and a prompt file that cannot be verified
  with 409 `import_prompt_file_unverified`. These cases used to fail with a
  server error.
- **Run start.** A run whose source, sink or retrieval step holds a file
  reference where a local path belongs is refused with the usual 422
  `pipeline_validation_failure` naming the step, instead of a 500.
- **File list API.** `GET /api/sessions/{id}/blobs` now returns 100 files by
  default (was 50); the maximum is still 500.
- **Composer tools.** The composer offers 48 tools by default (was 47; adds
  `report_composer_bug`). `list_transforms` is now a five-key selection index;
  a plugin's configuration comes from `get_plugin_schema`, which gains
  `usage_when_not_to_use`. `get_pipeline_state` gains four optional arguments
  and bounds large reads. `patch_node_options` refuses a `queries` value that
  leaves out an existing query. The duplicate-consumer repair suggestion
  carries facts only. `upsert_node` gains `routing_only`, which rewires an
  existing transform without re-sending it and returns a `routing_update`
  receipt instead of the component. Clients or tests that pin these tool
  results must follow; see Web Composer below.
- **Requests that fit are sent.** A composer or planner request under the
  configured request byte maximum is now always sent, even when its token
  estimate is over `composer_context_max_prompt_tokens`. Only earlier turns of
  the conversation are left out to stay under the estimate; nothing of the
  turn in progress is left out or replaced by a stub, so a turn whose own
  content is over the byte maximum is refused rather than cut. A compose
  request the gateway or model rejects as too long is sent once more with
  every earlier turn left out. If that is rejected too, or there was no
  earlier turn to leave out, the turn reaches the user as the size refusal
  `context_budget_exceeded`, not as a provider outage; a planner request
  rejected as too long is refused that way at once. This replaces the 0.8.13
  behaviour: tool results of the turn in progress are no longer shed, a
  request over the token estimate is no longer refused, advisor requests are
  now bounded, and a provider context-length rejection is retried once.
- **Advisor requests are bounded by age, not stopped by size.** The advisor
  now sees earlier turns by age within a fixed budget; when a review's size
  estimate is over `composer_context_max_prompt_tokens`, older turns are left
  out first. A review still over the estimate is sent, as composer and planner
  requests are, and the provider judges its own limit; see Advisor below.
- **Advisor reply cap and timeout defaults changed.**
  `ELSPETH_WEB__COMPOSER_ADVISOR_MAX_COMPLETION_TOKENS`
  (`composer_advisor_max_completion_tokens`) now defaults to 16384 (was 8192)
  and `ELSPETH_WEB__COMPOSER_ADVISOR_TIMEOUT_SECONDS`
  (`composer_advisor_timeout_seconds`) to 180 seconds (was 60). Each advisor
  call still waits at most the time left in the turn. An explicit setting is
  used as given. A cap above the advisor model's output limit may be rejected
  by the provider, and startup cannot detect it.
- **Small edits are reviewed on what they changed.** The advisor judges a
  small edit by the steps the edit added and those whose untrusted input it
  changed. A condition already present on steps the request did not name (for
  example an LLM step without a prompt-injection shield plugin) no longer
  blocks the edit or leads the composer to change those steps; the reply
  mentions it instead. Review cards already waiting from an earlier turn are
  not requested again when the edit did not change what they review.
- **Undoing a rewire does not restore an approval.** A review that a rewire
  re-opened must be approved again before a run, even after the route is put
  back.
- **A busy server no longer reports that it stopped.** A compose request that
  loses its hold on the session while the server keeps running now ends with
  HTTP 503 "This request stopped because the server was too busy to keep its
  hold on the session." and a diagnostic id. Any other request that ends
  without a result while the server is running gets the generic failure with a
  diagnostic id. "The server stopped while composing this request" is now
  reported only when the server restarted or the request belonged to another
  web process.
- **New warning log lines:** `session_operation.renewal_slow`,
  `composer_operation.event_loop_lag`,
  `composer_interpretation.surface_skipped_runtime_findings` and
  `composer_interpretation.surface_skipped`; see Operations below.
- **Prompt guard calls change shape.** The user prompt is inspected in its own
  call, and text the guard service already allowed in the session is not sent
  again, so the number of guard calls no longer grows with the conversation.
- **New setting.** `ELSPETH_WEB__COMPOSER_VALIDATION_REUSE_ENABLED` (default
  `true`) lets the composer reuse validation results within one compose call.
  Set it to `false` and restart to turn reuse off.
- **Readiness.** `/api/ready` still checks every database connection on every
  probe, but runs the schema check at most once every 60 seconds.
- **LLM gateway logs.** The gateway container now writes its log events to
  stderr unless the `elspeth_llm_gateway` logger is already configured, and the
  `completion` event carries token counts.
- **LLM audit view.** `GET /api/sessions/{id}/messages?include_llm_audit=true`
  now also returns end-of-turn advisor review rows; see Advisor below.

### Web Composer: prompts and files

- Binding a file to a step's `prompt_template` with `wire_blob_inline_ref`
  now replaces whatever prompt was there, including a structured prompt with
  defined terms. The old prompt's term reviews are superseded and the file gets
  its own review. This replaces the 0.8.15 statement that a structured prompt
  could not be switched to a file. Writing a file marker directly onto a
  structured prompt by any other route is still refused, and the refusal now
  names `wire_blob_inline_ref` as the call that does it. When asked to replace
  A with B, the composer no longer asks whether to keep A's approvals.
- A structured prompt can be replaced with new plain text: send
  `prompt_template` with `prompt_template_parts: null` through
  `patch_node_options`, `upsert_node` or `set_pipeline`. The old parts and term
  reviews are removed and listed in `superseded_review_ids`, and the new text
  gets its own review card. A step re-sent with its own prompt text keeps its
  structure, term definitions and approvals, and the result names it in
  `prompt_unchanged_node_ids`.
- A `patch_node_options` change whose `queries` value leaves out a query the
  node already has is refused with `queries_patch_omits_existing`, naming every
  omitted query, instead of silently deleting them. Send every query to change
  one, or send the whole node with `upsert_node` to remove one;
  `queries: null` still removes every query. A patch that also replaces the
  prompt is refused whole.
- A step that reads an attached file keeps its authoring guarantees. A
  file-backed LLM prompt (before and after its review is approved), a
  `file_inject` entry held in a file, and steps that take their settings from
  an operator profile no longer cause every later step to be refused with
  "Producer guarantees: (none)". Such a step is reported with a
  `contract_probe_deferred` notice naming it and the fields it adds, and its
  contract is checked on the file's bytes before the run starts. A field that
  an attached file could add is left to that check; a field nothing in the
  pipeline could supply is still an error, and the source data-contract review
  is offered for it. An output that needs such a field is refused at authoring
  as its inline twin is, instead of being shown as valid and then refused by
  the run.
- An attached file placed where a local file path belongs (a source or sink
  path, or a retrieval step's persist directory) is refused when the pipeline
  is edited, with a message naming the step and option.
- Opening a saved pipeline in which a batch step declares input fields reports
  the problem instead of failing.
- Template refusals are typed and name their position. A prompt over the
  template limit, nested too deeply or holding a number literal too long to
  read is refused with a message naming the step and option (and, for size,
  the size and the limit), never quoting the text. This applies to inline
  prompts, prompt files, query templates and the LLM source. Attaching a file
  over the template limit at a template position is refused at once. Saving a
  prompt file, or making a substring edit, that would take a template over the
  limit is refused with the size and the limit. A saved pipeline holding
  template text the engine refuses now opens and reports the step; it used to
  fail to open, and a turn on it failed with an unexplained error.
- A pipeline refused for the total size of its file-held text says the total,
  the limit and the number of file bindings, and the composer is told which
  limit applied and to shorten the named files, not that session storage ran
  out.
- Web validation judges a pipeline's size by its text, so prompt files in any
  language validate up to the file-text limit. Preflight no longer re-reads
  file-held prompt text through YAML.
- YAML import: re-importing your own export, or importing YAML whose source is
  bound without a `mode`, no longer hides the session's prompt files or fails
  with a server error. Import refusals name the whole field path (at most five,
  then a count of the rest) and, for a file that cannot be verified, the
  step's file-backed prompt fields.
- `set_pipeline` accepts an `inline_blob` at a prompt field and stores it as a
  prompt file; an exact retry reuses the stored file.
- Under explicit approval, a response carrying several pipeline changes is
  refused with guidance to send the first change alone and each next one after
  the user accepts the one before, instead of rebuilding the whole pipeline in
  one `set_pipeline` call. A pipeline between approved changes does not have to
  validate; expect one approval per change, with intermediate versions that may
  show errors. Creating a prompt file with `create_blob` comes first, in an
  earlier response.
- The composer edits an existing pipeline with the narrow tools and sends a
  whole `set_pipeline` only for a pipeline of five nodes or fewer, or when no
  narrow tool can express the change. A failed call is retried as the same
  call. Tool descriptions list every review term the model can author, and a
  validation entry's `error_code` is documented as optional.
- The composer can now clear a pipeline's description: `set_metadata` takes
  `description: null` or an empty string, and a field left out is unchanged.
  Its result lists the fields that actually changed (`changed_fields`). When
  nothing changed it says so instead of reporting a successful edit, so the
  composer no longer tells you it removed something it did not. A pipeline
  name can be replaced but not cleared: `null`, an empty name or a
  whitespace-only name is refused.
- Editing an LLM prompt's wording no longer resets the vague terms you already
  approved. A term whose wording slot, definition and evidence are unchanged
  keeps its approved definition. The prompt review card reopens instead,
  showing each kept definition in place, and the pipeline does not run until
  you approve it. A term that was removed, renamed or re-drafted is reviewed
  again, as before.
- Wiring a file onto one query's template while the node's main prompt has a
  term review still pending is now refused, with the steps to fix it (approve
  the pending term, then wire the file again). Binding a file to the node's
  main prompt is still the way to replace the prompt for every query.
- A pipeline whose bound file's stored content no longer matches its record
  (changed or missing on disk) is now reported as a validation problem on that
  file, instead of failing with a server error when you validate or run it.
  Upload the file again and rebind it to recover.
- In sessions where changes need approval, accepting a proposed prompt, model,
  prompt-file or rewire edit now shows its review card at once, instead of
  leaving the pipeline blocked with nothing to approve. The card is saved in
  the same step as the accepted change. A card left out (a prompt file over
  the inline size limit, or a review the writer refuses) is logged once, as it
  is for automatic saves.
- On an LLM step whose prompt has parts, the exact `set_pipeline` arguments
  read and the applied-component echo no longer carry the prompt review's
  stored draft, which keeps the wording from before a term was amended.
  Writing that read back through `set_pipeline`, `upsert_node` or
  `patch_node_options` keeps the approved prompt review and the stored order
  of review rows.
- The prompt-injection shield advisory is now given once per distinct advisory
  instead of once per unshielded LLM node. It still names every affected node.
  On a 25-LLM chain the advisory shrinks from 13,337 bytes to 1,419 on every
  tool result and state message. A graph with one unshielded LLM node sees the
  same entry as before.
- After a reply stage (the review-card handoff), the advisor no longer
  receives every tool call and tool result of the turn twice. The second copy
  was quoted text, where the redactor could rewrite call identifiers so they
  no longer matched their originals. The request sent to the model is
  unchanged.
- Changing a JSON output's options no longer tells the composer that the
  output's write-failure choice is missing when one is already saved.
- After changing one option of a source or an output, the composer is no
  longer given advice about options the change did not touch, such as a
  reminder about a fixed schema it set earlier.
- When you ask the composer to empty the pipeline (for example, to remove its
  source and output), the reply no longer says the composer failed to build
  and asks you to retry. It says the pipeline is empty and needs a source and
  an output.
- Moving a pipeline source onto another uploaded file no longer erases the
  source's description. The composer is told the description was kept, so it
  no longer reports the source as otherwise unchanged when that description
  may name the earlier file.
- When the composer sends a malformed content hash to a file-reading tool, for
  example the text "null" instead of an empty value, the refusal says what to
  send instead of only "Validation failed".
- A reference-table lookup step with a required option left out (such as its
  table or key field) reports the option as required instead of as the wrong
  type.
- The composer's guidance says how to create a reference-table lookup step
  with its uploaded table in one call, and how to replace a table that was
  written in as text.
- When an edit's result cannot show the stored component (for example, on a
  pipeline whose uploaded-file source has its own name), the result says so in
  one line and names how to read it, instead of leaving it out silently. The
  composer is also told when the exact pipeline-authoring document cannot be
  produced for the current graph.
- The composer's output tool states that an output may be fed by any route
  that sends rows to it, including a step's error route.
- The composer's guidance states when a step cannot be inserted between two
  others in one call (either neighbour has its own error route), and the
  refusal says how to make the same insertion in two steps.
- The composer no longer brings up the suspected-bug reports it files for the
  maintainers. If you ask about a report file it says plainly what it is, and
  it still tells you when something it said earlier turns out to be wrong.
- `upsert_node` accepts `routing_only=true` to rewire a step without re-sending
  it. It changes only an existing transform's `input`, `on_success` and
  `on_error` and keeps its plugin, options (file-held prompts included) and
  description as stored. Any other field, an explicit `null` route or a step
  that is not a transform is refused with `routing_only_edit_invalid`. The
  result carries a small `routing_update` receipt instead of the component and
  names each review the rewire re-opened (`reopened_reviews`, up to 32, with
  the full `reopened_review_count`). A prompt-shield review, or the disclosure
  of an auto-wired control, re-opens when the rewire changes what it binds and
  must be approved again before a run; putting the route back does not restore
  it. The proposal card and its diff show the rewire, not a replacement. See
  `docs/reference/composer-tools.md`.
- The composer no longer requests a review card again when an earlier turn
  already raised it and this turn changed neither its step nor, for a
  prompt-shield recommendation, any step upstream of it. That card is still
  waiting. Every requirement the turn staged or changed is still requested.
- After a refused edit, the next successful edit reports only the errors and
  warnings that edit added or fixed. It no longer lists the refusal as
  resolved, or every standing finding as new after a refused full replacement.
- The duplicate-consumer validation error names every step reading the
  connection, not only the first two. Its repair suggestion now states only the
  connection and the ids of the steps reading it, with no ready tool calls or
  whole nodes, and says to change only the input bindings and keep each step's
  options; the composer builds the fork itself.
- `list_transforms` returns, per transform, only `name`, `description`,
  `capability_tags`, `web_config_authority` and `policy_capabilities`, plus the
  prohibited list and `details_tool`. `get_plugin_schema` returns a plugin's
  options and now its `usage_when_not_to_use` text.
- `get_pipeline_state` gains `field_path`, `offset_chars`, `expected_sha256`
  and `since_start`. It can return the net changes since the turn began, and a
  large read becomes a structural overview: single values are read by
  `field_path`, and long values come in pages tied to a content hash. A stale
  or missing hash is refused. A read is bounded at 32,768 bytes.
- `list_blobs` and `list_composer_blobs` still show the 50 newest files, and
  now say when more exist (a `post_call_hints` entry starting
  `Incomplete list:`) so the model does not treat an unlisted file as missing.
- A successful `get_blob_content` or `read_attachment` result no longer
  carries the pipeline's validation block, so standing validation findings no
  longer stop a prompt file from being read.
- New tool `report_composer_bug` records a suspected mismatch between the
  composer's guidance and a tool's behaviour. Each report is one session JSON
  file (UTF-8, at most 16,384 bytes; at most 20 per session, freed by deleting
  one) marked suspected and unverified, and the call changes nothing else. It
  runs immediately in approval mode, like `create_blob`.
- A question or other message that changes nothing no longer fails with "could
  not verify this session's audit trail" when the pipeline has a prompt held
  in a file with an open review card and the previous message also changed
  nothing. Once it started, it failed on every following message until the
  pipeline changed or every card was resolved.

### Web UI

- A Copy button beside each inline prompt (system prompt, prompt template and
  each query template) in the node inspector, the specification view and the
  prompt review card copies the exact stored text, so a long inline prompt can
  be moved into a file.
- The prompt editor opens, edits and saves each file on a step with several
  prompt files. Saving one keeps the step's other prompt files approved. It
  opens inside the row of the prompt it edits, follows a file that changes
  while open, and keeps unsaved text when you select another step or the
  editor closes ("Your unsaved text is kept").
- The prompt review card names each prompt's file under its own heading, and
  no longer says the LLM wrote the instruction when the whole prompt is a file
  a user supplied.
- The file list loads every file in the session (up to 10,000), not only the
  newest 50, so older prompt files no longer read as "not in this session".
- The Workflow panel gains a Files section listing each file the pipeline
  uses, with the step and fields that use it (one row per step), Show node and
  Edit file actions, and a "Filter by file or step" box. Files no step uses are
  listed only in the file manager. The file manager gains a wiring pad that sends
  your chosen prompt connections to the composer as an ordinary chat request,
  and can filter files.
- The inspector names a source or sink step's file.
- Hide or show the conversation from the left end of the title bars, or with
  Ctrl+\.
- Refusals and failures now say what happened where you are looking:
  - A YAML import refused because the paste contains a credential says so and
    tells you to use a secret reference, instead of claiming the paste is empty
    or too large.
  - A refused chat upload says why (quota, size or file type) next to the
    upload button, instead of sending you to the file manager.
  - Archiving or renaming a session that the server refuses shows the server's
    reason, for example "Cancel the run first.", instead of "Please try again."
  - If starting a run loses its connection, the message says the start could
    not be confirmed and asks you to check Run history, instead of pointing at
    results that may belong to an earlier run.
  - When your sign-in expires, the sign-in page says it expired and asks you to
    sign in again. Unsent chat and unsaved prompt text is not kept.
- Recovery in place:
  - If creating a new session fails while Composer is working, the current
    session keeps receiving that turn's updates instead of staying busy.
  - A prompt file that fails to load in the editor can be retried in place,
    and the disabled Save says why.
  - If the tutorial's audit summary fails to load, a Retry button loads it
    again.
- The session picker and its search include all your sessions, not only the 50
  most recently updated.
- Pressing Enter to confirm an input-method candidate (for example Japanese,
  Chinese or Korean) no longer sends a half-typed chat message.
- Uploads show that they are in progress: chat says "Uploading <file>…" and
  the Upload buttons are unavailable until the upload finishes.
- The Composer guide and user manual now say that approval mode cannot be set
  or seen in the web UI and is switched only through the session preferences
  API.

### Large pipelines and performance

- The composer's size estimate prices every byte at the shipped rate
  (3 bytes per token, or the provider's measured density when that is
  denser), so a large pipeline keeps its conversation history when it fits.
  Content already left out of a request can be left out again in the same
  call, so a request that fits without it is no longer refused or stopped with
  an internal error.
- Only earlier turns of the conversation are left out to fit the context
  budget. Every round of the turn in progress (its tool calls and tool
  results, on the compose loop and its reply stage, the planner and the
  planner's escape-hatch transcript) is sent whole, and a tool result is no
  longer replaced by an omission stub. A request still over
  `composer_context_max_prompt_tokens` once every earlier turn is left out is
  sent and recorded as over the estimate. Only a request over the request byte
  maximum is refused, so a turn whose own content is over that maximum is now
  refused rather than cut. The context estimate follows the latest call of the
  turn. `stubbed_tool_call_ids` in new LLM-call records is always empty;
  records written by earlier releases keep their values and still load.
- A provider "input is too long" rejection is recognised even when the gateway
  reports it under a generic or unfamiliar error code. The provider's own
  reason is still shown only when `composer_expose_provider_errors` is on, and
  the call record keeps the closed reason `context_length_exceeded` without
  provider text.
- When the provider or gateway rejects a compose request as over the model's
  context limit while earlier turns are still in it, the request is sent once
  more with every earlier turn left out, instead of the turn being refused,
  and the user sees the usual notice, once per turn, "Earlier conversation is
  no longer visible to the composer." Those turns stay out for the rest of the
  turn. Only if the retry is rejected too, or there was no earlier turn to
  leave out, is the turn refused as too large for the model. Such a turn makes
  two provider calls; both are recorded, and the retry's context-budget record
  carries `retry_after_provider_rejection: true`. The planner, the advisor,
  the reply stage and the last-chance composition call do not retry; a planner
  rejection reaches the user as a size refusal.
- Long sessions no longer fail edits with "The server stopped while composing
  this request" while the server is running. Building the advisor's
  prompt-guard request took time that grew with the square of the session's
  length and ran on the event loop, so on a long session it could hold the
  loop long enough for the session's hold to lapse. That work is now linear,
  and the request is built once per advisor call, after the transcript is
  shaped, in the worker pool; the stored history's redaction is reused while
  it is unchanged. What is redacted, scanned and sent is unchanged. A request
  that does lose its hold now says so; see Upgrade notes.
- Approving a prompt review card for a step with many file-held prompts checks
  the step once for all of them and reads each file once, instead of once for
  every file on the step. Such approvals no longer slow down sharply as files
  are added or fail with a server error on a slow host. The approval rows
  written and the refusals given are unchanged.
- Within one compose call, validation of an unchanged pipeline is not repeated:
  the runtime preflight and the policy view's authoring check are reused until
  the pipeline, a referenced file, the secret inventory or a resolved path
  changes. A state whose own options wire a secret reference is never reused.
  Run admission always validates afresh. The reuse reads all attached files'
  records in one database transaction.
- Preflight parses the rendered pipeline YAML once instead of three times.
- Template checks cache their results across a whole validation walk, and the
  caches are bounded at 128 MiB in total per process, so long-running servers
  no longer grow memory without bound.

### Advisor

- Advisor requests no longer grow with the session. The advisor sees this
  turn whole, the previous three turns as the request and the reply shown, and
  older turns as the request only, newest first, within 8,000 tokens; an older
  request over 2,000 characters is shortened to its first 1,500 and last 500.
  The request states exactly what it leaves out. When a review's size
  estimate, based on a real earlier call, is over
  `composer_context_max_prompt_tokens`, the oldest earlier turns are left out
  until it fits; if it is still over with none left, it is sent anyway and the
  request records the estimate, the limit and `over_estimate`. A provider
  rejection of it is reported like any other request rejection.
- The advisor's completion cap now defaults to 16,384 tokens (was 8,192) and
  its per-call timeout to 180 seconds (was 60); a call still waits at most the
  time left in the turn. When a review runs out of its completion cap before it
  gives a verdict, the completion check now says so ("the advisor's reply ran
  out of room before a verdict"), names
  `composer_advisor_max_completion_tokens` and the cap that was sent, and
  advises raising it, instead of reporting a malformed response. Every advisor
  call record carries that cap in `max_completion_tokens_requested` beside its
  finish reason.
- On a small edit the advisor judges what the turn changed: the steps it added
  and the LLM steps whose untrusted input it changed. Inserting, removing or
  moving a step in front of an LLM step without changing the content it
  receives does not count. A condition only on steps the turn did not change
  is pre-existing: it does not block the edit or withhold the reply, the
  composer is told not to change those steps for it, and the reply reports it
  once. Violations the turn introduced are still flagged.
- The advisor is told plainly when a prompt is held in a file: the file's name,
  size and who wrote it. A file you wrote is not sent to the advisor; a file
  written by the composer, produced by a pipeline, imported from a shared link
  or copied by a session fork is sent and reviewed like an inline prompt. A
  valid file-held prompt is no longer described as invalid.
- The advisor reviews against the user's request and binding contracts, not
  against earlier assistant choices, but counts a proposal the user explicitly
  accepted as a requirement. A finding that does not apply can be answered with
  evidence, written for the user, instead of an edit.
- A newly flagged pipeline keeps its remaining review. The extra review round
  runs only when the turn changed the pipeline; if that round fails or its
  reply is withheld, the reply the first pass admitted is published, provided
  the pipeline and the session's files are unchanged since then.
- `GET /api/sessions/{id}/messages?include_llm_audit=true` also returns
  end-of-turn advisor review rows with `phase`, `pass_index`, `verdict`,
  `source`, `provider_attempts` and `publication_verdict`. The response header
  `X-Elspeth-End-Review-Rows-Omitted` gives the number of stored rows left out
  because they did not parse.

### Prompt guard

- Within a session, text the guard service has already allowed is not sent to
  it again; only new text is inspected, and the user prompt in its own call.
  Guard calls per turn no longer grow with the conversation. Reuse is keyed on
  the session, policy, mode, role, slot and the exact text; only a complete
  allow is reused, and a refusal, timeout or error never is. The record of
  allowed text holds digests only, lives in the web process that made the
  check (at most 20,000 units per guard), and is lost on restart. With several
  web workers, a unit of text is scanned once per process. Each guard audit
  record states how many units it scanned and how many it reused
  (`schema_version` 2). One deadline still covers the whole check.

### Engine

- Less redundant per-row work on the sink and gate paths, with no change to
  stored audit records, outputs or refusals. The sink executor no longer
  computes a sink-effect identity that the reservation recomputes;
  finalization members are copied only when recovery rebinds their ordinal and
  their output data is frozen once; gates hand their input token on instead of
  copying it.
- Fixed: a web run whose final status write to the session store took
  longer than 30 seconds could be recorded as failed although its pipeline
  had completed. The run thread now waits for the write's real result. If a
  write has still not finished after 60 seconds, or the server's event loop
  has stopped, the thread records nothing further for that run and the
  existing run recovery sets the status from the audit trail, at the next
  recovery pass or at startup. Until then the run shows as running. A new
  telemetry counter, `execution.loop_bridge_slow_total`, counts waits over 30
  seconds.

### Operations and LLM gateway

- LLM gateway: its metadata-only log events reach the container's stderr, one
  JSON line each, unless the operator configured the `elspeth_llm_gateway`
  logger. Two new events: `upstream_result` (status class and code) and
  `response_validation_rejected` (stage and a closed category; exception text
  is never logged). The `completion` event logs `prompt_tokens`,
  `completion_tokens` and `total_tokens` when the response reports them as
  non-negative integers, never content; this is a recorded exception to the
  logging policy because the gateway has no audit store of its own.
- LLM gateway: adapters may also log `stop_reason_category` and six response
  block counts (`content_block_count`, `text_block_count`, `tool_block_count`,
  `other_block_count`, `empty_text_block_count`, `malformed_tool_block_count`).
  These are categories and counts, never content; the built-in adapter does
  not emit them.
- `/api/ready` checks database connectivity on every probe and the schema
  against the current models on the first probe and then at most once every
  60 seconds, reporting the last `CURRENT` result between checks. A result
  that is not `CURRENT` is never reused, and a probe that cannot connect makes
  the next probe check the schema again.
- The `composer_operation.settled` log line carries the session id, operation
  id and the support diagnostic id. An audit-integrity failure adds one error
  line, `composer_operation.audit_integrity_failure`, with the error's class
  and a credential-filtered message of at most 512 bytes. Both point to the
  private failure record kept with the operation.
- `composer_operation.owner_unsettled` (error), written when a compose request
  ends without recording a result, now carries the session id, operation id,
  diagnostic id, the number of underlying failures and up to eight of them,
  each with its class, its cause's class and its message, credential-filtered
  and only when it is at most 512 bytes. No row data or prompt text is
  logged.
- Two new warnings show a held event loop before it costs a request its hold
  on the session. `session_operation.renewal_slow` is logged when a session
  hold renewal starts 2 seconds or more after it was due or takes 2 seconds or
  more; it carries the session, operation, epoch and kind, the hold and renewal
  interval, `start_late_seconds`, `attempt_seconds`, the worker pool's
  outstanding admissions and the outcome, never the hold's token.
  `composer_operation.event_loop_lag` (with `lag_seconds`) is logged when a
  probe that sleeps for half a second wakes more than one second late.
- The composer logs one warning when it skips creating review cards:
  `composer_interpretation.surface_skipped_runtime_findings` when the
  pipeline's runtime check reports problems (for example a stored file path
  outside the allowed directories after a data directory was moved), and
  `composer_interpretation.surface_skipped` when a single card could not be
  created. Each line names the session, state and, for a single card, the
  step and review kind, with the error codes or exception class but not their
  text. Before this, a review could stay pending with no card and nothing in
  the log to say why.

### Tooling

- New operator tools for acceptance runs against a deployment: a Composer
  edit battery (a planned run of small edits, each judged on its own, with
  50-edit plans and a structural add/swap/remove cycle around an LLM step), a
  generator for a wired-up large-graph fixture and its setup through the real
  routes, a real-graph battery, a copied-session prompt-review repair tool, a
  direct Bedrock streaming canary and a recovery-set capture. Each records
  sanitised per-call usage and timing. See
  `docs/runbooks/composer-edit-battery.md`.
- The edit battery gains a 35-edit file-binding plan
  (`composer_file_bindings.json`). Starting from an empty session, it uploads
  each file before the message that names it, has the composer connect and
  reconnect sources, reference joins, LLM prompts, system prompts, query
  templates and file-inject entries to uploaded and composer-written files,
  checks which file each binding points at and which kind of review card
  opens, and ends empty. Plans can now upload files, start from an empty
  session and use a pass rule for plans shorter than 50 edits.
- The battery's judge no longer counts an unchanged finding as new when the
  server spells it differently: a component named with or without its kind
  prefix (`node:`, `output:`, `sink:`, `source:`) and a pending review stored
  as a sentence or as its bare kind compare equal. A step whose query
  templates are held in files is judged as file-held, as the server does.
- The edit battery gains a prompt-wording plan
  (`composer_prompt_edits_50.json`): 54 chat edits to the file-held prompts of
  a 30-step graph, each judged byte for byte on the stored file, with file
  sizes, byte-exactness and output tokens recorded per edit.
- The battery's judge accepts an edit that keeps the edited component's own
  description true, reporting the rewrite as `own_description_corrected`
  instead of failing the edit.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.16 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.15 - 2026-11-17

Executor hot-path fixes, Web Composer fixes and a release-pipeline repair.
Session epoch advances from 78 to 79 and Landscape from 50 to 51, so
deployments need explicitly new session and Landscape stores. 0.8.15
supersedes 0.8.14, which was tagged but never published as a GitHub release or
version-tagged image: its smoke test could not run on hardened CI runners. Everything in the 0.8.14 section below therefore ships for the first
time in this release, including its upgrade actions. The dated entry and
package version do not establish qualification, a published tag or an image.

### Upgrade notes

- API clients that approve prompt review cards must now send
  `reviewed_anchor`; see Web Composer below.
- **Upgrading from 0.8.13 or earlier: apply the 0.8.14 upgrade notes first.**
  ELSPETH now requires and runs on Python 3.14 only, startup refuses
  `JSON_LOGS=true`, and a run checkpointed under 3.13 refuses to resume under
  3.14. Drain in-flight runs and pending approvals before upgrading.
- A run interrupted before upgrading cannot be resumed after it: the
  schema-contract module changed, so the runtime manifest recorded at run start
  no longer matches and resume refuses (no data is changed; re-run or finish
  interrupted runs before upgrading).

Schema and stored data:

- Session epoch advances from 78 to 79; Landscape advances from epoch 50 to
  51. File-backed LLM prompts are reviewed, admitted only on the approved
  bytes, and the run records the hash of the prompt file it read. The session
  store adds `prompt_review_snapshots` (the reviewed file text and its
  identity, kept with the review event) and `prompt_file_approvals`
  (append-only approvals, whose latest row per binding is the admission
  authority); the Landscape store adds `run_prompt_inputs` (the approved
  prompt-file identity and content hash a Web run admitted, recorded when the
  run starts, in the same transaction as its run row and before any LLM call,
  with a foreign key to the run). The new tables are additive.
- Configure an explicitly new epoch-79 session target and an explicitly new
  epoch-51 Landscape target. Preserve epoch-78 session stores and epoch-50
  Landscape stores with compatible prior application access; 0.8.15 startup
  refuses to open them, and no 0.8.14 data is read across. The 0.8.10
  cutover guidance below continues to apply to older stores. This authorizes no migration, reset,
  restamping or downgrade. Drain and isolate old/new deployments; they cannot
  share session stores or replicas.

### Engine and runtime

- Executor hot-path fixes: `SchemaContract.version_hash()` is computed once
  per contract instance, and gates reuse the input hash recorded for the node
  state instead of hashing each row a second time. Constructing a
  `SchemaContract` with `fields` that is not a plain tuple now raises
  `TypeError`.

### Web Composer

- **Approving a prompt review card is bound to the text the card showed.**
  Every LLM prompt review card stores a review snapshot (inline prompts
  included), and `POST /api/sessions/{id}/interpretations/{event_id}/resolve`
  requires `reviewed_anchor` for prompt cards: the snapshot's `anchor` from
  `GET /api/sessions/{id}/interpretations/{event_id}/prompt`. A missing anchor
  is refused with 422 `prompt_review_anchor_required`; an anchor that is not
  the card's stored snapshot is refused with 409 `prompt_review_stale`, and
  nothing is written. Other review kinds must omit it (422
  `interpretation_review_anchor_unexpected`). API clients that resolve prompt
  cards must send the anchor.
- **An LLM prompt can be backed by a session file.** Pointing the prompt at a
  different file, or a change to the file's content, reopens the prompt review,
  and the run is blocked until the new text is approved. Each run uses exactly
  the approved bytes and records their hash. File-backed prompt reviews are
  always shown, including in a session that has opted out of interpretation
  reviews, and a forked session's file-backed prompts are reviewed again in
  the new session. A resume is refused if the run's prompt files were
  re-approved with different content after it started.
- **The inspector's prompt editor edits a prompt file in place.** Saving is
  your approval of the new text. A save is refused when the file backs more
  than one prompt (`prompt_file_shared_binding`), is not UTF-8
  (`prompt_file_encoding_unsupported`), changed since you opened it or its
  binding moved (`prompt_file_stale`, `prompt_file_binding_changed`; the
  request must carry `expected_sha256`), or while the node's review card is
  still waiting (`prompt_file_review_pending_inline`, 409).
- **Typed refusals for file-backed prompts.** A prompt that points at a
  session file is refused when the file is not plain text
  (`inline_blob_not_text`) or the prompt is a structured prompt
  (`prompt_template_parts_required`); switching a structured prompt to a file
  is not supported in this release.
- **New composer tools.** `inspect_prompt_targets` reports a prompt's length
  and SHA-256 (never its text), and `change_substring` applies exact,
  all-or-none substring edits to that prompt against that hash. Changing a
  prompt reopens its prompt review. The composer now offers 47 tools by
  default (was 45). `wire_blob_inline_ref` can bind a session file to a list
  entry by position, such as `options.queries.0.template`.
- **Limits and defaults changed.** Composer provider requests scan text values
  up to 2 MiB for credential material (was 256 KiB); larger values are still
  refused unscanned. `composer_runtime_preflight_timeout_seconds` defaults to
  60 s (was 5 s). Runtime YAML import, including the browser Import YAML
  dialog, accepts documents up to 524,288 characters (was 262,144).
- **Context budget estimate.** The composer's context budget estimates a
  request's size from the provider's own token count for an earlier call in
  the same exchange, plus every byte added since; requests carrying several
  large plugin schemas that were refused as over budget are now admitted.
  Composer LLM audit records gain optional anchor and pricing fields; records
  written by earlier versions still load.
- Fixes: the pipeline graph no longer blanks and redraws its connectors,
  exporting a pipeline as YAML no longer fails with a 409 when an option is
  backed by a session file, and selecting a source or sink no longer clears on
  every composer turn.

### Release pipeline

- The image smoke test runs on CI runners with a `0077` umask, which is what
  stopped the 0.8.14 tag build before release.
- The release image scan accepts the four chromadb 1.5.5 advisories that
  `pip-audit` already accepts (CVE-2026-45829, -45830, -45831, -45833) as
  version-scoped, expiring exceptions in `.trivyignore.yaml`. They affect the
  Chroma server, which ELSPETH does not run; the gateway image takes no
  exceptions.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.15 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

## 0.8.14 - 2026-11-15

Python 3.14, Web Composer remediation and plugin fixes. ELSPETH now requires
and runs on Python 3.14 only; this release moves the packages, the images and
CI to it and corrects the behaviour that changed under the new interpreter. It
also carries the first part of the Web Composer remediation (withheld replies,
version history, `diff_pipeline`, credential handling, the tutorial, the batch
plugins and `report_assemble`), a fix that stops `elspeth purge` from deleting a
live share link's data, and a broad round of plugin fixes. The dated entry and
package version do not establish qualification, a published tag or an image. Not
run for this work: the PostgreSQL testcontainer suites, a live provider,
end-to-end browser tests and CI itself on the new single lane.

### Upgrade notes

These changes are breaking:

- **Runs admitted before the upgrade refuse to resume in the Web Composer.**
  Making the three batch plugins available on every install changes the
  compiled plugin policy hash, so a web run admitted under the previous policy
  is refused on resume as `POLICY_CHANGED` (`admitted_policy_changed`). Drain
  in-flight web runs before upgrading.
- **A Web Composer graph that feeds `report_assemble` straight into a `text`
  sink is refused at semantic validation.** The text sink diverts rows that
  contain a line break, so such a graph used to pass validation and then fail
  at run time. Put `line_explode` between them. CLI YAML and `report_assemble`'s
  emitted row shapes are unchanged.
- **Deploy the Web Composer backend and frontend together.** The version
  history response gains an `is_milestone` field that the new version menu
  reads. No schema changes and no stored row is rewritten.
- **Share links minted before this release keep working, but their data stays
  exposed to `elspeth purge`.** New share data lives in a separate `shares/`
  subtree of the payload store. Never point `elspeth purge --payload-dir` at
  `shares/`. See the Sharing section below.
- **Library entries published before this release must be republished before
  they can be forked.** Library payloads now live in their own
  `<payload base>/library` subtree, with no fallback to the parent store and no
  migration. Forking an older entry returns 409 `library_payload_unavailable`
  asking for a republish. Back up `library/` with the payload store, and never
  point `elspeth purge --payload-dir` at it.

- **Python 3.14 is required** for `elspeth`, `elspeth-lints` and the LLM
  gateway (and the gateway adapter template). Python 3.12 and 3.13 are no
  longer supported or tested. Locked dependency versions are unchanged; only
  the 3.12 and 3.13 markers and wheels left the lockfiles.
- **Startup refuses `JSON_LOGS=true`.** This applies to the CLI, the web
  server and both MCP servers. LiteLLM's JSON-logs mode logs unhandled
  exception messages verbatim through its own handler, which ELSPETH's log
  scrubbing cannot reach. Unset it; ELSPETH's JSON output has its own setting.
- **Drain in-flight runs and pending approvals before upgrading.** The
  runtime-validation manifest hash changes with the interpreter, so a run
  checkpointed under 3.13 refuses to resume under 3.14, and a web approval
  recorded under 3.13 no longer matches. The `database` sink's effect plan
  format also changed, so a batch prepared but not committed before the
  upgrade is refused.
- **The release image carries its own interpreter.** The runtime base is now
  `gcr.io/distroless/cc-debian13:debug-nonroot`, and the image carries CPython
  3.14.5, installed by the pinned uv under `/opt/python`, with the venv at
  `/opt/venv`. There is no `/usr/bin/python3` in the image any more. The
  builder is `debian:trixie-slim`. The gateway image is `python:3.14-alpine`.
  3.14.5 is the newest CPython the pinned uv offers; a later patch release
  needs a uv image bump.
- **Dataverse FetchXML runs recorded before this release cannot be replayed
  in verify mode.** The `Prefer` header is now part of the recorded request,
  so the earlier records no longer match. OData runs are unaffected.
- **Plugin configs and inputs that used to load are now refused.** Each was
  either a latent failure or silently wrong:
  - `reference_join` reference data containing NaN, Infinity or integers
    beyond 2^53.
  - Dataverse endpoints that are not HTTPS origins, or that carry a path or
    query; `select` entries that are not valid logical names; FetchXML with
    zero or several entities; a sink lookup whose key is not mapped
    (previously ignored).
  - Azure blob `account_url` values with a query string or fragment; put a
    SAS token in `sas_token`.
  - `batch_classifier_metrics` with a `positive_label` whose type differs
    from the data (for example `1.0` against integer labels), and baseline
    labels in the paired-preference, effect-size and experiment-compare batch
    transforms that relied on coercion (`2.0` no longer matches `2`).
  - In observed mode, a row key the S3 or Azure blob sink cannot encode in
    the CSV header is now a config error instead of a row failure.
  - A non-text codec (base64, hex, zlib, rot13) in any plugin `encoding`
    option (sources, sinks, the blob expand transforms and `file_inject`), and
    a `"`, newline or carriage-return delimiter in any CSV `delimiter`
    option. These used to fail at run time; a CSV source could not read a row
    after the strict-decoding fix below.
  - `database` sink `if_exists: replace` and `chroma_sink` `on_duplicate:
    skip` or `error`. None of them worked, and they were refused only once
    the sink ran. `append` and `overwrite` are now the only values.
  - `truncate`'s `strict` option, which is removed (see below).
  - OpenRouter `base_url` values with a query string or fragment.
  - A `web_scrape` `auth` setting, which previously failed every row, and a
    JSON record column without a path.
  - An empty `query_template` or `query_pattern` in retrieval transforms.
  - Multi-query LLM configs whose generated field names collide across
    queries, including the raw, `_usage` and `_model` fields. Uniqueness used
    to be checked only when a query set `structured_output_prefix`; the
    legacy precedence mode is removed.
  - LLM pool delay settings that contradict each other (minimum above
    maximum, or AIMD settings that cannot hold when `pool_size` is above 1).
  - A tracing config that sets other keys while its provider is `none` or
    omitted; those keys were previously ignored.
- **`type_coerce` is stricter.** Converting to `bool` no longer turns a blank
  or whitespace-only string into `False`; it is a `not_boolean_string` row
  error. Numeric strings with underscores or non-ASCII digits, and integers
  outside the safe range (`out_of_range`), are refused instead of converted.
- **Single-query LLM `metadata.model` is now the configured model.** The
  model the provider actually served is in `metadata.served_model`
  (`<query>_served_model` for multi-query). Readers that treated
  `metadata.model` as the served model must switch fields.
- **Some outputs and error shapes change.**
  - `batch_paired_preference` 95% intervals use Student's t at n-1 degrees
    of freedom instead of z = 1.96, so they widen for small samples (for
    n = 3, ±0.34 becomes ±0.75).
  - JSONL append in the `json` sink refuses an existing file that is not
    newline-terminated or whose lines are not JSON objects; it previously
    glued the first new record onto the last line.
  - Azure blob JSONL output now ends every record with a newline, so
    restaging a JSONL body written before this release fails closed.
  - JSON, JSONL and blob inputs nested deeper than 64 levels are now
    quarantined or routed as row errors.
  - S3 JSONL objects with an oversized line now yield the rows after it.
  - Azure and Bedrock LLM batch waits can be noticeably longer (see Plugins).
  - The `blob_too_large` reason no longer carries `body_size`, and
    `S3SinkPoisonedError` has been removed. So has
    `elspeth.contracts.errors.DuplicateDocumentError`, which only
    `on_duplicate: error` raised.
  - An undecodable UTF-16 or UTF-32 record in an Azure blob CSV or JSONL
    source, or an S3 JSONL source, is quarantined on its own, with its raw
    bytes, instead of quarantining the whole object.
  - A URL containing an ASCII control character is refused as
    `malformed_url` by every SSRF and origin check, even with no allowed
    origins configured; the origin check used to report `origin_not_allowed`.
  - The `OutputPort` protocol gains `fail_pending`; in-tree implementations
    are updated, out-of-tree ones must add it.
- **`CallVerifier` and `CallReplayer` are removed** from
  `elspeth.plugins.infrastructure.clients`. `CallModeSession.verify_call` is
  the single verify authority, and replaying an unrecorded ordered query now
  raises `AuditIntegrityError`.
- **`CallModeSession` gains `has_source_call`**, a read-only lookup used by
  Textract replay and verify. Out-of-tree session implementations must add
  it.
- **Textract retries go through the engine.** Throttled and transient
  Textract and S3 HeadBucket failures raise `PluginRetryableError` and
  consume engine retry attempts; with no retry policy they end as the
  engine's retry-exhausted row failure instead of `submit_failed` or
  `analysis_failed`. `poll_timeout` stays a row error and is non-retryable.
  SSL, proxy, response-streaming and HTTP-client botocore errors are now
  retryable transport errors instead of a permanent `botocore_error`. In
  verify mode a poll is admitted against the source job id instead of always
  being refused.
- **`aws_textract_inline_analysis` limits are capped.** `max_blocks`
  (100000), `max_result_bytes` (50 MB), `request_timeout_seconds` (120) and
  `batch_wait_timeout_seconds` (480) have ceilings, and a config above them
  is refused at load. The `batch_wait_timeout_seconds` default rises from
  420 to 480, the wait that was already in effect.
- **A per-row Textract S3 key over 1024 UTF-8 bytes** fails locally as
  `invalid_input` / `invalid_s3_key` instead of `submit_failed`.
- **`request_ssrf_safe` refuses `follow_redirects=True`** except for a
  body-less GET, raising `ValueError` before any network I/O.
- **An Azure prompt shield earns `PROMPT_SHIELD` control credit only with
  `analysis_type: both`** (explicit or as the configured default). A pipeline
  that requires a `PROMPT_SHIELD` control and uses a shield set to
  `user_prompt` or `document` alone is now refused at admission.
- **Guardrail and safety error reasons change.** AWS guardrail transforms
  report empty or over-length text as `invalid_input` (`empty_field`,
  `field_too_long`) instead of `api_call_failed`. Azure safety transforms
  stop with `retry_timeout` / `row_deadline_exceeded` once the row deadline
  has passed. Textract `blob_too_large` reports its actual size as `>max`.
  AWS guardrail transforms no longer report `guardrail_service_error`: a
  terminal failure is `malformed_response` or `service_error`, retryable
  throttling, 5xx and transport failures go to the engine retry policy
  (`transient_error_no_retry` without one), and a row can end as
  `row_deadline_exceeded` or `shutdown_requested`.
- **A Bedrock guardrail ARN that contradicts `region` is refused.**
  `aws_bedrock_prompt_shield` and `aws_bedrock_content_safety` configs whose
  guardrail ARN names another region or a non-`aws` partition now fail
  config validation with `PluginConfigError`, as the operator profile
  already did.
- **A mistyped landscape export sink is refused for every run.** A `FRESH`
  run now refuses a `landscape.export` sink name that is not in `sinks`, as
  some run purposes already did, and `${VAR}` references in
  `landscape.export` are expanded before that check.
- **`truncate` 2.0.0 requires every configured field to be a string the row
  carries.** A configured field missing from a row now fails the row with
  `missing_field` through `on_error`; it used to be skipped unless `strict`
  was set, and `strict` is gone. `fields` keys must be the normalised names
  rows carry (`notes`, not `Notes`): a header spelling is refused at build,
  or routed per row as `declared_field_is_header_spelling` when the upstream
  cannot prove it. A producer whose schema types a truncated field as `int`,
  `float` or `bool` is refused at build instead of failing every row. Remove
  `strict` from configs, and re-inspect Web Composer graphs that set it.
- **Twelve more transforms declare the row fields they read as strings**, and
  move to `plugin_version` 2.0.0: `line_explode`, `blob_fetch` (`url_field`),
  `blob_csv_expand`, `blob_json_expand`, `blob_text_expand`, `pdf_rasterize`,
  `report_assemble`, `web_scrape` (row URL, query and header fields), both
  Textract transforms, and `rag_retrieval` and `azure_ai_search` (the query
  field, when no template is set). A producer that types one of those fields
  as `int`, `float` or `bool` is refused at build instead of failing every
  row. `line_explode`, `blob_csv_expand` and `blob_json_expand` read and
  remove the field under the name rows carry, so configs that named it by a
  header spelling need the normalised name.
- **An aggregation `trigger.count` above 4096 is refused** for
  `batch_outlier_annotator`, `batch_rank`, `batch_paired_preference` and
  `batch_drift_compare`, at pipeline build and in the Web Composer. Such a
  pipeline used to fail every full batch with `batch_too_large`. Lower the
  count. An end-of-source or timeout flush over the cap is still refused when
  it runs. `TransformProtocol` and `BatchTransformProtocol` gain
  `max_batch_rows`; out-of-tree implementations that do not derive from
  `BaseTransform` must add it.
- **`batch_drift_compare` `chi_square_statistic` values change.** It is now
  Pearson's chi-square test of homogeneity over every category seen in either
  cohort, so categories absent from the baseline count toward it. Re-derive
  any threshold set on the old values; the field name and type are
  unchanged.
- **Dataverse throttling waits instead of failing.** A retryable 429 or 503
  now waits and re-sends, up to 300 s of throttle waits per request; a 429
  whose `Retry-After` exceeds 60 s still fails immediately. The source
  records one extra ERROR call per waited-out throttle, so call indexes for
  that page shift, and sink commit evidence may carry `throttle_wait_ms`.
- **`web_scrape` auth is stricter.** An `api_key` `header_name` of
  `Keep-Alive`, `Proxy-Authenticate`, `Proxy-Connection`, `Forwarded` or
  `X-Forwarded-*` now fails config validation, and a basic secret without
  `:` raises `ValueError` (without echoing the secret) when the header is
  built.
- **`web_scrape` JSON records skip nulls.** `first` returns the first
  non-null value, `one` counts only non-null values and `all` omits nulls; an
  all-null array gives `None` for `first` and `one` and `[]` for `all`, and
  provenance `selected_count` counts only non-null values. A required column
  with only nulls still fails. Pages that used to fail now extract.
- **Every `web_scrape` `fingerprint_mode: full` value changes.** The `full`
  fingerprint now covers each fetched page's HTTP status, final URL,
  Content-Type and body hash as well as the content, so the first run after
  the upgrade reports every page as changed. `content` fingerprints are
  unchanged.
- **HTTP timeouts are now a total per request.** For `web_scrape`,
  `blob_fetch`, the OpenRouter and gateway LLM transforms and sources, the
  Azure content safety, prompt shield, AI Search, Document Intelligence and
  Content Understanding transforms, Power Automate and the Dataverse client,
  the configured timeout bounds the whole request, redirects included, where
  it used to bound each network operation. Slow but steady responses that
  used to finish can now time out; raise the timeout for large or slow
  responses. A rate-limiter wait has its own bound of the same length and,
  when exceeded, is recorded as a refusal with no request sent. A
  `web_scrape` page cut off by the pagination time budget returns
  `pagination_limit_exceeded` instead of a retryable timeout.
- **LLM runs that recorded an empty completion cannot be replayed.** Replay
  refuses a SUCCESS call record with empty or whitespace-only content, and a
  null-content `ContentPolicyError` record that carries a response; re-run
  such runs live. An empty completion now raises `FilteredCompletionError`
  (a `ContentPolicyError`), `EmptyCompletionError` or, for tool calls,
  `UnsupportedResponseError` on every provider, so Gateway and Bedrock empty
  replies are no longer always content-policy errors.
- **A leading UTF-8 byte-order mark is no longer data.** Every source and
  CSV, JSON, text, S3 and Azure blob source, and every blob expand transform,
  reading `utf-8` consumes it, so it no longer prefixes the first value or
  header.
- **Power Automate archived SAS VERIFY** without `ELSPETH_FINGERPRINT_KEY`
  fails with `fingerprint_key_required`, still before DNS and preflight.
- **PDF runs recorded before this release cannot be replayed or verified.**
  The `pdf_rasterize` render request format is now `pdf_rasterize/v2`; replay
  or verify of a run recorded as `pdf_rasterize/v1` fails closed with
  `AuditIntegrityError` naming the retired format, in both the replay payload
  preload and receipt restore. Live runs are unaffected.
- **`elspeth.plugins.transforms.llm.validation` loses public names.**
  `validate_json_object_response` and its result types are removed, and
  `get_llm_audit_fields()` returns one more name (`_parts_hash`). Landscape
  `too_many_images` reason text changes.
- **`batch_threshold_summary` refuses a non-numeric threshold.** A
  `value: true`/`false` or a quoted number now fails at config load; it used
  to be coerced to 1.0, 0.0 or the number. `batch_top_k` `wrong_type`
  `expected` text changes, and batches with Decimal or datetime values, or
  extreme opposite-sign values in `batch_distribution_profile`, now succeed
  where they used to fail.
- **Bedrock guardrails validate the whole row first.** A row with any invalid
  field fails with the same payload and makes no Bedrock call, so earlier
  fields leave no billed call, call record or telemetry, and a validation
  error now precedes a shutdown or deadline result. Guardrail profile aliases
  of 65 or more characters fail at web config load, naming `alias`.
- **Textract query text and aliases** containing non-ASCII whitespace are
  rejected at config load; the provider already rejected them per row. A
  provider message mentioning `max_blocks` or `max_result_bytes` is now
  recorded as `malformed_response`.
- **Template errors on row data are value-free.** A template render failure
  whose context carries a row now reports the exception class only; error
  text that used to quote row values no longer does.
- **S3 and audit export changes.** An `aws_s3` source body with a
  non-callable `read` fails as `InvalidS3Body`. An `aws_s3` sink with
  `overwrite: true` can now replace an existing object whose checksum is a
  multipart SHA-256 composite, which used to be refused as malformed. Audit
  export preflight now fails when its scratch probe cannot be removed, and
  reconcile evidence values for the staging state change.
- **A missing core dependency stops plugin discovery.** Only `jinja2` is
  treated as optional; a missing `chromadb`, `bs4` or `html2text` now raises
  instead of silently dropping plugins from the catalog.
- **CI runs one Python 3.14 lane**, which is the coverage lane. Required
  status-check names change with it, for example
  `Test (Python 3.14, shard N)` and `Timing-sensitive tests (Python 3.14)`,
  and the repository ruleset must be updated to match.

Schema and stored data:

- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 78 and Landscape epoch 50 are unchanged from the previous
  release; this release adds no schema-epoch cutover. Existing 0.8.13 session
  and Landscape stores need no action beyond the drain above, and the 0.8.10
  cutover guidance below continues to apply to older stores. This authorizes
  no migration, reset, restamping or downgrade.

### Engine and runtime

- **Behaviour under Python 3.14 matches 3.13.** Strict JSON parsing bounds
  nesting explicitly, the runtime-validation manifest again records helper
  dependencies, and runtime preflight keeps reporting an abandoned task
  failure by class only. asyncio diagnostics that carry an exception are
  logged as `asyncio_unhandled_exception` with the exception class and code
  location only.

### Plugins

- This release carries a broad round of plugin fixes across sources,
  transforms, sinks and retrieval; the ones that change behaviour are listed
  in the upgrade notes above. New: the `azure_content_understanding`
  transform, the `azure_document_intelligence` outputs `fields_field` and
  `metadata_field`, and the `json_explode` option `index_field` (default
  `item_index`). The CSV source decodes the file strictly in binary. The LLM
  transform keeps the one-hour batch-wait default as a floor for a row's
  result, and the Azure and Bedrock batch wait covers the whole batch: the
  budget plus queries × request timeout plus 30 seconds.
- Examples: the `multi_worker`, `multi_worker_showcase` and `join_refused`
  launchers require the `sqlite3` command-line tool and exit 2 with a clear
  message when it is missing.

### Web Composer

- A reply the completion review withholds is shown as a system notice, and the
  withheld text never re-enters the conversation history sent to the model.
- Credential-shaped model reasoning is dropped and recorded as a value-free
  withhold instead of failing the turn. Stored provider-error text is scrubbed
  with the shared credential patterns; existing rows are not rewritten. Redis,
  AMQP and raw-slash URL passwords are not recognised by the shared detector
  and remain a gap.
- The version menu shows the newest 50 versions and marks validated
  milestones. `diff_pipeline` compares against the last validated state
  (`baseline_kind: last_validated`, or `request_start` when there is none).
- A reviewed interpretation slot that a per-query template bypasses is refused
  at staging with the validation code `vague_term_query_override`.
- `batch_stats`, `batch_replicate` and `batch_experiment_compare` are
  available on every install and no longer depend on an operator allowlist.
- The tutorial's Build step is script-only: after the brief is sent, the
  learner can take only the card decisions the script needs.
- A forked session's copy of a model-written file stays model-written (#365).
  Fork copies made before this fix stay VERBATIM; they are not rewritten.
- The skill text change moves `composer_skill_hash`.

### Sharing

- Cancelling a shared-pipeline import or a library fork no longer leaves an
  empty session; the session is archived on cancellation.
- Share tokens are decoded strictly. Every token issued before this release
  still verifies.
- **`elspeth purge` can no longer delete a live share's data.** Shares now
  have their own store at `<payload base>/shares`, on the same mounted volume
  with no new setting. Links created before this release keep working (reads
  fall back to the parent store), but their data stays where it is and remains
  purge-exposed; there is no migration. Never point `purge --payload-dir` at
  `shares/`.
- Copying a share link again keeps its original expiry, shortened if the
  deployment maximum has since been lowered. Once that expiry has passed, the
  request returns 409 `share_link_expired`; share for review again to create a
  new link.
- Library payloads have their own store at `<payload base>/library`. A missing
  payload is reported as `library_payload_unavailable` (republish); see the
  upgrade note above.

### Known limits

- In pooled LLM mode, time a row spends queueing is still unbounded.
- `chromadb` 1.5.5 carries four advisories with no fixed release
  (CVE-2026-45829, CVE-2026-45830, CVE-2026-45831, CVE-2026-45833). All four
  are in the Chroma server, which the image never runs. A separate limitation:
  in Chroma `mode: client`, ELSPETH does not pass its own embedding function,
  so `chromadb` builds the one named in the remote collection's stored
  configuration. Point client mode only at Chroma servers you trust.
- Bedrock's readiness check still requests 32 tokens, so reasoning models may
  fail it.
- Azure OpenAI and Bedrock LLM requests go through provider SDKs and still
  bound each network operation separately rather than the whole request.
- Dataverse sink errors are not yet diverted per row, and reconciliation does
  not normalise decimal or datetime values. The Dataverse 300 s throttle-wait
  budget is not configurable, and the client retries only 429 and 503.
- Textract verify mode does not yet normalise provider-generated `JobId` and
  `NextToken` values.
- An engine retry of a guardrail row re-scans, and re-bills, fields that
  already passed.
- A fork interrupted mid-copy across the upgrade fails closed on retry with a
  modality mismatch. Pipeline `llm`-node output is still recorded VERBATIM
  and has not been checked as a route to model-written prompt text.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.14 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.13 - 2026-11-11

Composer context budget. Long Composer sessions grew until the server or the
model gateway rejected a request for size; the Composer now sheds older
context to fit an operator-set budget, or refuses with a named cause. The
dated entry and package version do not establish qualification, a published
tag or an image. Not run for this work: the PostgreSQL suites, a live
provider, replay of real sessions and end-to-end browser tests.

### Upgrade notes

Two configuration changes are breaking:

- **`ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS` is required.** It has no
  default; the web server will not start without it. Set it to the
  prompt-token limit of the model gateway in front of the Composer. The
  shipped deployment examples carry `200000` as a placeholder.
- **The default of `composer_planner_max_request_bytes`
  (`ELSPETH_WEB__COMPOSER_PLANNER_MAX_REQUEST_BYTES`) is now 960 KiB** (it
  was 2 MiB), and it now also bounds the compose loop, not only the planner.
  A deployment that needs the old value must set it explicitly and raise the
  gateway's body cap to match.

Two optional settings are new: `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_ABOVE`
(default `0.85`) and `ELSPETH_WEB__COMPOSER_CONTEXT_SHED_TO` (default `0.60`),
fractions of the token cap; `SHED_TO` must be below `SHED_ABOVE`.

Other things an operator or client will notice:

- A request that cannot fit is answered with HTTP 422 and
  `context_budget_exceeded` on both the compose loop and the planner. This
  replaces the generic failure previously shown when the planner's
  request-byte ceiling refused a request.
- `composer_skill_hash` changes: the composer skill gains one paragraph
  explaining the counts of omitted earlier messages.
- Composer call records gain a `context_budget` field. Older records without
  it read as "no shedding recorded".
- Existing sessions keep working. A session already over the high mark sheds on
  its next turn, with the omissions recorded.
- No schema epoch changed and no stored data is migrated, reset or rewritten.
  Session epoch 78 and Landscape epoch 50 are unchanged from the previous
  release; this release adds no schema-epoch cutover. Existing 0.8.12 session
  and Landscape stores need no action, and the 0.8.10 cutover guidance below
  continues to apply to older stores. This authorizes no migration, reset,
  restamping or downgrade.

### Composer and audit records

- **The Composer sheds context to fit an operator-set budget.** Before each
  compose-loop and planner provider call, the server removes context in a
  fixed order until the request fits the prompt-token cap and the request-byte
  ceiling: earlier tool results in the current turn, then earlier assistant
  prose, then escape-hatch transcript events, then the oldest earlier user
  requests. The system skill, catalog, tool definitions, current request,
  pipeline state and latest tool round trip are never removed. Shedding starts
  above `SHED_ABOVE` of the token cap, or over the byte ceiling, and continues
  to `SHED_TO`. Both ceilings are judged on the wire bytes of the request as
  sent.
- **A request that cannot fit is refused with a named cause**
  (`context_budget_exceeded`) before any provider call. If only the optional
  reply after staged review cards cannot fit, the turn completes with its
  staged work intact. Users are told when earlier conversation is no longer
  visible to the composer.
- **What was shed is recorded on each budgeted call** in the call record's
  `context_budget` field. A refused reply is recorded as a
  `composer_reply_stage_refusal` audit row holding sizes and fixed names only.
  Advisor and auto-title calls are not budgeted and store a null
  `context_budget`.

### Known limits

- Advisor and review calls are not yet bounded by the context budget
  (dta-au/elspeth#364). In a long session with the advisor enabled, such a
  call can still be rejected by the gateway for size; the advisor is then
  unavailable for that turn.
- Tool-call arguments and thinking blocks count toward the budget but are
  not shed. A turn whose arguments alone cannot fit is refused.
- Token counts are estimated from request bytes, not a tokenizer. The
  bytes-per-token ratio is the recorded `request_wire_bytes` over the
  reported prompt tokens of the session's newest successful budgeted call on
  the same model (failing that, on any model), clamped to 2.0-6.0. Until the
  session has such a call the ratio is 3.0, which over-estimates tokens; this
  includes the first turn of an existing session after the upgrade.
- If the provider still rejects a request for context length, it is recorded
  as before and there is no automatic retry.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.13 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.12 - 2026-11-10

Composer tool remediation. Verification status is recorded in the pull
request. The dated entry and package version do not establish qualification, a
published tag or an image.

### What changed

- **Composer.** Refusals and no-ops go back to the model as tool feedback, not
  to an approval card; approval cards are created only for changes that pass
  admission. Under explicit approval, one composition proposal is pending at a
  time: a response carrying more than one mutation is refused whole
  (`approval_batch_not_atomic`), and a mutation is refused while a composition
  proposal is pending (`approval_proposal_pending`). This contains the defect
  and does not redesign it: auto-commit sessions and blob-only proposals are
  not covered. `diff_pipeline` answers in freeform sessions, transforms can be
  spliced into planner-built pipelines, and an oversized blob read is reported
  as a size refusal (`blob_content_size_limit`). Contradictory and stale
  Composer skill text was corrected in place without restructuring it.
- **Web interface.** The web interface takes the ARGOnite look in light and
  dark themes. The share dialog closes when the active session changes and
  states what a link grants. A pipeline that uses two files with the same
  content under different names or file types is no longer shared for import.
- **Plugins.** New `file_inject` transform: it writes the content of whole
  files, bound as configuration, into row fields. Editing a bound file between
  a run and its resume refuses the resume. In the Composer its content must be
  a file the user uploaded. A file the agent rewrites with `update_blob` is
  now recorded as the agent's file; files rewritten before this release keep
  their old record.
- **MCP server.** File paths authored over MCP are resolved against the
  configured data directory, and a path outside it is refused at admission.
  The installed CLI runs the standalone MCP server under a private supervisor
  that settles the child process on shutdown, failed start and parent death.
- **Landscape.** Creating Landscape tables on PostgreSQL no longer breaks a
  later SQLite initialization in the same process.
- **LLM gateway.** Thinking from an adapter that does not declare `REASONING`
  is refused as upstream-invalid on the first turn; an operator adapter with
  this defect will now fail earlier.
- **Dependencies.** The remaining Python dependency advisories are fixed:
  OpenTelemetry moves to 1.45.2 with the Prometheus exporter at 0.66b1,
  soupsieve to 4.0, Langfuse from SDK 3 to 5.2 and Azure Monitor to
  1.8.12 / b59. The OpenTelemetry SDK and exporter versions are exact pins;
  installs must use the updated lock rather than upgrading the telemetry SDK
  independently.

### Upgrade notes

- Langfuse tracing now requires Langfuse Cloud or a self-hosted server at
  version 4.59.0 or newer; Langfuse SDK 5 no longer supports self-hosted v3 or
  older v4 servers. Upgrade an older server before upgrading ELSPETH. The
  configuration field names remain unchanged. See the
  [Langfuse SDK upgrade guide](https://langfuse.com/docs/observability/sdk/upgrade-path/python-v4-to-v5).
- An MCP client that authors a file path outside the configured data
  directory is now refused. Move the file under the data directory or change
  the configured root.
- A pending approval for a change that is now known to be refused or to be a
  no-op settles as terminal instead of remaining pending.
- Under explicit approval a model response with several mutations is refused
  and the model is asked to send one. Sessions that relied on several
  proposals being staged from one response will see one proposal per turn.
- New refusal codes a client may receive: `approval_batch_not_atomic`,
  `approval_proposal_pending`, `blob_content_size_limit`,
  `proposal_blob_reference_malformed`.
- No schema epoch changed. Existing session and Landscape stores load
  unchanged. Session epoch 78 and Landscape epoch 50 are unchanged from the
  previous release; this release adds no schema-epoch
  cutover. Existing 0.8.10 session and Landscape stores need no action, and
  the 0.8.10 cutover guidance below continues to apply to older stores. This
  authorizes no migration, reset, restamping or downgrade.

### Publication and acceptance

Automatic image publication from main remains held. The 0.8.12 tag and
container publication follow successful required checks and the protected
merge. Operator signing, live-provider acceptance and deployment remain
separate steps.

---

## 0.8.11 - 2026-11-10

This section records changes on the 0.8.11 candidate. It does not establish
qualification, a published tag or an image.

- **A shared link can let recipients import a copy, files included.** The
  "Share inspect link" dialog offers "Let recipients import a copy" (off by
  default) and a link lifespan. The deployment's
  `shareable_link_lifetime_seconds` is now the maximum: a longer lifespan sent
  to the server is refused with 422. Links minted before this release, and
  links without the opt-in, stay view-only (403 on import). Secrets never
  travel. Only files the user uploaded can be shared for import.
- **Shared, published and exported graphs drop the whole uploaded-file
  reference.** A transform's uploaded-file reference and a `blob_rows`
  source's file entries are removed whole and named in the export's redaction
  account; YAML import refuses a leftover fragment with guidance to re-attach
  the file. `POST /api/sessions/{id}/state/yaml` accepts
  `inline_blob_bindings` and `source_blob_rows` to re-attach files, and
  `sink_path_bindings` to re-base sink paths; sink paths are not exported and
  must be set after import.
- **Known cost: share snapshots and frozen files are not reclaimed.** Every
  share, and every file frozen into an import link, stays on disk after the
  link expires. Reclamation is tracked in
  [#356](https://github.com/dta-au/elspeth/issues/356).
- **Accepted gaps in import.** A process that dies mid-import can leave a
  half-built "Copy of …" session for the recipient to delete, and a deliberate
  retry after a network failure can create a second copy.
- **The LLM gateway carries thinking blocks through tool loops.** Assistant
  messages accept `thinking_blocks`, and thinking an adapter reports is
  returned on the response message in the same shape. Replayed thinking to an
  adapter without the `reasoning` capability is refused with
  `capability_unsupported`. The reference image's `adapter-fingerprint` label
  changes accordingly.

## 0.8.10 - 2026-11-09

This entry records the Composer performance remediation and the fixes landed
with it on the 0.8.10 candidate. The dated entry and package version do not
establish qualification, a published tag or an image.

### Upgrade notes

0.8.10 changes neither schema epoch, so the 0.8.9 cutover guidance continues to
apply unchanged. Session epoch advances from 77 to 78;
Landscape advances from epoch 49 to 50. The combined package retains committed
graph-review authority over immutable graph snapshots and adds durable quota
custody, aggregate container storage, rate-limit policy binding and run
provider-attempt evidence.
Preserve epoch-75 stores, both distinct epoch-76 predecessors, epoch-77 session
stores and epoch-49 Landscape stores with compatible prior application access;
configure an explicitly new epoch-78 target and an explicitly new epoch-50
Landscape target. An existing epoch-78 session store and epoch-50 Landscape
store qualified for 0.8.9 need no action. Older readers ignore those completion
blockers or cannot admit the new quota shape. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments; they
cannot share session stores or replicas.

- Remove any `none` value from the three composer reasoning-effort settings
  before upgrading; startup refuses it.
- A derived gateway adapter must declare `reasoning` (and translate the hint)
  to serve ELSPETH's composer. Re-run the conformance kit against the derived
  image.
- Behind a chat-completions-only gateway, do not give the composer or advisor a
  GPT-5.4+-style model alias: with tools and the hint, LiteLLM bridges such
  names to `/v1/responses`, which the gateway does not serve, and the request
  fails.
- Some models accept a temperature only with reasoning disabled (for example
  OpenAI GPT-5.1/5.2). On those routes leave `ELSPETH_WEB__COMPOSER_TEMPERATURE`
  unset.
- `deploy/compose` and `deploy/linux-systemd` boot on the `gpt-5.5` default,
  which is now hinted at the code defaults (`low` discovery, `high` candidate,
  `medium` advisor). No latency measurements exist for those surfaces yet.
- Operators who relied on an editable checkout's `.env` being loaded from
  another working directory must now start from that directory or pass
  `--env-file`.

### What changed

- **Composer and advisor must be reasoning models.** Every composer-plane
  request (compose loop, planner, escape hatch and advisor) carries a
  reasoning-effort hint, and a model, provider or gateway that cannot honour
  the hint refuses the request instead of running it unhinted.
  `ELSPETH_WEB__COMPOSER_DISCOVERY_REASONING_EFFORT`,
  `ELSPETH_WEB__COMPOSER_CANDIDATE_REASONING_EFFORT` and
  `ELSPETH_WEB__COMPOSER_ADVISOR_REASONING_EFFORT` accept `low`, `medium` or
  `high`; `none` is refused at startup.
- **LLM gateway.** The inbound Chat Completions subset accepts
  `reasoning_effort` (`low`, `medium` or `high`). A request carrying the hint
  to an adapter that does not declare the new `reasoning` capability is
  refused with `capability_unsupported` before any upstream call. The
  reference image's `adapter-fingerprint` label changes accordingly.
- **Composer performance remediation.** Proposals, the `set_pipeline` schema
  and fixed tool definitions are verified once; plugin summaries, proposal
  lists and review cards read once per request; advisory validation shares a
  brief memo that durable review records never read; and operation streams
  authorize on one connection. Every composer LLM call record carries request
  byte sizes per component. Approval binding shares the cached runtime
  manifest with run start, and the transform executor reads the recorded
  input hash. Draft hashes, canonical pipelines and recorded hashes are
  byte-identical.
- **The frontend holds Run while work settles.** Run and Retry are held, with
  a short status line, while a compose turn, a proposal decision, a resolve or
  validation is still in flight.
- **`.env` discovery follows the working directory.** Discovery now starts
  from the current working directory, as documented. `--env-file` and
  `--no-dotenv` are unchanged.
- **Dependencies.** Security updates move filelock to 4.2.1, litellm to
  1.102.2, oauthlib to 4.0.1 and virtualenv to 21.14.5; the remaining
  OpenTelemetry and virtualenv advisories are resolved in 0.8.12.

### Publication and acceptance

These notes describe the 0.8.10 source package. Final-head CI and the protected
merge remain required; this entry does not establish a published tag or image.
Automatic image publication from main remains held. The 0.8.10 tag and container
publication follow successful required checks and the protected merge.
Operator signing, live-provider acceptance and deployment remain separate steps.

## 0.8.9 - 2026-10-21

This release combines the Composer work developed under 0.8.7, Azure Container
Apps work developed under 0.8.8, and engine and runtime improvements developed
under 0.8.9.

### Upgrade notes

Session epoch advances from 77 to 78; Landscape advances from epoch 49 to 50.
The combined package retains committed graph-review authority over immutable graph snapshots
and adds durable quota custody, aggregate container storage, rate-limit policy
binding and run provider-attempt evidence. Preserve epoch-75 stores, both distinct epoch-76
predecessors, epoch-77 session stores and epoch-49 Landscape stores with compatible
prior application access; configure an explicitly new epoch-78 target and an
explicitly new epoch-50 Landscape target. Older readers ignore those completion
blockers or cannot admit the new quota shape. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments; they
cannot share session stores or replicas.

### Changes that need action

- **Quota API quantities are decimal strings** over the positive
  signed-64-bit range; request bodies still accept exact JSON integers through
  `2**53-1`, while larger values require strings. API consumers must adapt
  response parsing.
- **Forwarded client addresses are trusted only from explicit numeric
  `trusted_proxy_hosts`;** the default trusts no forwarding headers. Proxy
  deployments must configure their actual connecting peers. The Compose
  host-nginx bundle binds port 8451 to loopback and supplies its bridge
  gateway explicitly; existing networks need recreation to change their IPAM
  settings, and named data volumes must be preserved.
- **Shared request limits bind their durable policy.** A replica with a
  different configured cap refuses admission while the shared bucket remains
  active; configuration changes take effect after its expiry.
- **Web execution refuses local SQLite database sinks and persistent Chroma
  sinks, retrieval and collection probes,** because their library-owned files
  cannot obey byte reservations. Existing graphs using those modes must
  change; standalone CLI plugin behavior is unchanged.
- **Azure Container Apps enforces authenticated PostgreSQL TLS settings.**
  Startup and deployment doctor require one explicit `sslmode=verify-full` and
  one `sslrootcert`, either `system` or an absolute CA-file path. Existing
  insecure ACA configurations must be corrected before using this version.
- **Composer and advisor protection uses Azure Prompt Shields.** Each role has
  an independent Azure AI Content Safety configuration. Missing configuration,
  blocked input or unavailable inspection refuses dispatch. Unsupported
  authoring input returns `prompt_guard_unsupported_input` with status 422;
  guard service failures retain status 503.
- **Exported row-call and operation-call records add nullable
  `returned_model`;** consumers enforcing a closed export shape must admit
  this field.
- **Advisor checkpoint budgeting relaxes the previous input cost bound;**
  calls may cost more or take longer.
- **`_sync_list_blobs` is no longer re-exported** by
  `elspeth.web.composer.tools`; code using the private facade path must update
  its import.

### What else changed

- **CSV sink retention.** Opt-in `require_all_rows`, `include_audit_context`,
  `include_error_reason` and `include_disposition_reason` let a CSV sink
  require retention and carry verified audit context; these options require a
  supporting runtime beginning with 0.8.9. See
  [CSV required-row retention](docs/runbooks/csv-required-row-retention.md).
- **LLM transforms.** Output fields can explicitly admit null
  (`nullable: true`), named `input_checks` and `result_checks` run before and
  after model requests, and multi-query structured outputs can use an explicit
  `structured_output_prefix`.
- **New `batch_duplicate_annotator`** and the expression helpers
  `starts_with`, `word_count` and `decimal_within`.
- **Landscape retains provider-attempt and returned-model evidence,** and
  configured container quotas are provisioned before serving.
- **Composer correctness and recovery.** Provider request rejections retain
  safe, actionable reasons; the planner can read a complete authorized
  attachment with `read_attachment`; native thinking survives tool
  continuations intact; and advisor reviews receive the complete available
  visible conversation evidence.
- **Azure Container Apps.** First-install instructions can be rehearsed
  offline. Offline rehearsal does not establish cloud deployment, guard health
  or provider access.

### Publication and acceptance

These notes describe the 0.8.9 source package. Final-head CI and the protected
merge remain required; this entry does not establish a published tag or image.
Automatic image publication from main remains held. The 0.8.9 tag and container
publication follow successful required checks and the protected merge.
Operator signing, live-provider acceptance and deployment remain separate steps.

## 0.8.6 - Candidate (Composer correctness and recovery)

- **Dependent queries can run in one LLM node.** `query_input_mode: ordered`
  lets explicitly bound later queries read earlier validated outputs. It
  requires uniquely named list-form queries and `pool_size: 1`. See
  [ordered LLM queries](docs/guides/ordered-llm-queries.md).
- **Final replies use the existing bounded review.** Unadmitted prose is
  retained privately while trusted saved-progress and blocker text is shown.
  Reply admission does not clear graph, pending-review or execution blockers.
- Also in this candidate: a local failure-route visibility toggle on the
  graph, bounded blob inspection with continuation, operation outcomes that
  survive refreshes, and the [YAML guide](docs/guides/yaml-authoring.md).

Session epoch advances from 75 to 76; Landscape remains at epoch 49. Committed
graph-review facts now govern effective completion status without rewriting
immutable graph snapshots or invalidating pending proposal bases. Older readers
ignore these facts, so 0.8.5 and 0.8.6 cannot share session stores or replicas.
Preserve epoch-75 stores and their compatible prior application; configure an
explicitly new epoch-76 target for this candidate. This authorizes no migration,
reset, restamping or downgrade. Drain and isolate old/new deployments rather
than relying on compatibility keys to evict existing replicas automatically.

These notes describe source changes. Focused checks and source review do not
establish final exact-head or PostgreSQL qualification, live provider acceptance,
operator signature clearance, release tagging or deployment. Automatic image
publication from main remains held. The 0.8.6 tag and container publication follow
successful required checks and the protected merge.

## 0.8.5 - LLM compatibility and Composer recovery

- **Omitted LLM temperature uses the provider default.** Common source and
  transform configurations now omit temperature when absent or explicitly
  null. Previously, non-Azure configurations implicitly sent `0.0`. Set
  `temperature: 0.0` explicitly to retain that request where supported.
  Explicit numeric settings remain unchanged; unsupported settings are
  refused without silently stripping them or retrying with different sampling.
- Also in this release: tutorial execution uses the same execution obligation
  and lease as the normal execute route, the 1,024 character per-line caps are
  removed from interpretation and source-artifact review content, and
  shared-sink routes are easier to inspect.

Session epoch 75 and Landscape epoch 49 are unchanged. Existing unsupported
stores remain preserved and refused; this release does not authorize migration,
reset or downgrade. Ordered dependent LLM queries and the quarantine/discard
visibility toggle are separate 0.8.6 work and are not included.

## 0.8.4 - Unreleased (Restricted SQL and credential lifecycle hardening)

An unreleased source candidate. Live PostgreSQL analysis has a restricted
language and database profile (see the
[analysis guide](docs/guides/landscape-mcp-analysis.md)); logout revokes the
bearer family and password changes advance its credential generation; and
Compose separates runtime and schema ownership.

**Store compatibility.** Session epoch 75 combines authentication families and
bound tickets with graph recovery. Session epoch 72 adds durable Composer jobs
and ingress bindings in the preceding candidate. Landscape epoch 49 remains unchanged.
A Landscape database already at epoch 49 remains usable if its complete schema
matches current admission. Qualification uses explicitly new compatible stores.
Unsupported session, Landscape and local-auth stores are preserved and refused
before incompatible writes. Do not migrate, recreate, delete or restamp them.

## 0.8.3 - Unreleased (Archive recovery and Composer HTTPS progress candidate)

An unreleased source candidate. Session archive and cleanup recover on
filesystems without no-replace rename; the tracked LLM gateway accepts a
64,000-token completion allowance; the Web Composer delivers live progress
over an authenticated server-sent event subscription; and the Composer chat
drops its "Auto-apply on" chip and the "Create source" offer.

**Store compatibility.** Session epoch 74 adds immutable graph parks and
operation-bound recovery checkpoints. Session epoch 72 adds durable Composer
jobs and ingress bindings in the preceding candidate. Landscape epoch 49
remains unchanged. A Landscape database already at epoch 49 remains usable if
its complete schema matches current admission. Unsupported session, Landscape
and local-auth stores must be preserved and refused before incompatible
writes. Do not migrate, recreate, delete or restamp an existing store to
satisfy this candidate; select a separately provisioned new target.

## 0.8.2 - Unreleased (Bounded validation and release-check hardening)

An unreleased source candidate. Composer validation keeps resource use
bounded, and release checks verify eligible PR-only evidence through merged
lineage.

- **Reference joins reject expressions and values that can exhaust memory.**
  Materialized reference outputs have a 64 MiB canonical-byte limit in addition
  to the existing cell limit, and output expressions that can amplify text are
  refused. Pipelines using these patterns must reduce retained values or
  simplify their output expressions before running.
- **Runtime dependencies exclude two vulnerable versions.** The base install
  requires fsspec 2026.6.0 or newer (CVE-2026-104851). The LLM, Web UI and
  all-feature extras require multidict 6.9.1 or newer, below version 7
  (CVE-2026-104874).

**Upgrade and publication notes.** Session epoch 71 and Landscape epoch 49
are unchanged from 0.8.1; this release adds no schema-epoch cutover. Installations
still on 0.8.0 must follow the paired database recreation described in the
[0.8.1 notes](#081---2026-09-10-replica-recovery-and-deployment-hardening) and
[cutover runbook](docs/runbooks/staging-session-db-recreation.md). These notes
describe source changes, not a published image. An earlier GHCR publishing
attempt was denied with `write_package`; this candidate does not establish
registry access or publication. Confirm a published tag or digest for the
intended commit before using container installation instructions.

## 0.8.1 - 2026-09-10 (Replica recovery and deployment hardening)

Replica recovery, declared data contracts and deployment hardening.
PostgreSQL-backed replicas share Composer progress, run events, WebSocket
tickets and rate budgets, and an admitted run can recover after a replica is
lost. Transform outputs use a contract declared before the first row
(ADR-050) and a template sees only its declared fields (ADR-051). The release
also adds workflow governance (approval, review, a shared library and
per-person quotas, off by default), a standalone audit-export verifier and
the `azure_ai_search` and `batch_rank` plugins.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 53
to 71, and Landscape `SQLITE_SCHEMA_EPOCH` advances from 38 to 49.
Session epoch 71 removes mode-specific operation state and adds mode-neutral
durable receipts for session fork and state revert. Earlier Sessions stores
must be recreated; there is no compatibility reader or in-place migration.
A Landscape store created from an earlier 0.8.1 pre-release build at epoch 46
is refused at startup; recreate it. These changes share one paired cutover;
the intermediate ACA epochs are not a separate deployment requirement.

ELSPETH does not migrate either predecessor database in place before 1.0.
Archive or export required evidence, stop the old service, recreate stale
session and Landscape stores, then install 0.8.1. Session databases below
epoch 71 (including epoch 70) and Landscape databases below epoch 49 must be
recreated together.
Startup accepts an empty database or an existing database matching the exact
current schema epoch (session 71, Landscape 49); these are not minimum versions.
Preserve `data/auth.db` and follow the account re-admission guidance in the
[session DB reset runbook](docs/runbooks/staging-session-db-recreation.md).
Do not roll older code back over the recreated databases; keep the service
drained and repair this release forward.

### Breaking and operator-visible changes

- **Pipeline operations require a live deployment-wide `user` role.** An
  authenticated active human must also hold this grant to author, execute,
  replay, cancel, or obtain progress tickets; administrator status alone does
  not grant workload access. Grant the appropriate workload role when
  admitting users. See the [identity guide](docs/guides/identity-providers.md).
- **Transform outputs declare, sources infer-and-lock (ADR-050).** Recorded
  transform output contracts and dependent contract/prompt hashes change.
  Resuming an older run fails with `FrameworkBugError` at the first node whose
  recorded type differs. There is no compatibility shim.
- **Azure AI Search retrieval is its own transform (breaking).** The
  `azure_search` provider is removed from `rag_retrieval`, which now serves
  Chroma only: YAML that used `provider: azure_search` must move to the new
  `azure_ai_search` plugin, and `managed_identity_client_id` is now
  `client_id`. Web-authored pipelines reach a search service only through an
  operator profile declared in the new `ELSPETH_WEB__AZURE_SEARCH_PROFILES`
  setting, whose `indexes` pin is mandatory (`"any"` is the explicit opt-out).
  See the
  [environment reference](docs/reference/environment-variables.md#azure-ai-search).
- **Enabled audit exports must state `signing_mode`;** deployments can set
  `authentication_policy: required` to reject unsigned export configuration.
  `elspeth audit-export verify` independently re-derives signed JSON exports
  and portable CSV bundles and refuses unsigned evidence by default.
- **Composer LLM steps always carry both prompts.** Composer validation
  rejects an `llm` node without a `system_prompt`
  (`llm_system_prompt_missing`) or without a user prompt
  (`llm_user_prompt_missing`). Existing Composer sessions whose LLM step has
  no system prompt now fail validation. YAML pipelines are unaffected.
- **Azure reasoning deployments.** Set `temperature: null` on LLM nodes using
  those deployments so Azure does not reject their row calls.
- **New settings.** `ELSPETH_WEB__USER_SECRETS_ENABLED=false` disables
  user-scoped secrets end to end. `ELSPETH_WEB__EXECUTION_RATE_LIMIT` controls
  the external-call rate for web-executed pipelines; the default remains 60
  calls per minute per service. The default `server_secret_allowlist` gains
  `AWS_BEARER_TOKEN_BEDROCK`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and
  `AWS_SESSION_TOKEN`.
- **Finite file sources can opt into recovery from sealed input.** Set
  `snapshot_for_resume: true` on a single `csv` or `json` source before the
  original live run. See the
  [resume runbook](docs/runbooks/resume-failed-run.md).
- **The "Save for review" gesture is renamed "Share inspect link".** Only the
  visible name changes.
- **Web fetches refuse more address ranges by default,** including the IPv6
  unspecified address and IPv4-embedding and special-purpose ranges.
- **Failure handling.** A failed coalesce group no longer ends a healthy run
  with exit 4, and `union_collision_policy: fail` no longer ends the run on a
  collision. Failure reasons identify the check without copying row values.
- **Known limit: one local-file sink write of more than about 12,600 rows
  still stops the run.** The json, csv, text and document sinks record every
  row's ordinal in the write's recovery evidence, which is capped at 64 KiB.

### Configuration changes to check before upgrading

These checks have no compatibility path or deprecation window. Some previously
delivered rows; others failed later, left undecided tokens, or recorded false
contracts.

| Configuration | Required action or new behavior |
| --- | --- |
| Header-spelled declarations, options, or targets | Use the final field name carried by the row. Proven aliases are refused at validation; unproven aliases route rows or fail the sink. Do not re-create an alias while its renamed field remains present. Genuine literal renames such as `{Name: Name}` remain supported. |
| Undeclared template reads or tests | Declare the fields in `required_input_fields`; RAG also declares `query_field`. Static refusals and render failures enforce the same projection. A field-scoped prompt shield requires a provable list; otherwise use `fields: all`. |
| Computed template keys, including `row.source_row[k]` | These require the explicit whole-row opt-out `required_input_fields: []`. |
| Row object methods, reserved attributes, or calls on row data | Use filters, `dict(row)`, or item access for reserved-name columns. `[]` does not enable row object methods or calls on row data. |
| Whole-row single-query prompt with no declaration | Add an appropriate declaration. Omitted declarations expose no fields. |
| Multi-query variables named `source_row` or a mapping method | Rename the variable to avoid ambiguity with the query mapping API. |
| Batch `output_mode: passthrough` without the one-row-per-input capability | Use `output_mode: transform` or an eligible plugin such as `batch_rank`. Incidental one-to-one output from `batch_replicate` or `batch_outlier_annotator` does not qualify. |
| Unknown template filters/tests or invalid `truncate` literals/arguments | Correct them before validation, including conditional and dynamically named filter/test forms. Overflowing numeric literals are refused. Row-dependent checks remain per-row. |
| LLM schema types incompatible with bound outputs | Match the bound output type; usage mappings/null require `any`. A downstream consumer of a `number` output must use `float`, not `int`, including integral answers. |
| Created-field declaration incompatible with its emitted value | Correct the declaration or value. For example, `json_explode` declaring `page: int` routes a string element instead of recording it as an integer. |
| Expression that can return a set | Use a list. Set membership and `len({...})` remain valid when the set is consumed in place. Previously, reference joins could emit unordered lists while value transforms crashed. |
| Union coalesce with certainly incompatible branch types | Declare compatible types on every branch or use distinct field names; validation reports `coalesce_union_type_incompatible`. |
| `union_collision_policy: fail` with a certain collision | Choose `first_wins`, `last_wins`, `merge: nested`, or `select`. Data-dependent collisions fail the group and let the run continue. |
| `field_mapper` with `strict` | Remove the option; either value previously changed nothing. Every mapping source is required, and missing unproven fields route through `on_error` as `missing_field`. |
| CSV wider than 1,024 columns under an observed/flexible schema | Use `mode: fixed` and declare every column. Header read now refuses unsupported inference before abandoning quarantined rows. |

---

## 0.8.0 - 2026-09-07 (Unified lineage and production hardening)

0.8.0 unifies ELSPETH's group-lineage and settlement model while carrying
forward the production-path hardening prepared after 0.7.1. It adds
scope-bound collectors, first-class document and multimodal primitives,
stronger Composer data contracts and reader-focused review surfaces, a
contributor-focused repository and Composer training package, and critical
security and recovery fixes.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 35
to 53. Epoch 36 adds retryable blob-deletion cleanup; later epochs add the
multi-replica coordination substrate, the pluggable-SSO identity substrate
and shareable blob-read admissions. Some of the coordination tables (run-start
permits, cross-replica websocket tickets, rate-limit state and bounded cleanup
claims) are schema only: no production writer exists yet.
Landscape `SQLITE_SCHEMA_EPOCH` advances from 29 to 38. Epochs 34 and 35 make
lineage frames and paths the sole lineage truth, and epoch 38 gives
`scheduler_events` an auto-incrementing `seq` primary key that is the
authoritative replay order.

ELSPETH does not migrate either predecessor database in place before 1.0.
Archive or export required evidence, stop the old service, recreate stale
session and Landscape stores, then install 0.8.0. A Landscape database below
epoch 38 is not current for 0.8.0 and must be recreated. Do not roll older code back over
the recreated databases; keep the service drained and repair this release
forward.

**Breaking operator setting rename:** `ELSPETH_WEB__TUTORIAL_LLM_PROFILE`
becomes `ELSPETH_WEB__DEFAULT_LLM_PROFILE`, and `WebSettings.tutorial_llm_profile`
becomes `default_llm_profile`. The setting never designated a tutorial-owned
profile; it names the deployment's standard profile, which the first-run
tutorial happens to use. There is no compatibility alias, so any deployment
setting the old variable must change its environment before upgrading, and the
protected AWS acceptance env-var contract moves with it or the scenario binding
hash no longer matches the deployed task definition. Leaving
`default_llm_profile` unset is a supported degraded-readiness state — ordinary
pipelines and explicit profile authoring remain available while the first-run
tutorial reports that no standard profile is configured — but a default that
names an unconfigured profile is rejected at startup.

**Breaking API rename:** `WebLLMProfileSettings` becomes `LLMProfileSettings`
and `RuntimeWebLLMProfile` becomes `RuntimeLLMProfile`, with the alias and
secret-reference regexes promoted to public `PROFILE_ALIAS_PATTERN` and
`SECRET_REF_PATTERN`. No compatibility aliases or re-exports remain.

### Removed or changed behaviour

- **Bearer tokens from the legacy `oidc` and `entra` providers are held to the
  same envelope as an ID token:** `exp`, `iat`, `iss`, `sub` and `aud` are all
  required, with a 60-second clock-skew allowance, so a provider that omits
  `iat` or `sub` from its access tokens is refused where it was accepted
  before. The header-driven bearer decoder is removed.
- **The Cognito access-token mode (`oidc_audience_claim="client_id"`) is
  removed and refused at startup;** Cognito registers as a confidential client
  through the SSO profile.
- **Composer pipeline recipes are removed:** the `list_recipes` and
  `apply_pipeline_recipe` tools and the five bundled recipe templates.
  Pipeline structure is authored by the planner through `set_pipeline` and the
  graph-mutation tools.
- **Web Textract authoring uses operator document profiles (ADR-036).** Web
  deployments grant document locations through the operator-declared
  `aws_textract_profiles` settings section. CLI/YAML `bucket_field` pipelines
  are unchanged.

### Major changes

- **Deployment profiles.** The release adds Docker Compose/PostgreSQL and
  native Linux systemd bundles, retains the AWS ECS acceptance controller, and
  adds a provider-neutral `elspeth doctor` for deployment readiness checks. A
  new AWS stack comes from the tracked AWS ECS Terraform cold-install package;
  the Azure Container Apps Bicep bundle ships in
  `deploy/azure-container-apps/`.
- **One durable lineage model.** Forks, expansions and barriers share typed
  lineage-frame paths, and new `scopes:` and `collectors:` configuration
  closes expansion groups under explicit `require_all` or `best_effort`
  policy. Correlated `row_union` barriers are first-class Composer topology.
- **Document and multimodal transforms.** `pdf_rasterize`, `blob_json_expand`,
  `blob_text_expand` and `reference_join` are added, and LLM sources and
  transforms support typed structured output.
- **Pluggable single sign-on and one identity substrate.** Every login, local
  or SSO, resolves to one `identities` row that carries admission and quota.
- **Landscape coordination.** Custody, liveness and takeover decisions read
  the Landscape database's clock (ADR-047). A Landscape mutation carries the
  authority it is written under (ADR-048): the run-lifecycle, sink-effect,
  checkpoint and audit-export verbs take a required `CoordinationToken`. This
  model is not complete in 0.8.0: the data-flow, execution and scheduler
  repository families still write under a plain run id, and completion is
  targeted for 0.8.1.
- **Critical fixes** include: blob deletion cleanup remains retryable after
  metadata commit, every token reaches a lifecycle answer when a run dies
  (ADR-038), and generated multiline text is no longer silently discarded
  (ADR-039).

---

## 0.7.1 - 2026-07-23 (Recoverable effects and Composer proposal-validation coverage)

0.7.1 makes both pipeline publication and web authoring recoverable. It adds a
durable external-effect protocol for built-in sinks and audit exports, closes
the largest guided/freeform Composer capability gaps for complex DAGs, and adds
the supported AWS ECS deployment profile. The notes below intentionally cover
only release-level changes and critical correctness or security fixes.

**Breaking pre-1.0 schema cutover:** `SESSION_SCHEMA_EPOCH` advances from 26
to 35, guided checkpoints advance from schema 7 to 10, and Landscape
`SQLITE_SCHEMA_EPOCH` advances from 22 to 29. ELSPETH does not migrate either
predecessor database in place before 1.0. Archive or export required evidence,
stop the old service, recreate stale session and Landscape stores, then install
0.7.1. Do not roll older code back over the recreated databases; keep the
service drained and repair this release forward.

- **Durable, replay-safe external effects.** Built-in file, object, database,
  Dataverse, and Chroma sinks reserve and persist an immutable publication
  plan before external publication, fence the active worker, and reconcile
  uncertain outcomes before retrying. Audit exports use the same effect
  coordinator. Operators resume a recovered export with
  `elspeth export-resume <run-id> --execute`; see the
  [sink-effect recovery runbook](docs/runbooks/sink-effect-recovery.md).
- **Shared Composer proposal and validation contract.** Guided-staged
  authoring covers seven of nine maintained parity fixtures through the
  shared proposal and validation contract used by freeform and guided-full
  authoring.
- **Supported AWS ECS runtime profile.** See the
  [AWS ECS deployment runbook](docs/runbooks/aws-ecs-deployment.md).
- Also: durable Composer operations, a principal-bound web plugin policy, and
  first-class structural queues and text source and sink endpoints.

## 0.7.0 - 2026-07-09 (LLM-primary guided pipeline creation)

Guided pipeline creation becomes LLM-primary: each stage of a pipeline
(source, sink, transforms, then the final wiring) is driven by a language
model, and the flow ends at a wiring stage gated by an advisor sign-off. The
untagged 0.6.1 maintenance line is folded into this release.

- **The web session database and Landscape audit database both reset on
  upgrade.** `SESSION_SCHEMA_EPOCH` advances to 26 and `SQLITE_SCHEMA_EPOCH`
  advances to 22. Before first start on 0.7.0, stop the service, archive and
  remove `data/sessions.db` plus sidecars and the configured Landscape audit
  DB plus sidecars, then restart so both schemas are recreated. `data/auth.db`
  is separate, so local user accounts survive.
- **Ship a frontend dist rebuilt from this release's source.** The web UI is
  served from `src/elspeth/web/frontend/dist/`, which is built out of band
  (`cd src/elspeth/web/frontend && npm run build`).
- **CLI/MCP audit database defaults consolidate under `data/`.** Ad-hoc CLI
  and MCP Landscape defaults now point at `data/audit.db` instead of the older
  `state/audit.db` path.
- **Key Vault `vault_url` is restricted to approved Azure endpoints**
  (`*.vault.azure.net`), with an optional exact-URL pin via
  `ELSPETH_KEYVAULT_ALLOWED_VAULT_URLS`.

---

## 0.6.0 - 2026-06-20 (cross-process multi-worker run coordination)

Multiple cooperating processes on one host may operate against a single run
backed by one WAL SQLite audit database: one leader and any number of
claim-only followers attached through the new `elspeth join` entry point
(ADR-030).

- The audit database schema epoch advances to 21; operators delete the prior
  database before first run on this version.
- The web session database also resets on upgrade: its schema epoch advances
  to 19 and it is not migrated in place. Before first start on 0.6.0, stop the
  service, back up and remove `data/sessions.db` (and its `-wal`/`-shm`
  sidecars), and restart. `data/auth.db` is a separate file, so local user
  accounts survive the reset.
- Ship a frontend dist rebuilt from this release's source.

---

## 0.5.4 - 2026-06-20 (maintenance fixes folded into 0.6.0)

Maintenance fixes that shipped as part of the 0.6.0 release rather than as a
standalone 0.5.4 tag.

---

## 0.5.3 - 2026-06-08 (RC-5.3 — Correctness, Audit Integrity, and Release Gating)

A correctness and hardening release on top of the RC-5.2 composer train:
operator-set sampling, a release pipeline in which images cannot publish ahead
of their required checks, the orchestrator decomposition and a broad body of
audit-integrity, trust-tier and output-contract fixes. No schema migrations
are introduced. The advisor is now mandatory, so a composer session can no
longer run un-reviewed. The Docker base moves from `python:3.12-slim` to
`python:3.13-slim`.

---

## 0.5.2 - 2026-05-19 (RC-5.2 — Guided Composer, Durable Progress, and Recovery UX)

The large Web Composer release train: the guided-mode wizard, composer
progress persistence, manifest-keyed redaction, interpretation review and
frontend recovery UX.

- The session database requires recreation (stop the service, archive the old
  `sessions.db`, restart), and the session DB and Landscape audit DB are reset
  together on schema cutover.
- `chromadb`, `html2text` and `beautifulsoup4` are mandatory dependencies; the
  `web` and `rag` extras were retired.

---

## [0.5.1] - 2026-05-11 (RC-5.1 — Composer Correctness, Validator Hardening, and Audit-Integrity Coverage)

A correctness and assurance follow-up to RC-5: Web Composer authoring-loop and
validation hardening, the `identity_node_advisory` validator, and `data_dir`
resolved to an absolute path at validation time.

## [0.5.0] (RC-5 — Web UX Composer + Systematic Hardening)

The web application platform for chat-first pipeline composition: three-provider
authentication, session management with versioning, blob storage, secret
management, background pipeline execution with WebSocket progress and a React
frontend. Also the sink failsink pattern and the pipeline composer MCP server.

## [0.4.1] (RC-4.1 — RAG Ingestion Pipeline)

RAG ingestion: ChromaSink for vector store population, pipeline `depends_on`
for run sequencing, commencement gates and readiness contracts on retrieval
providers.

## [0.4.0] (RC-4.0 — Plugins, Contracts, and Correctness)

Dataverse and RAG retrieval plugins, output schema contract enforcement and
the audit provenance boundary. Field normalization became mandatory (the
`normalize_fields` toggle was removed from `CSVSource`, `AzureBlobSource` and
`DataverseSource`), and ChaosLLM, ChaosWeb and ChaosEngine moved to the
external `errorworks` package.

## [0.3.4] (RC-3.4 — Systematic Hardening)

A hardening sprint with no new features: audit integrity, deep immutability,
construction-time validation and exception hygiene.

## [0.3.3] (RC-3.3 — Architectural Remediation)

A remediation sprint driven by full architecture analysis: audit integrity
hardening, layer enforcement, LLM plugin consolidation and the
orchestrator/processor decomposition.

## [0.3.0] - 2026-02-22 (RC-3.2)

Schema contracts, declarative DAG wiring, `PipelineRow` and strict typing at
audit boundaries. The gate plugin subsystem was removed (routing is
config-driven only) and all Alembic migrations were deleted.

## [0.1.0] - 2026-02-02 (RC-2)

Initial release candidate. Core SDA pipeline engine with audit trail,
plugin system, and CLI.

## Historical Changelogs

The root changelog is the visible release-history document. Earlier RC-1 and
RC-2 fragment files were removed during the repository cleanout because their
useful history is represented here and in git history.

<!-- Comparison links — tags created at release time -->
[0.5.1]: https://github.com/dta-au/elspeth/compare/v0.5.0-rc5.0...v0.5.1-rc5.1
[0.5.0]: https://github.com/dta-au/elspeth/compare/v0.4.1-rc4.1...v0.5.0-rc5.0
[0.4.1]: https://github.com/dta-au/elspeth/compare/v0.4.0-rc4.0...v0.4.1-rc4.1
[0.4.0]: https://github.com/dta-au/elspeth/compare/v0.3.4-rc3.4...v0.4.0-rc4.0
[0.3.4]: https://github.com/dta-au/elspeth/compare/v0.3.3-rc3.3...v0.3.4-rc3.4
[0.3.3]: https://github.com/dta-au/elspeth/compare/v0.3.0-rc3.2...v0.3.3-rc3.3
[0.3.0]: https://github.com/dta-au/elspeth/compare/v0.1.0-phase1...v0.3.0-rc3.2
[0.1.0]: https://github.com/dta-au/elspeth/releases/tag/v0.1.0-phase1
