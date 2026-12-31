# Examples — Agent Guide

Instructions for running the examples in this directory. To run every offline example and check its documented result: `scripts/examples-gate.sh --execute`. Without `--execute`, the script prints its plan.

## Prerequisites

```bash
uv sync --frozen --all-extras
source .venv/bin/activate
```

This installs the versions in `uv.lock`. In a worktree, `.venv` is a link to the
main checkout: do not install there.

Ensure `errorworks` is installed with its entry points (`chaosllm`, `chaosweb` are standalone commands, NOT `elspeth` subcommands).

Install the `sqlite3` command-line tool (e.g. `apt install sqlite3`). The
`multi_worker`, `multi_worker_showcase` and `join_refused` launchers poll the
audit DB with it and refuse to start without it, and most READMEs use it for
their audit queries.

## Example Categories

### Standalone (no external services)

These run immediately with no setup:

| Example | Rows | Notes |
|---------|------|-------|
| `audit_export` | 8 | Demonstrates audit data export |
| `batch_aggregation` | 15 | Batch accumulation and trigger |
| `batch_error_routing` | 12 each | A failed aggregation batch and its `on_error`; ships three `settings*.yaml` files, run one at a time, and **all three end PARTIAL/exit 1 by design**. One order's amount is a string, so its whole batch of 3 fails: `settings.yaml` routes all 3 rows, with their original values, to `failed_batches.csv` (3 totals written); `settings_discard.yaml` records the same 3 rows as quarantined and writes them nowhere; `settings_declared.yaml` declares a `value_transform` output `int` (ADR-050), so the bad value is routed on its own row before the batch and 4 totals are written. The README carries the audit queries for the outcomes, the single DIVERT and the per-row `transform_errors` |
| `batch_rank_passthrough` | 12 | Aggregation `output_mode: passthrough` with `batch_rank` (count 4 = one prompt per batch), then a shortlist gate on the rank; ships two `settings*.yaml` files, run one at a time, both COMPLETED/exit 0 with 7 shortlist rows and 5 remaining rows. `settings.yaml` keeps the source's 12 tokens (0 parent links); `settings_transform.yaml` writes the same rows through 12 new child tokens (24 tokens, 12 parent links). One null score passes through unranked. The README carries the lineage queries and the validate refusal of `batch_stats` under passthrough |
| `report_assemble` | 5 (3 reports) | Paginated report aggregation with count and end-of-source flushes |
| `statistical_batch_plugins` | 8 each | Statistical batch plugin examples; run one `settings_*.yaml` file at a time |
| `boolean_routing` | 10 | True/false gate routing |
| `checkpoint_resume` | 20 | Checkpoint/resume on interruption |
| `database_sink` | 8 (4 to DB) | SQLite database output — durable exactly-once sink; run via `./examples/database_sink/run.sh` (seeds the operator-owned target + `_elspeth_*` effect ledger first; a bare `elspeth run` fails preflight by design) |
| `deaggregation` | 6 | Expanding aggregated rows (6→11 output) |
| `deep_routing` | 20 | Multi-level cascading gates; fixture ends PARTIAL/exit 1 with 2 blocked rows quarantined by design |
| `error_routing` | 17 | Error-triggered routing; fixture ends PARTIAL/exit 1 with 4 blocked rows quarantined by design |
| `explicit_routing` | 10 | Named route destinations |
| `fork_coalesce` | 5 each | Parallel path fork/join DAG; ships five `settings*.yaml` files, run one at a time. `settings.yaml` coalesces both branches; `settings_per_branch.yaml` runs a different transform chain per branch (ARCH-15); the three union variants exercise the field-collision policies — `settings_union_last_wins.yaml` and `settings_union_first_wins.yaml` resolve the same collision to opposite branches (`path_b` / `path_a`), and `settings_union_fail.yaml` fails every row's group with `union_field_collision` and ends `FAILED` (exit 2) **by design** |
| `row_union_ab_experiment` | 8 (16 unioned, 1 comparison row) | Fork-based A/B: `row_union` releases both variant branches as one correlated group; run one `settings*.yaml` at a time. `settings_paired_preference.yaml` compares the two variants within each ticket (`paired_input.csv`) and ends COMPLETED/exit 0 with one comparison row (6 wins, 2 losses, `win_rate 0.75`); `settings_identity_branches.yaml` (list-form `branches`) ends COMPLETED/exit 0 with all 16 released tokens written; `settings_screened.yaml` screens ahead of the fork and ends COMPLETED (3 tickets screened out before forking); `settings_screened_at_settlement.yaml` screens mid-branch on a post-fork field and ends PARTIAL **by design** (3 tickets discarded inside the control branch, their orphaned treatment siblings fail closed) |
| `json_explode` | 3 | JSON source with array expansion (3→6 output) |
| `transform_pipeline` | 5 | Type coercion followed by dependent derived-field calculations |
| `reference_join` | 5 / 5 / 3 / 5 / 4 | Keyed enrichment from config-bound reference tables; run one `settings*.yaml` file at a time. `settings.yaml` joins a flat CSV table, `settings_nested.yaml` a sparse nested JSON table with per-field defaults, and `settings_missing_product.yaml` ends PARTIAL/exit 1 **by design** with one missing product. `settings_multi.yaml` performs three independent lookups across three CSVs, supplies separate product/region defaults, and ends PARTIAL/exit 1 **by design**: four enriched orders and one original whole row quarantined on a later tax lookup miss. `settings_chained.yaml` resolves a shared product key then consumes it in two later tables: three enriched orders and one original row quarantined, PARTIAL/exit 1 **by design**. `reference_file` resolves relative to the SETTINGS directory, not the repo root |
| `file_inject` | 4 / 4 / 3 | Whole files bound as configuration written into row fields; run one `settings*.yaml` file at a time. `settings.yaml` (`mode: select` on `type`) writes a text, a parsed JSON or a parsed CSV value to `guidance` and `settings_all.yaml` (`mode: all`) writes all three files onto every row; both COMPLETED/exit 0. `settings_miss.yaml` ends PARTIAL/exit 1 **by design**: 2 tickets written and 1 original row, whose type has no entry, routed to `unmatched_type_tickets.jsonl`. `content_file` resolves relative to the SETTINGS directory, not the repo root |
| `reference_join_chain` | 5 | One `reference_join` node whose second lookup consumes the field its first lookup produced (customer → region → regional policy); ends PARTIAL/exit 1 **by design** with 3 enriched tickets and 2 original tickets quarantined |
| `landscape_journal` | 2 | JSON source, audit journal |
| `multi_flow` | 4 | Two independent named source flows in one run |
| `multi_source_queue` | 3 | Multiple named sources fan into a queue |
| `large_scale_test` | 10,000 | Performance test — committed `input.csv` is 10k rows (observed ~4 min locally); regenerate larger via `generate_data.py` (default 50k) |
| `retention_purge` | 5 | The pipeline completes with exit 0. The separate `purge` command in step 3 exits 2 because cleanup is unavailable. All files remain in place. |
| `blob_transforms` | 200 + 3 + 5 + 5 + 3 offline expansion rows | Run all five with `./examples/blob_transforms/run.sh`. Each should complete with exit 0. The blob arm stages fixtures in each configuration's own registered payload store. CSV expands 2 → 200. JSON expands 2 → 3 with format inferred from `blob_content_type`. Text expands 2 → 5 with `skip_blank_lines: true`, so indexes 0, 2, 3 reflect original positions. The inline arm reads `source: field` directly from the input row and uses its store for audit. CSV expands 2 → 5 and JSON expands 2 → 3 with explicit `format`. For individual staging commands see `blob_transforms/README.md`. Hosted HTML fetch is opt-in via `./examples/blob_transforms/run_hosted_fetch.sh`. |
| `pdf_rasterize` | 2 (1 fails) | Run `./examples/pdf_rasterize/run.sh`; it stages two committed mock PDFs into the payload store before executing. Fixture ends PARTIAL/exit 1 with 1 malformed document quarantined by design (3 page rows still succeed) |
| `schema_contracts_demo` | 5 | Schema validation contracts |
| `scope_collector` | 3 docs (8 pages) | `scopes:` + `collectors:` — an EXPAND group closed by a barrier; run one `settings*.yaml` at a time. Both variants end PARTIAL/exit 1 **by design** (one page is malformed by construction); the exit code does NOT distinguish them — the OUTPUT ROWS do. `settings.yaml` (`require_all`) writes 2 rows, withholding any statistic for the incomplete document; `settings_best_effort.yaml` writes 3, reporting that document's mean over a denominator of 2 |
| `threshold_gate` | 8 | Numeric threshold routing |

