# Changelog

All notable changes to ELSPETH are documented here. The current release is
recorded in full. Older entries, back to 0.8.18, are summarised: each keeps
what the release was and what an upgrader still needs (upgrade actions,
breaking changes, schema-epoch cutovers, required or renamed settings and
removed features). [Earlier releases](#earlier-releases) are linked at the end.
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

## Earlier releases

The entries for 0.8.17 and earlier, with their upgrade notes, are in the
[changelog at the 0.8.19 tag](https://github.com/dta-au/elspeth/blob/v0.8.19/CHANGELOG.md).
