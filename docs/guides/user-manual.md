# ELSPETH User Manual

This manual covers day-to-day use of the ELSPETH CLI and Web Composer for
building and running auditable pipelines.

## Table of Contents

1. [Getting Started](#getting-started)
2. [Environment Configuration](#environment-configuration)
3. [CLI Commands](#cli-commands)
4. [Running Pipelines](#running-pipelines)
5. [Viewing Available Plugins](#viewing-available-plugins)
6. [Explaining Pipeline Results](#explaining-pipeline-results)
7. [Managing Storage](#managing-storage)
8. [Resuming Failed Runs](#resuming-failed-runs)
9. [Health Checks](#health-checks)
10. [Examples](#examples-walkthrough)
11. [Web Composer](#web-composer)

---

## Getting Started

### Installation

Install Python 3.14 and `uv`, then synchronize the locked source
checkout:

```bash
git clone https://github.com/dta-au/elspeth.git
cd elspeth
uv sync --frozen --all-extras
source .venv/bin/activate
```

### Verify Installation

```bash
elspeth --version
elspeth --help
```

---

## Environment Configuration

See [Environment Variables Reference](../reference/environment-variables.md) for the complete list of supported variables, including LLM provider keys, Azure service credentials, and security settings.

**Quick start:** Create a `.env` file if you want local environment-based configuration, then fill in the required keys. By default ELSPETH loads the `.env` of the folder you start it in and prints its path to stderr. To use a file elsewhere, name it with `--env-file`.

`--managed` skips `.env` and refuses `--env-file`. In this mode, pass
`--settings` explicitly to `run`, `resume`, `join`, `abandon`, `explain`
and `export-resume`.

---

## CLI Commands

### Global Options

```bash
elspeth [OPTIONS] COMMAND [ARGS]

Options:
  --version, -V    Show version and exit
  --no-dotenv      Load no .env file
  --managed        Use the enrolled deployment and operator environment
  --env-file PATH  Load this file instead of the .env in the folder you start from
  --verbose, -v    Enable verbose/debug logging
  --json-logs      Output structured JSON logs (for machine processing)
  --install-completion  Install completion for the current shell
  --show-completion     Show completion script for the current shell
  --help           Show help message
```

### Available Commands

| Command | Description |
|---------|-------------|
| `run` | Execute a pipeline |
| `validate` | Validate configuration without running |
| `explain` | Explain lineage for a row or token |
| `plugins list` | List available plugins |
| `resume` | Resume a failed run from checkpoint |
| `export-resume` | Resume a finalized run's unfinished audit export |
| `audit-export verify` | Verify a bounded private snapshot of a delivered JSON file or portable CSV bundle without its Landscape database, and report its artifact digest |
| `join` | Attach to a running pipeline as a follower worker |
| `abandon` | Finalize a leaderless run as interrupted. The preview says whether it will abandon undecided work. |
| `health` | Check system health for deployment verification |
| `web` | Start the web application server |
| `composer users` | Add, remove, and bootstrap local Composer web users |
| `doctor` | Deployment readiness checks (`deployment`, `aws-ecs`) |

---

## Running Pipelines

### Validate First

Validate your configuration before running. For a managed deployment,
validate before setting the activation variables:

```bash
elspeth validate --settings settings.yaml
```

Output shows:
- Source plugin and configuration
- Number of transforms
- Configured sinks
- Graph structure (nodes and edges)

### Execute a Pipeline

```bash
# Dry run - show what would happen
elspeth run --settings settings.yaml --dry-run

# Actually execute (requires explicit --execute flag)
elspeth run --settings settings.yaml --execute

# With verbose output
elspeth run --settings settings.yaml --execute --verbose

# JSON output (for machine processing)
elspeth run --settings settings.yaml --execute --format json
```

### Run Output

Console mode prints one bracketed line per phase, streaming progress lines, and
a single summary line. From
`elspeth run --settings examples/boolean_routing/settings.yaml --execute`:

```
[DATABASE] Connecting...
Rate limits: 200/min default, no wait cap; 0 services configured
[DATABASE] ✓ Completed in 0.17s
[GRAPH] Building...
[GRAPH] ✓ Completed in 0.00s
[SOURCE] Initializing → csv...
[SOURCE] ✓ Completed in 0.00s
[PROCESS] Processing...
  Processing: 1 rows | 53 rows/sec | ✓1 ✗0 ⚠0 ↪1 ↯0
  Processing: 10 rows | 27 rows/sec | ✓10 ✗0 ⚠0 ↪10 ↯0
[PROCESS] ✓ Completed in 0.37s

✓ Run COMPLETED: 10 rows processed | ✓10 succeeded | ✗0 failed | ⚠0 quarantined | →10 routed (rejected:5, approved:5) | 0.39s total
```

The `→N routed` clause appears only when the run routed rows; the destination
order and the elapsed times vary per run.

The numbers of the summary line add up. `succeeded`, `failed` and `sent to a
fallback output` name every row that ended once, and `quarantined` is a part of
`failed`, as the routed rows are a part of `succeeded` or `failed`:

```
⚠ Run PARTIAL: 6 rows processed | ✓1 succeeded | ✗4 failed | ⚠3 quarantined (part of the failed) | ⤷1 sent to a fallback output | 0.52s total
```

- `⤷N sent to a fallback output` counts rows that an output refused and that
  the output named in its `on_write_failure` took. A row that was refused and
  discarded is a failed one. So is a row that a source had rejected or a step
  had failed, also if the output for such rows refused it and a fallback took it.
- Where a pipeline forks, expands or batches rows, the counts are results and
  not rows: 12 rows in batches of 3 give 4 results. When the number of results differs from the row count, the line includes
  `rows were split or combined: the counts are results`.
- In an interrupted or failed run the rows that had not ended are missing from
  the sum. The report of an interrupted run names how many were in work.
- `N discarded by the source` appears when a source dropped records, mostly
  through `on_validation_failure: discard`. It counts records, not rows: all the
  blank lines that a `text` source skips in a file are one record. They were
  never processed, so they are in none of the other numbers, not in the rows
  processed either. If all sources finished normally and the run took no
  rows, the line says `Run EMPTY`, as the audit record does, and gives
  the cause: the source discarded all it read, or
  it gave none:

```
⚠ Run EMPTY: 0 rows processed, no row was taken | 2 discarded by the source | 0.10s total
```

If a source could not be read to its end, the next line names it, the reason and
the place. The rows before that place are written. The run ends `PARTIAL` with
exit code 1, or `FAILED` with exit code 2 if no row succeeded:

```
source 'orders' was not read to its end: CSV parse error: the quoted field in the record that starts at line 12 is never closed. Reading stopped there; the rest was not read.
```

Correct the file and start a new run. A resume cannot read the rest. See [When a
source is not read to its
end](../reference/configuration.md#when-a-source-is-not-read-to-its-end).

In JSON the `run_completed` event has the same numbers as `succeeded`, `failed`,
`quarantined`, `sent_to_fallback` and `rows_split_or_combined`, and the
discarded records as `discarded_by_source`. `sources_cut_short` lists the sources
that were not read to their end, with `source_name` and `reason`. The result of `elspeth resume` names
`rows_quarantined` and `rows_sent_to_fallback` too, and the discarded records as
`rows_discarded_by_source`.

The **Rows not completed** section groups failed results by step or output and
reason, then lists the first five in source order. For example, if output
`checked_numbers` discards a row because it needs an integer, the report says
`at output checked_numbers — A value had the wrong type.`
When a batch or collector leaves a row out of its result, the report uses
`step_omitted_row` and names the step, or shows `unknown` if the audit record
cannot identify it. The row still counts as quarantined.

In JSON, `execution_result` and the `result` of `resume` report the same
`rows_failed` and `rows_not_completed_total`. The counts in
`rows_not_completed_by_reason` cover the whole run. Each entry in
`rows_not_completed` identifies a row by `row_id`, zero-based
`source_row_index` and `token_id`. Both lists include `node_id` and a
`reason` code. For output failures they also include the settings name in
`output_name` and an explanation in `reason_text`. If only a digest of the
refusal survives an interruption, recovery records `output_rejected`.
Neither list includes row values or exception text.
Outputs record `output_type_mismatch`, `output_missing_field` or
`output_schema_mismatch` in that order of priority for schema errors, and
`output_encoding_failed`, `output_constraint_failed` or `output_rejected`
for encoding failures, database constraints or other refusals.

Retries and resume count each failed result once. The `interrupted` event
lists failures recorded so far and counts unfinished work separately in
`rows_waiting_for_resume`. If failure details cannot be read, check
`rows_not_completed_error` before interpreting an empty or absent list.

Console mode does not print the run ID. To capture it for querying the audit
trail later, use `--format json` — the `run_completed` and `execution_result`
events both carry `run_id` — or query the most recent run with
`elspeth explain --run latest --database <path/to/audit.db>`.

### Errors in JSON Mode

`run`, `resume`, `export-resume`, `abandon` and `join` take `--format json`.
Standard output then carries only the result document or event stream. Error
events go to stderr, one JSON object per line, and share that stream with
diagnostics. Read stderr line by line:

- The first stderr event from `resume` is `resume_notice`, an informational
  record with the retransmission warning in its `resume_notice` field.
- An **error event** is any other JSON object that has `event` and no
  `level`. One failure can write more than one, such as `phase_error` and then
  `error` from `run`.
- A **log record** is a JSON object with `event`, `level` and `timestamp`. It
  can come before or after an error event.
- **Skip every other line.** Console telemetry has its own format, and a
  library or Python itself can write a warning as text.

```bash
elspeth run --settings settings.yaml --execute --format json 2>run.err
jq -cR 'fromjson? | objects | select(has("event") and (has("level") | not))' run.err
```

A failure found before the work starts, such as a missing settings file or an
invalid setting, is still reported as text with a nonzero exit code and no
error event. So is `run --format json` without `--execute` or with
`--dry-run`: it checks the configuration, runs nothing and exits with code 1.

Both `run` and `resume` wait for a locked audit database, from the start on.
Without a stop the wait has no time limit. The command reports it about once a
minute, as a warning in console mode or a record with `"level": "warning"`
in JSON mode.

Ctrl-C ends a wait at startup. Once the run is reading rows, the wait then gets
80 seconds more, so that finished work can be saved. Allow up to about 90 seconds
for one wait, because a request already sent to the database has to end first.
Each closing write after that is tried once. A second Ctrl-C can end the wait
sooner. See
[Resume a failed run](../runbooks/resume-failed-run.md).

### Exit Codes

`elspeth run --execute` (and `elspeth resume --execute`) exit with the
engine's completion taxonomy, so scripts and CI wrappers can branch on the
result:

| Exit code | Meaning |
|-----------|---------|
| 0 | Completed successfully or empty. All sources finished normally. |
| 1 | Completed with failures. This includes a run with only quarantined rows if all sources finished normally, or a run with a source cut short and at least one success. |
| 2 | Failed. No row reached success or quarantine, or a source was cut short and no row succeeded. |
| 3 | Interrupted or evicted before completion. |
| 4 | Framework or audit-integrity error, or an output write that still needs proof. For an uncertain write, [check the listed rows at the target](../runbooks/sink-effect-recovery.md#finish-the-work-after-unknown). |

Rows a source drops via a configured `on_validation_failure: discard` never
enter the pipeline: the validation error is still recorded in the audit
trail. These discards alone do not change the exit code. The web shows
such rows as rejected by the source. A rejected row that the source sends to an
output did enter the run: it counts as failed and quarantined wherever it ends,
also when that output refuses it and it is discarded there. A transform's
`on_error: discard` is different — the row goes to no output and is recorded as a
quarantined outcome, so the run reports completed-with-failures (exit `1`).

---

## Viewing Available Plugins

### List All Plugins

```bash
elspeth plugins list
```

Output:
```
SOURCES:
  aws_s3               - Load bounded CSV, JSON-array, or JSONL rows from one immutable S3 object.
  azure_blob           - Load rows from Azure Blob Storage.
  blob_rows            - Emit one five-field custody row per configured managed blob.
  csv                  - Load rows from a CSV file.
  dataverse            - Load rows from Microsoft Dataverse via OData v4 REST API.
  json                 - Load rows from a JSON file.
  null                 - A source that yields no rows.
  power_automate       - Read a finite sequence of audited JSON pages, then admit each candidate row.
  text                 - Load one output row per text line into a configured column.
  llm                  - Issue one authored prompt and emit at most one validated source row.

TRANSFORMS:
  batch_classifier_metrics - Compute classifier confusion matrix and F-score metrics over a batch.
  batch_data_quality_report - Report field-level batch quality counts and rates.
  batch_distribution_profile - Compute distribution summaries over aggregation batches.
  batch_drift_compare  - Compare baseline and current cohort distributions over a batch.
  batch_duplicate_annotator - Annotate every exact duplicate participant after complete source exhaustion.
  batch_effect_size    - Compute Cohen's d and Hedges' g for batch variant comparisons.
  batch_experiment_compare - Compare experiment variants over a batch using mean deltas.
  batch_outlier_annotator - Annotate batch rows with z-score and robust-z outlier signals.
  batch_paired_preference - Compare paired variant scores over an aggregation batch.
  batch_rank           - Rank every row of a batch by a numeric field; one output row per input row, in order.
  batch_replicate      - Replicate rows based on a copies field.
  batch_stats          - Compute aggregate statistics over a batch of rows.
  batch_threshold_summary - Report threshold match counts and rates for finite numeric batch values.
  batch_top_k          - Report most frequent scalar values over a batch.
  blob_csv_expand      - Parse a CSV blob and emit one output row per CSV data row.
  blob_fetch           - Fetch an HTTP(S) URL into the run payload store and emit a blob reference.
  blob_json_expand     - Parse a JSON document and emit one output row per record.
  blob_text_expand     - Decode a text blob from the payload store and emit one row per line or chunk.
  field_mapper         - Map, rename, and select row fields.
  file_inject          - Write whole bound files into row fields: one chosen by a row value, or all of them.
  json_explode         - Explode a JSON array field into multiple rows.
  keyword_filter       - Filter rows containing blocked content patterns.
  line_explode         - Explode a string field into one output row per line.
  passthrough          - Pass rows through unchanged.
  pdf_rasterize        - Render each page of a PDF into a PNG payload and emit one row per page.
  reference_join       - Match a row field against a reference table and add named fields to the row.
  report_assemble      - Assemble a paginated report from a flushed batch of text rows.
  truncate             - Truncate string fields to specified maximum lengths.
  type_coerce          - Perform explicit, strict, per-field type normalization.
  value_transform      - Apply expressions to compute new or modified field values.
  web_scrape           - Fetch webpages, extract content, generate fingerprints.
  aws_bedrock_content_safety - Block configured harmful-content categories through Bedrock Guardrails.
  aws_bedrock_prompt_shield - Block prompt attacks identified by an operator-owned Guardrail.
  aws_textract_document_analysis - Enrich S3 document references through asynchronous Amazon Textract analysis.
  aws_textract_inline_analysis - Enrich managed-blob document rows through synchronous Amazon Textract analysis.
  azure_ai_search      - RAG retrieval against an existing Azure AI Search index.
  azure_content_safety - Analyze content using Azure Content Safety API.
  azure_content_understanding - Enrich rows with Azure AI Content Understanding analysis (async analyze LRO).
  azure_document_intelligence - Enrich rows with Azure Document Intelligence extraction (async analyze LRO).
  azure_prompt_shield  - Detect jailbreak attempts and prompt injection using Azure Prompt Shield.
  llm                  - Unified LLM transform with provider dispatch and strategy selection.

SINKS:
  aws_s3               - Write bounded cumulative CSV, JSON, or JSONL objects to AWS S3.
  azure_blob           - Write rows to Azure Blob Storage.
  csv                  - Write rows to a CSV file.
  database             - Append rows to an existing table.
  dataverse            - Write rows to Microsoft Dataverse via OData v4 REST API.
  document             - Write one configured field's whole value to a file, byte-for-byte.
  json                 - Write rows to a JSON file.
  power_automate       - Publish each engine delivery once under the flow's atomic dedup contract.
  text                 - Write one configured string field per canonical LF-delimited record.
```

### Filter by Type

```bash
elspeth plugins list --type source
elspeth plugins list --type transform
elspeth plugins list --type sink
```

### Machine-Readable Catalog

```bash
elspeth plugins list --format json
elspeth plugins list --type source --format json
elspeth plugins inspect source csv
elspeth plugins inspect source csv --format json
```

`plugins inspect` shows the catalog description, config fields, JSON Schema,
and composer knob schema for one plugin.

---

## Explaining Pipeline Results

### Query by Run ID

Use Landscape row and token IDs for `ROW_ID` and `TOKEN_ID` below.
For `--no-tui` or `--json`, add `--settings settings.yaml` to check stored
row content. Without it, the output says the content was not checked.
An explicit settings path that does not exist gives exit 1.

```bash
# Explain the latest run
elspeth explain --run latest --database <path/to/audit.db>

# Explain a specific run
elspeth explain --run e58480edd52a4292809928bd6425f4ed --database <path/to/audit.db>
```

### Query Specific Rows

```bash
# Explain a specific row
elspeth explain --run latest --row "$ROW_ID" --database <path/to/audit.db>

# Explain by token ID (for forked rows)
elspeth explain --run latest --token "$TOKEN_ID" --database <path/to/audit.db>
```

### Output Formats

```bash
# Interactive TUI (default)
elspeth explain --run latest --database <path/to/audit.db>

# Plain text (for non-interactive terminals or CI/CD)
elspeth explain --run latest --row "$ROW_ID" --no-tui --database <path/to/audit.db>

# JSON output
elspeth explain --run latest --row "$ROW_ID" --json --database <path/to/audit.db>

# Disambiguate when a row has multiple terminal tokens (e.g., forked rows)
elspeth explain --run latest --row "$ROW_ID" --sink high_values --database <path/to/audit.db>
```

The interactive TUI shows a selectable lineage tree and detail panel. Use arrow
keys to move through run, branch, node, token, and status rows; press Enter to
update the detail panel; press `r` to refresh and `q` to quit. Use `--row`,
`--token`, and `--sink` to focus the initial lineage view. In non-interactive
terminals or CI, prefer `--no-tui` or `--json`.

---

## Managing Storage

If a script supplies files for a later CLI run, register them in a
[preparation run](../../examples/prepare_payloads.py). It appears as
`empty` because it processes no rows. Keep the same Landscape database
and payload folder for the pipeline run.

A row or call marked `missing` has a recorded file reference but the
file is absent. The hash remains available.

See [payload storage and capacity](../runbooks/database-maintenance.md#payload-retention)
for local and shared deployments.

---

## Resuming Failed Runs

If a run fails, check whether its retained checkpoint, source lifecycle and
effect records permit resume. Each source must be recorded as `exhausted`
or `cut_short`. Resume can finish the rows already read from a source
that stopped early. It cannot read the rest.

### Retain a Finite Source for Resume

For normal live execution with exactly one `csv` or `json` source, enable
`snapshot_for_resume` in its options before starting the run. This source
section assumes a sink named `output` in the rest of the pipeline:

```yaml
sources:
  primary:
    plugin: csv
    on_success: output
    options:
      path: input.csv
      snapshot_for_resume: true
      schema:
        mode: observed
      on_validation_failure: discard
```

The default is `false`; JSONL is also supported through the `json` plugin.
Multi-source pipelines refuse the flag. Snapshot mode reads to the end of
the file or the first fault that stops the source. It seals the emitted rows
and the reason for any early stop in the payload store before downstream
rows run. Its **64 MiB serialized spool limit is not a RAM limit**:
memory use can be higher, and the full capture delays downstream processing.

After sealing and source-lifecycle completion, resume can process remaining
emissions even if the original file has changed or been deleted. It preserves
row contracts, source indexes, quarantines and original validation-error IDs
without rerunning source validation. Retain the audit database, checkpoint
state and original payload store, and use the same compatible configuration.
Missing/corrupt snapshot references or bytes refuse recovery. A crash before
the snapshot and lifecycle complete still refuses mid-stream recovery.

Resuming authorises the remaining work, including the cost of repeating
unsettled queries. An unfinished web retrieval step sends its request again,
including POST, even if an answer arrived before shutdown. See the
[resume runbook](../runbooks/resume-failed-run.md#opt-in-source-snapshots)
for the retention requirements and refusal cases.

JSON arrays, `document`, `aws_s3` and `azure_blob` outputs prevent resume.
Choose JSONL, CSV or a database if you need to resume. [Check eligibility and
uncertain writes](../runbooks/resume-failed-run.md) before continuing.

### Check Resume Status

```bash
# Dry run - show resume information (positional run_id argument)
elspeth resume run-abc123 --settings settings.yaml --database ./runs/audit.db

Output:
  Outstanding external queries that had not settled at time of shutdown will need to be retransmitted.
  Run run-abc123 can be resumed.

  Resume point:
    Sequence number: 45
    Has barrier scalars: No
    Blocked barrier rows (journal): 0
    Scheduler work items (to re-drive): 55
    Rows in work, waiting for resume: 55

  Dry run - use --execute to actually resume processing.
  Topology validation passed - checkpoint is compatible with current config.
```

`Rows in work, waiting for resume` counts the rows that the run had taken
from its sources and not finished. Rows that it had not read yet are not in
this number.

### Execute Resume

```bash
elspeth resume run-abc123 --execute --settings settings.yaml --database ./runs/audit.db

# JSON output
elspeth resume run-abc123 --execute --format json
```

Resume mode:

- Uses stored row payloads and, when enabled and sealed, the source snapshot;
  it does not reload the original input file
- Writes each output in its configured `mode` and with its configured
  `collision_policy`, and leaves the files a run without the interruption
  would have left. With `mode: write` (the default) the rows are not added to
  an earlier run's file; with `mode: append` they are
- Continues from last successful checkpoint
- Exits with the same [exit codes](#exit-codes) as `elspeth run --execute`
- Refuses a run that is already complete with `Run already completed
  successfully` and exit code 1, and changes nothing. This is also the answer
  when the process ended just after the run's last row was recorded: nothing is
  missing then

A run that a web server started and that is still `running` belongs to the web
service: a web server continues it, also after a restart. `elspeth resume
--execute` refuses it with the reason `run_owned_by_admitting_service` and
writes nothing; the dry run says so too. Before taking over, stop Web recovery
and [check the abandonment preview](../runbooks/resume-failed-run.md#this-run-was-started-by-the-web-service-and-is-still-running-there). A
web run that is already `failed` or `interrupted` can be resumed directly.

**Not yet met in 0.8.22.** If the web server freezes or its host sleeps,
the session lease expires 30 seconds after its last renewal by default.
If a source is still loading, recovery can then end the run.

### Adding a worker

Use `elspeth join <run_id> --settings <settings_file>` with the running
leader's settings for a live run. Keep one worker if any step can change
the result according to which row arrives first.

- An aggregation uses `trigger.count` or reads `batch_count` in its condition.
  A second worker could change which rows go into each group.
- An aggregation or collector receives parts of split rows, even through
  other steps. This also applies when one aggregation feeds another.
  Rows released together could arrive in a different order, even when the
  group closes at the end of the input.
- A merge can finish without every branch. This includes `first`,
  `quorum` below the number of branches and `best_effort` with a timeout.
  Different branches could contribute to the result.
- A split, a fork or a step after a split, fork or group sends ordinary
  rows to a local CSV output with an observed or flexible schema.
  A second worker could change which row sets the columns, even when appending
  to an existing file. To use several workers, declare all the output
  fields in a fixed schema.

An end-of-input group of unsplit rows can send rows straight to any output.
A split or fork can send rows straight to a local CSV output with a fixed
schema or to another kind of output. These runs and merges that wait for
all branches can take another worker if none of the rules above apply.
If the leader has stopped, use
`elspeth resume <run_id> --settings <settings_file>` to check how to continue.

### Leaderless Runs (`abandon`)

In a multi-worker pack (`elspeth run` leader plus `elspeth join` followers),
a leader that is killed mid-run leaves the run `running` with an expired
seat. Followers notice the dead seat and exit 2. `elspeth resume` can take
the seat over, but it refuses while any source is still `loading`: it cannot
prove that all source emissions were retained. In ordinary streaming mode,
the engine records how each source ended before flushing the remaining
batches at the end of input. With an
opt-in source snapshot, sealing and source completion happen before downstream
rows run; an interruption afterward may be resumable. An interruption during
capture still refuses. Use the dry run to check the actual retained state.

`elspeth abandon` is the way out. It takes the dead leader's seat through the
same takeover CAS resume uses and finalizes the run as `interrupted`.
Followers depart and the seat is vacated. For a non-live run, a missing
checkpoint or missing or incomplete source records, it marks undecided
tokens as `abandoned` (ADR-038) and fails open sink operations linked to
effects. Otherwise it leaves those tokens pending and those operations
open. Check the preview before deciding whether to start a fresh run.

```bash
# Dry run - show the leaderless state and whether resume would work instead
elspeth abandon run-abc123 --settings settings.yaml --database ./runs/audit.db

Output:
  Run run-abc123
    Status: running
    Leader seat: worker:run-abc123:1f3a… (expired 2026-09-08 03:12:44+00:00)
    Sources: primary=loading
    Scheduler work items: leased=1, pending_sink=119, terminal=1
    Undecided tokens: 120
    Resumable: no — this run cannot be resumed: source lifecycle is incomplete (primary=loading) …

  Dry run - use --execute to take the dead leader's seat and finalize the run as interrupted.
    New abandonment records expected: 120 (ADR-038)
    Open sink effects would be marked as failed.

# Take the seat and finalize
elspeth abandon run-abc123 --settings settings.yaml --database ./runs/audit.db --execute
```

`abandon` refuses (exit 1) when the run does not exist, is already terminal,
or has a live leader. Check [whether another worker can join](#adding-a-worker).
When the dry run reports `Resumable: yes`, prefer `elspeth resume`; abandoning
a resumable run finalizes it as `interrupted` without abandoning any token,
and it stays resumable. For a `running` run that a web server started, the dry
run reports `Resumable: not while it is running`: a web server continues it by
itself, and `elspeth resume` takes it only after `elspeth abandon --execute`.

---

## Health Checks

The `health` command verifies system readiness for deployment:

```bash
# Basic health check
elspeth health

# Verbose output with details
elspeth health --verbose

# JSON output (for automation)
elspeth health --json
```

### Health Check Options

| Option | Description |
|--------|-------------|
| `--verbose, -v` | Include detailed check information |
| `--json, -j` | Output as JSON |
| `--host TEXT` | Web server host to check. Defaults to `ELSPETH_WEB__HOST` or `127.0.0.1` |
| `--port, -p INTEGER` | Web server port to check. Defaults to `ELSPETH_WEB__PORT` or `8451` |
| `--skip-web / --check-web` | Skip the web interface check. Default: skip (batch containers). Use `--check-web` to probe |

### What Gets Checked

- **version**: ELSPETH version
- **commit**: Git commit SHA (if available)
- **python**: Python version
- **database**: Database connectivity (if `DATABASE_URL` is set)
- **config_dir**: Configuration directory
- **output_dir**: Output directory
- **plugins**: Plugin availability
- **web**: Web interface reachability (passing `--check-web`, `--host` or `--port` enables the check unless you specify `--skip-web`)

### Example JSON Output

```json
{
  "status": "healthy",
  "version": "0.8.22",
  "commit": "abc123f",
  "checks": {
    "version": {"status": "ok", "value": "0.8.22"},
    "commit": {"status": "ok", "value": "abc123f"},
    "python": {"status": "ok", "value": "3.14.10"},
    "database": {"status": "ok", "value": "connected"},
    "config_dir": {"status": "ok", "value": "./config"},
    "output_dir": {"status": "ok", "value": "./output"},
    "plugins": {"status": "ok", "value": "10 sources, 41 transforms, 9 sinks"},
    "web": {"status": "skip", "value": "skipped via --skip-web"}
  }
}
```

---

## Examples Walkthrough

ELSPETH includes several example pipelines in `examples/`:

### 1. Boolean Routing

Routes rows based on a true/false field.

```bash
elspeth run -s examples/boolean_routing/settings.yaml --execute
```

**Input:** CSV with `approved` column (true/false)
**Output:** Separate CSVs for approved and rejected rows.
The required `on_error: gate_errors` keeps any row the gate cannot route
in `gate_errors.csv`. All ten example rows have a route.

**Verify:**
```bash
wc -l examples/boolean_routing/output/*.csv
#   6 approved.csv   (5 data rows + header)
#   6 rejected.csv   (5 data rows + header)
```

### 2. Threshold Gate

Routes high-value transactions to separate output.

```bash
elspeth run -s examples/threshold_gate/settings.yaml --execute
```

**Input:** CSV with `amount` column
**Output:** High values (>1000) and normal values in separate files.
The gate sends only rows it cannot judge to `gate_errors.csv`. All eight
example rows have numeric amounts.

**Verify:**
```bash
cut -d, -f1,3,4 examples/threshold_gate/output/high_values.csv | head -3
# id,amount,category
# 2,1500,wholesale
# 4,3000,wholesale
```

### 3. Batch Aggregation

Computes statistics over batches of rows.

```bash
elspeth run -s examples/batch_aggregation/settings.yaml --execute
```

**Input:** 15 transactions
**Output:** 3 batch summaries (one per 5 rows, grouped by category)

**Verify:**
```bash
cat examples/batch_aggregation/output/batch_summaries.csv
# count,sum,batch_size,mean,category
# 5,1279,5,255.8,electronics
# 5,307,5,61.4,clothing
# 5,608,5,121.6,groceries
```

### 4. Deaggregation

Demonstrates N→M row expansion with new tokens.

```bash
elspeth run -s examples/deaggregation/settings.yaml --execute
```

**Input:** 6 rows with `copies` field (values: 2,1,3,2,1,2 = 11 total)
**Output:** 11 rows (each replicated by its copies value)

**Verify:**
```bash
wc -l examples/deaggregation/output/replicated.csv
# 12 (11 data rows + header)

head -4 examples/deaggregation/output/replicated.csv
# id,name,copies,category,copy_index
# 1,Alice,2,standard,0
# 1,Alice,2,standard,1
# 2,Bob,1,premium,0
```

### 5. JSON Explode

Expands array fields into individual rows.

```bash
elspeth run -s examples/json_explode/settings.yaml --execute
```

**Input:** 3 orders with `items` arrays
**Output:** 6 rows (one per item)

**Verify:**
```bash
cat examples/json_explode/output/order_items.json | head -20
# Shows individual items with order_id, item details, and item_index
```

### 6. Audit Export

Exports complete audit trail to JSON for compliance.

```bash
elspeth run -s examples/audit_export/settings.yaml --execute
```

**Input:** 8 submissions
**Output:** Routed results + complete audit trail JSON

**Verify:**
```bash
# Check routed outputs
wc -l examples/audit_export/output/*.csv
#   3 corporate.csv      (2 data rows + header)
#   7 non_corporate.csv  (6 data rows + header)

# Check audit trail exists and has content
ls -la examples/audit_export/output/audit_trail.json
# Should show non-zero file size
```

### Additional Examples

For more complex scenarios, see the configuration reference:

- **LLM Sentiment Analysis** - Using `llm` plugin (with provider: openrouter) and templates
- **Content Moderation with Routing** - Gates with condition expressions
- **Fork/Join Patterns** - Parallel processing with coalesce

See [Configuration Reference](../reference/configuration.md) for the complete settings documentation.

---

## Web Composer

The Web Composer is a browser-based authoring surface for building ELSPETH
pipelines without hand-editing YAML. Follow the [local web setup guide](web-local-development.md) to build the frontend, configure the server and create a user. Start it with:

```bash
elspeth web
```

Then open the URL printed on the console (typically <http://localhost:8451>).

### Using the desktop workspace

On desktop, the Composer keeps authoring and the current pipeline together in
one workspace. The authoring pane contains the conversation. The pipeline
workspace stays beside it so you can inspect the artifact without leaving
the conversation.

- Drag the divider to resize the authoring pane. You can also focus the divider
  and use Left/Right Arrow, Shift+Left/Right Arrow for larger steps, or Home/End
  for its minimum or maximum width.
- Select **Hide conversation** when you want more room for the pipeline.
  **Show conversation** reopens it; the collapsed control continues to
  report busy, error, or unread authoring status.
- Use **Workflow**, **Approvals**, **Spec**, **YAML**, **Checks**, and **Run** to switch the
  persistent pipeline view. Workflow and Run are always available; Approvals, Spec, YAML, and
  Checks become available once the pipeline has content, and YAML also appears
  while a YAML proposal is pending review. Spec summarizes its
  components and configuration, YAML provides the current export controls,
  Checks carries a status badge and renders validation and audit content
  inline, and Run shows current or recent execution results.
- Use **Fullscreen** for an optional full-screen graph. The persistent Workflow
  tab remains the normal working view.

The workspace action bar keeps state-dependent actions such as **Share inspect
link** and **Run pipeline** reachable without scrolling the conversation.
**Import YAML** sits between them when the **Detail level** preference is set
to **Show technical detail**, which is not the default. Export is not on the
bar: the YAML tab's **Copy** and **Download** controls carry it. The plugin
catalog opens from the artifact workspace toolbar.

An export holds no uploaded files and no local paths. Choose **Import** once,
and **Import YAML** lists what the pipeline needs: input files, prompt files and
the names of output files. Add all prompt files at once and choose **Match by
file name**: a file `q01.txt` goes to the query `q01`. Check each row and choose
the rest yourself, then choose **Import** again. Every source needs its file, and
a query of a step with a common prompt needs its file or the choice **Uses the
common prompt**. The rest may stay open: the draft names it and cannot run until
it is there.

When the workspace is too narrow for both main panes, use the **Compose** and
**Pipeline** switcher to choose which pane is visible. Pane resizing is disabled
in this narrow layout.

Two global shortcuts select and focus persistent artifact tabs:

| Shortcut | Result |
| --- | --- |
| `Ctrl/Cmd+Shift+G` | Select Workflow. |
| `Ctrl/Cmd+Shift+Y` | Select YAML when the pipeline has content. |

These shortcuts select the workspace tab; they do not open the full-screen graph. Press
`?` outside a text field to see the complete keyboard-shortcut reference.

The saved pane width and collapsed state are local interface preferences. They
do not change the pipeline, session, validation, audit, or execution semantics.

New sessions use freeform conversation. Describe the pipeline you want in the
chat input, including the source, output, transformations, and any routing
constraints. The LLM proposes the structure; ELSPETH validates and records
applied changes. New sessions default to **Auto-apply on**: eligible changes
commit as audited pipeline versions without a separate Accept click. A
full-pipeline proposal auto-commits only after a green runtime preflight and
while the session remains in auto-apply mode. Otherwise it remains pending for
review. With **Approval required**, mutations wait as proposals for explicit
Accept or Reject. The web UI has no control for this mode and does not display
it; a session is switched to it only through the session's composer-preferences
API (`PATCH /api/sessions/{session_id}/composer/preferences`, `trust_mode:
"explicit_approve"`).
Follow-up messages can refine the draft without starting over. Committing a
pipeline change never executes it; **Run pipeline** is a separate action.

The first-run tutorial uses this same authoring path and a fixed example. It
continues through **Run**, **Audit**, and **Graduation** so the user sees a real
execution and its evidence before starting an ordinary session.

### Supported pipeline structures

Composer can author the full canonical set of pipeline structures:

- **Linear transform chains** (`linear_transform`) — a source through one or
  more transforms to a
  sink.
- **Conditional gates** (`conditional_gate`) — route rows down different paths
  by a condition.
- **Multiple outputs** (`multi_output`) — fan a stream out to several sinks,
  including a
  write-failure fallback to another output.
- **Fork and coalesce** (`fork_coalesce`) — split a stream into parallel branches
  and merge them back, including require-all union merges.
- **Fork and row union** (`row_union`) — wait for every correlated fork branch,
  then release the original rows unchanged in declared branch order for
  downstream processing.
- **Multi-source queue fan-in** (`multi_source_queue`) — several sources feeding
  one downstream queue.
- **Batch aggregation** (`aggregation`) — compute statistics over batches or
  groups.
- **Row expansion** (`row_expansion`) — expand one row into many (deaggregation,
  JSON explode).
- **Error routing** (`error_routing`) — send failed rows to a dedicated failure
  output.
- **Structured LLM output consumed downstream** (`structured_llm`) — a typed
  multi-field LLM result that later stages read by field.

Describe the entire requested shape at once, or start with a small pipeline and
ask for revisions in later turns. For example, you can add an LLM transform
after the source and sinks already exist; the model proposes the change against
the current composition and ELSPETH validates the result.

### Validation, interpretation, and sign-off

The LLM proposes changes, but it is not the authority. ELSPETH validates and
records the result, then shows a plain-language gloss, validation summary, and
graph impact. Depending on the authority mode and preflight result, that
result is either an applied pipeline version or a proposal awaiting review.

If a proposal depends on a subjective interpretation, Composer surfaces a
review card and blocks the affected action until it is resolved. An advisory
review may also withhold completion until the current graph has been reviewed.

### Completion and execution

Once a pipeline change commits, automatically or after explicit approval, you
can validate the pipeline, preview the YAML, and execute it directly from
Composer. The composer's `/validate` and
`/execute`
endpoints use the same runtime assembly and graph validation contracts as
`elspeth validate` and `elspeth run` — there is no separate UI-only validator.

If **Queued — waiting to start** stays on the page, the run may be waiting
for a stored password or for the server's storage. If the server cannot
save progress during a run, **Running — counts so far** may stay on the
page with the counts unchanged. Enter the same password again if it's
missing, ask the operator to check the storage, or choose **Cancel**.

### Attach uploaded files to rows

The `file_inject` transform writes the whole content of a file into a row
field. A typical use is handling guidance for an LLM step: rows of type `A`
get the A guidance, rows of type `B` get the B guidance. It can also put the
same files on every row.

In Composer the content must be a file you uploaded:

1. Save the text as a file. Use `.txt` for plain text (the chat upload picker
   does not offer `.md`), or `.json`, `.jsonl`, or `.csv` when later steps need
   the parsed data.
2. Upload it with **Upload file** in the chat input. Upload one file per
   entry.
3. Ask for it to be attached. For example: "Attach `guidance_a.txt` to rows
   where `type` is A and `guidance_b.txt` where it is B, in a field called
   `guidance`." For the same file on every row: "Put `policy.txt` on every row
   as `policy_text`."

Composer attaches each upload to its entry and states the entry's format:
`text`, `json`, `jsonl`, or `csv`. The format is not taken from the file name,
so say which you want if it is not obvious.

What Composer will not do:

- **Write the content for you.** The LLM cannot type text into a `file_inject`
  entry or create the file itself. If you ask for guidance you have not
  uploaded, it is told to ask you to save the text as a file and upload it, and
  to attach it once the upload exists. The content reaches your rows, and from
  there a prompt, without a review step, so it must be a file you uploaded.
  Nothing else is accepted: a file a pipeline wrote as output is refused, and
  so is a copy, in a forked session, of a file the LLM created.
- **Use `default_content`.** A fallback value for rows that match no entry is
  not available in Composer. Ask for unmatched rows to fail and go to an error
  output (`on_miss: fail`, the default) or to carry a null (`on_miss: "null"`, quoted).
- **Import literal content.** **Import YAML** refuses a `file_inject` node
  whose `content` is written out as text, or that sets `default_content`. The
  message names the node and the option. Remove that option from the YAML,
  import again, upload the file in the session, then ask for it to be attached.

The same rule is checked again when the pipeline is validated and when a run
is admitted, so a pipeline whose `file_inject` content is anything other than
a file you uploaded does not run.

An attached file can be up to 256 KiB, and all inline attachments in one
pipeline can total 4 MiB, counting a file once for each place it is attached.
Files are attached as text. This rule applies only to
`file_inject`: Composer can still create a source or draft prompt text for you,
each behind its own review.

Settings files run with `elspeth run` are not restricted this way. There,
name the file with `content_file` beside the settings file; see
[Bound files as row fields](../reference/configuration.md#bound-files-as-row-fields).

### The first-run tutorial

The first-run tutorial supplies fixed sample data and a fixed task to the
ordinary freeform Composer. Its Build step uses the same planner, authority
mode, and validation as any other session. Continue through Run and Audit to
see the pipeline execute and inspect its evidence; Graduation then hands you
to ordinary authoring. The tutorial has no separate planner or reduced schema.

### See also

- For Composer authoring, plugin discovery, and tool contracts, see
  the composer skill at `src/elspeth/web/composer/skills/pipeline_composer.md`.

---

## Troubleshooting

For comprehensive troubleshooting, see the [Troubleshooting Guide](troubleshooting.md).

### Quick Fixes

**"ELSPETH_FINGERPRINT_KEY is not set"** — Load the saved [fingerprint key](../reference/environment-variables.md#elspeth_fingerprint_key).
For a new installation, generate it once with `openssl rand -hex 32` and
keep it in your secret store. Changing the key changes the fingerprint of
the same credential across audit records.

**"Unknown plugin: xyz"** - Check available plugins with `elspeth plugins list` (names are case-sensitive).

**Pipeline hangs** - Run with `--verbose` to identify the bottleneck and check your rate limit configuration.

---

## Getting Help

```bash
# General help
elspeth --help

# Command-specific help
elspeth run --help
elspeth plugins --help
elspeth explain --help
```

For bug reports and feature requests, see the project repository. Include a
sanitized reproduction, not raw session data. Do not attach raw composer chat
history or session exports; remove secrets, tokens, PII, blob contents, sample
rows, URLs, and organization-specific identifiers before posting.