Run pattern:
```bash
elspeth run --settings examples/<name>/settings.yaml --execute
```

### Exit 0 is not the corpus gate

The following shipped configs end non-zero **by design**. A runner that treats any
non-zero exit as failure will report phantom defects; encode the expected exit
per config, not a blanket `-eq 0`:

| Config | Exit | Why |
|--------|------|-----|
| `deep_routing/settings.yaml` | 1 | 2 blocked rows quarantined |
| `error_routing/settings.yaml` | 1 | 4 blocked rows quarantined |
| `pdf_rasterize/settings.yaml` | 1 | 1 malformed document quarantined |
| `row_union_ab_experiment/settings_screened_at_settlement.yaml` | 1 | 3 tickets discarded mid-branch, orphaned treatment siblings fail closed |
| `fork_coalesce/settings_union_fail.yaml` | 2 | every row's group failing `union_field_collision` (run `FAILED`, collision record on each FAILED hold) is the point of the variant |
| `scope_collector/settings.yaml` | 1 | 1 malformed page lost; `require_all` withholds that group's statistics |
| `scope_collector/settings_best_effort.yaml` | 1 | the same lost page; `best_effort` still reports over survivors |
| `ab_llm_experiment/settings_arm_loss.yaml` | 1 | 3 of 24 cases lose an arm; each surviving sibling is invalidated with it |
| `document_review_panel/settings_incomplete.yaml` | 1 | one page loses a reviewer; the page, then the document verdict, fail closed |
| `document_review_panel/settings_run_as_row.yaml` | 1 | SUB-02 lacks `assurance`, run encapsulated as one row — the corpus verdict is refused entirely |
| `reference_join/settings_missing_product.yaml` | 1 | 1 order names a product absent from the reference table; `on_miss: fail` quarantines it |
| `reference_join_chain/settings.yaml` | 1 | 2 tickets miss a lookup (no customer; no regional policy); `on_miss: fail` quarantines each original ticket |
| `reference_join/settings_multi.yaml` | 1 | 1 order's tax lookup misses after earlier enrichment/defaults; its whole original row is quarantined |
| `reference_join/settings_chained.yaml` | 1 | 1 order's fulfilment lookup misses after shared-key and product enrichment; its whole original row is quarantined |
| `file_inject/settings_miss.yaml` | 1 | 1 ticket's `type` names no `files` entry; `on_miss: fail` routes it to the `unmatched` sink |
| `batch_error_routing/settings.yaml` | 1 | 1 wrongly typed amount fails its batch; all 3 rows of it routed to `failed_batches` |
| `batch_error_routing/settings_discard.yaml` | 1 | the same failed batch under `on_error: discard`; its 3 rows recorded as quarantined |
| `batch_error_routing/settings_declared.yaml` | 1 | the declared `amount_cents: int` routes the 1 bad row before the batch |
| `llm_ordered_chain/settings.yaml` | 1 | 1 invalid receipt quarantined (its launcher exits 0 when that and every other expected condition hold) |
| `chaosweb/settings.yaml` | 1, stochastic | injected fetch faults route to `scrape_failures.csv` |
| `chaosllm_endurance/settings.yaml` | 1, stochastic | injected LLM faults route to `quarantined.json` |
| `chaosllm_sentiment/settings.yaml` | 1, stochastic | injected LLM faults route to `quarantined.json` |
| `rate_limited_llm/settings.yaml` | 1, stochastic | injected LLM faults route to `quarantined.json` |

The entries above `chaosweb` are deterministic fixtures with fixed counts. The last four
depend on randomly injected faults, so they may also exit 0 — for those the
acceptance criterion is **conservation**, not the exit code: every source row
reaches either the result sink or the error sink, with the failure reason
retained in Landscape. The sink file carries only the original input fields;
the reason lives in the audit trail (`transform_errors.error_details_json`).

Checking the exit code alone is weak in both directions — an example that
silently processed zero rows also exits 0. Compare each run's summary line
against the row counts in the tables above.

Do not run examples in a checkout while `pytest tests/` is running there.
Example runs write working state into the checkout's `.elspeth/` by design
(`audit_export` writes its export spool and content store there — the
validator pins those roots), and the test suite's pollution guard
(`tests/conftest.py::_refuse_in_repo_elspeth_writes`) fingerprints that
directory for the whole session: a concurrent example run fails every
pytest-xdist worker at teardown with "Contents under .../.elspeth changed".
Run examples before or after the suite, or from a separate worktree.

### Container-only

| Example | Notes |
|---------|-------|
| `threshold_gate_container` | Uses `/app/pipeline/` paths — Docker only |

### ChaosLLM (mock LLM server required)

These need a ChaosLLM server running. Start it BEFORE the pipeline:

```bash
# Local configs contain a fake api_key, which ELSPETH still fingerprints before
# writing the audit-safe config. This is not a provider credential.
export ELSPETH_FINGERPRINT_KEY="$(
  .venv/bin/python -c 'import secrets; print(secrets.token_hex(32))'
)"

# Start server (use one worker for these examples;
# --no-burst drops the preset's opening fault burst, which otherwise lands on runtime preflight)
chaosllm serve --port 8199 --preset=realistic --workers=1 --no-burst &
sleep 3

# Run examples
elspeth run --settings examples/chaosllm_sentiment/settings.yaml --execute
elspeth run --settings examples/rate_limited_llm/settings.yaml --execute
# The endurance launcher generates its own input and starts its own server.
# Stop the shared server before running it.
```

Do not gate dogfood completion on the full `chaosllm_endurance` workload. It
expands 10,000 rows into 100,000 mock LLM calls before retries. For ordinary
examples dogfood, use a bounded smoke input such as:

```bash
CHAOSLLM_ENDURANCE_ROWS=20 ./examples/chaosllm_endurance/run.sh
```

Alternatively, a few minutes of successful retry/quarantine/interruption
behavior against the ChaosLLM server is enough evidence for this endurance
category.

The `realistic` preset defaults to four workers. These examples use `--workers=1`.

| Example | Rows | Notes |
|---------|------|-------|
| `chaosllm_sentiment` | 10 | Basic sentiment with fault injection. `./examples/chaosllm_sentiment/run.sh` starts its OWN ChaosLLM on 8199 with `chaos_config.yaml` (about 20% steady-state injected faults; never alongside a shared server); a bare `elspeth run` uses the shared server above. Stochastic: may end PARTIAL/exit 1, and if every runtime preflight attempt faults the run stops before any row is read — rerun it |
| `rate_limited_llm` | 8 | Rate limiter with ChaosLLM on the shared server above. Stochastic: may end PARTIAL/exit 1, and if every runtime preflight attempt faults the run stops before any row is read — rerun it |
| `llm_ordered_chain` | 4 | One `llm` node, two ordered queries (`extract`, then `apply` on its typed fields). Run `./examples/llm_ordered_chain/run.sh` — it starts its OWN ChaosLLM on 8199 (no injected faults) and self-verifies. The pipeline ends PARTIAL/exit 1 **by design** (3 rows assessed, 1 invalid receipt quarantined); the launcher exits 0 when every expected condition holds. Refuses existing audit/output files |
| `join_refused` | 80 | The admission fence returning a NEGATIVE: one follower admitted on the leader's own `settings.yaml` shares work while a second, launched with `settings_mismatched.yaml` (one scalar different), is refused with `JoinRefusedError`/exit 1. Run `./examples/join_refused/run.sh`; starts its OWN ChaosLLM on 8199 and self-verifies. Ends COMPLETED/exit 0 — the exit-1 arm is INTERNAL and asserted by the launcher. The assertion is on the refusal REASON, not the code: several admission checks exit 1, so an exit-only check passes for a run that merely finished first |
| `chaosllm_endurance` | 10,000 | Run `./examples/chaosllm_endurance/run.sh` for the full workload; may end PARTIAL/exit 1 with rows in `quarantined.json` — see "Exit 0 is not the corpus gate" |
| `reference_join_fork_llm` | 5 | ONE lookup, TWO consumers: `reference_join` enriches each ticket BEFORE a fork, then two `llm` branches (separate endpoints, ports 8201/8202) consume the enriched row alongside the original message, and a `require_all` / `merge: nested` coalesce writes only fully-answered tickets. Run `./examples/reference_join_fork_llm/run.sh` — it starts BOTH ChaosLLM servers with ZERO fault injection and tears them down; ends COMPLETED/exit 0. Shows the config-time payoff of the join declaring its output fields: the downstream `llm` nodes name them in `required_input_fields` and a misspelling refuses the run |
| `ab_llm_experiment` | 8 + 8 + 24 cases x 2 arms | Fork one case study to TWO LLM arms, `row_union` the pair, compare. Run `./examples/ab_llm_experiment/run.sh` — it starts its OWN ChaosLLM on 8199 (never alongside a shared one), runs all THREE configs and self-verifies each against its own expected exit code. `settings.yaml` varies the PROMPT and `settings_models.yaml` varies the MODEL (8 cases, COMPLETED/exit 0 — a non-zero exit there is a real defect); `settings_arm_loss.yaml` is 24 cases of which 3 lose one arm, and ends PARTIAL/exit 1 **by design** with 21 whole pairs from 45 llm calls |
| `document_review_panel` | 4 docs / 12 pages | THE COMBINED EXAMPLE: a fork (two LLM reviewers per page) nested inside an EXPAND group (pages closed by a collector), plus a run-level aggregation. Run `./examples/document_review_panel/run.sh` — it starts its OWN ChaosLLM on 8199 and self-verifies all three configs. `settings.yaml` is clean (COMPLETED/exit 0); `settings_incomplete.yaml` omits ONE field from ONE page and ends PARTIAL/exit 1 **by design**, publishing a summary over 3 of 4 documents; `settings_run_as_row.yaml` takes the same loss with the run encapsulated as a single row and ends PARTIAL/exit 1 publishing NOTHING — an empty/absent sink is the PASS there |

### ChaosWeb (mock web server required)

```bash
# Start server (one worker)
chaosweb serve --port 8200 --preset=realistic --workers=1 &
sleep 3

elspeth run --settings examples/chaosweb/settings.yaml --execute
```

| Example | Rows | Notes |
|---------|------|-------|
| `chaosweb` | 10 | Web scraping with fault injection; may end PARTIAL/exit 1 with rows in `scrape_failures.csv` — see "Exit 0 is not the corpus gate" |

### Replay / verify (own fixture server, no credentials)

```bash
./examples/replay_verify/run.sh
```

| Example | Rows | Notes |
|---------|------|-------|
| `replay_verify` | 3 per run | `run.sh` starts its OWN deterministic page server on 8204 (`serve_pages.py`). It records a LIVE `web_scrape` run, REPLAYS it with the server stopped (asserts 0 requests and 3 `calls.source_call_id` bindings), then VERIFIES it with the server restarted (asserts 3/3 `call_verifications.is_match = 1`). Ends exit 0. The three negative arms are INTERNAL and asserted on their reason: missing `replay_from` (exit 1), drifted settings (exit 4), changed page under verify (exit 2, run `failed`). Replay/verify settings are GENERATED into `runs/` because `replay_from` must be literal YAML. Use the shipped page fixture; see the README for the current replay inventory and comparison rules. |

### Fixed web search (own fixture server, no credentials)

Run `./examples/fixed_web_search/run_fixture.sh`. The script starts a local
search server on port 8213, runs `web_scrape` with a fixed node URL and row
field mapped to query parameter `q`, and asserts three requests and output
rows, then offline replay and live verification. It refuses to overwrite an existing audit DB or output. The separate
`settings_abn_page.yaml` targets the public ABN Lookup results page as a small
live example; it is not part of the offline fixture check.

`run_fixture.sh` takes a variant: `directory` (the default above), `registry`
(`term` query, HTML articles with detail links), `form` (ordered URL-encoded
POST fields) and `multipart` (text plus a content-addressed file part; a
fourth, malformed input row is routed to the error sink). Each asserts three
HTTP requests and three output rows, then offline replay and live verify.
`pagination` follows one next link per page: six live, six replayed and six
verified calls. `run_batch.py --count 10000` is a hermetic 10,000-row batch
in a temporary directory; it is not part of the offline fixture check.

`./examples/fixed_web_search/run_detail_fixture.sh` runs a separate loopback
search-to-detail pipeline on port 8215. It checks zero, one, and multiple
candidate outcomes, source-to-output lineage, offline replay, and live verify.

### OpenRouter (real API, costs money)

These call real LLM APIs via OpenRouter. Set `ELSPETH_FINGERPRINT_KEY` for audit fingerprints. Requires `OPENROUTER_API_KEY`: export it, put it in a `.env` in the folder you start from (the repository root for the commands here), or name a file with `elspeth --env-file PATH run ...`. No other folder is searched, so a worktree needs its own `.env` or `--env-file`.

**Cost control:** Use `timeout 20` to request a stop after 20 seconds. The current step may take longer to finish.
```bash
timeout 20 elspeth run --settings examples/openrouter_sentiment/settings.yaml --execute
```

| Example | Rows | Typical time | Notes |
|---------|------|-------------|-------|
| `llm_source` | 1 | one request | One static authored prompt emitted as one generated row |
| `openrouter_sentiment` | 5 | ~6s | GPT-4o-mini sentiment |
| `template_lookups` | 5 | ~8s | Claude Haiku with templates |
| `openrouter_multi_query_assessment` | 3 | ~18s | Claude Sonnet multi-query |
| `schema_contracts_llm_assessment` | 3 | >20s | Claude Sonnet — may need longer timeout or resume |

If a pipeline is interrupted, check the recovery message before attempting to resume.

### Azure (skip unless Azure credentials configured)

| Example | Notes |
|---------|-------|
| `azure_blob_sentiment` | Azure Blob Storage source |
| `azure_keyvault_secrets` | Azure Key Vault secrets |
| `azure_openai_sentiment` | Azure OpenAI endpoint |
| `multi_query_assessment` | Azure OpenAI multi-query (settings say `provider: azure`) |
| `azure_search_rag` | Azure AI Search retrieval only (no answer generation) from an existing index; needs `AZURE_SEARCH_ENDPOINT`, `AZURE_SEARCH_INDEX` and a query key |

### Power Automate (real flows; credential-free check is a test)

| Example | Notes |
|---------|-------|
| `power_automate` | HTTP-triggered flow source and sink. A live run needs the flows described in `docs/reference/power-automate.md`. Without credentials, run the two pytest files named in its README; they use the durable flow emulator and block external requests |

### AWS (skip unless AWS credentials configured — billable)

| Example | Notes |
|---------|-------|
| `textract_inline` | Copy JPEG/PNG/single-page PDF files into `input/`, run `python examples/textract_inline/scripts/prepare_document_blobs.py` (stages blobs, writes `settings.generated.yaml`), then `elspeth run --settings examples/textract_inline/settings.generated.yaml --execute`. Each row is one billable `AnalyzeDocument` call. The prepare script does not count PDF pages. Rasterize a multipage PDF into per-page PNGs with `pdf_rasterize` first. |

### Not a runnable pipeline

| Directory | Contents |
|-----------|----------|
| `chaosllm/` | Sample response data (`responses.jsonl`), not a pipeline |

## Troubleshooting

- **Port already in use:** `fuser -k 8199/tcp` (or 8200 for chaosweb)
- **OpenRouter timeout:** Use `timeout <seconds>` wrapper. If the run is resumable, use `elspeth resume <run_id> --settings examples/<name>/settings.yaml --execute`
- **Permission denied on `/app/`:** You're running a container example outside Docker
- **Missing errorworks commands:** Run `uv pip install --force-reinstall errorworks` to regenerate entry points

### 0.6.0 — Multi-Worker & Concurrent Scheduling

`concurrent_scheduler` is pure-data (no server). `multi_worker` and
`multi_worker_showcase` start their own ChaosLLM server inside `run.sh` (with
`--workers 1`), establish a process-scoped fingerprint key when needed, and
orchestrate a leader + `elspeth join` follower(s); run them via their `run.sh`,
not a bare `elspeth run`. Their default ChaosLLM profiles add latency without
terminal faults so the self-verifying launchers have a deterministic clean-run
contract; each README documents a separate opt-in fault profile. (`elspeth
join` takes no `--execute` flag — use it with `elspeth run`.)

```bash
.venv/bin/elspeth run --settings examples/concurrent_scheduler/settings.yaml --execute
./examples/multi_worker/run.sh                      # leader + 1 follower (self-verifying)
WORKERS=3 ./examples/multi_worker_showcase/run.sh   # 4-way, asserts shared work
```

Do not gate dogfood completion on `multi_worker_showcase` (200 items shared across 4
workers — the heaviest of the three). For a bounded smoke, run `multi_worker`
(leader + 1 follower) instead.

| Example | Rows / Work units | Notes |
|---------|-------------------|-------|
| `concurrent_scheduler` | 6 (2×3 CSV rows) | Count-6 rendezvous; proves concurrent scheduling; `elspeth run` only |
| `multi_worker` | 120 (1 JSONL row → 120 exploded items) | `elspeth join` leader+follower; asserts ≥2 workers shared rows; `WORKERS` env |
| `multi_worker_showcase` | 200 (10×20 exploded items) | 4-worker swarm + stats card; asserts ≥2 workers shared outcomes; NOT for dogfood gate |

## One payload folder per database

ELSPETH refuses a payload folder that belongs to another audit database. Every
settings file here therefore names its own `payload_store.base_path`:
usually `examples/<name>/runs/payloads` or a subdirectory per database.
Some variants use `runs_<variant>/` or a separate folder such as `runs/abn_payloads`. Settings files share a folder only when
they share a database. When you delete a database, delete its payload folder
with it, and its change journal if it has one; `./examples/reset.sh` and the
launchers do so. A new example follows
the same rule (`tests/unit/examples/test_payload_folders.py` checks it).

Git ignores everything in the run and output folders except a tracked
`.gitkeep`, which keeps the folder. Never put a `.gitkeep` into a payload
folder: ELSPETH provisions a payload folder only while it is empty.
