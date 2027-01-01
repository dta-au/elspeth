# ELSPETH Examples

This directory contains runnable pipeline examples demonstrating ELSPETH's
features. Most examples have a `settings.yaml` entry point; launchers and named
pipeline entry points are listed below and in each example's README.

## Quick Start

Use a fresh disposable checkout. Some launchers clear earlier results. From the
repository root, install Python 3.14, `uv` and the `sqlite3` command-line tool.
The `dev` extra includes the local ChaosLLM and ChaosWeb servers.

```bash
umask 077
uv sync --frozen --all-extras
source .venv/bin/activate
elspeth run --settings examples/threshold_gate/settings.yaml --execute
ROW_ID=$(sqlite3 -readonly examples/threshold_gate/runs/audit.db "SELECT row_id FROM rows WHERE run_id = (SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1) AND row_index = 1")
elspeth explain --run latest --database examples/threshold_gate/runs/audit.db --row "$ROW_ID" --no-tui
```

Before a live example, check where data goes and who pays below. Keep output
and audit copies private. Load credentials from your approved secret store.

Some examples need setup or use multiple configurations:

| Example | Canonical entry point |
|---------|-----------------------|
| `ab_llm_experiment`, `chaosllm_endurance`, `chaosllm_sentiment`, `document_review_panel`, `llm_ordered_chain`, `reference_join_fork_llm` | `./examples/<name>/run.sh` starts the local server |
| `rate_limited_llm`, `chaosweb` | Start the server first as described in the example |
| `threshold_gate_container` | Follow its Docker instructions |
| `database_sink` | `./examples/database_sink/run.sh` |
| `blob_transforms` (offline) | `./examples/blob_transforms/run.sh` |
| `pdf_rasterize` | `./examples/pdf_rasterize/run.sh` |
| `blob_transforms` (hosted fetch) | `./examples/blob_transforms/run_hosted_fetch.sh` |
| `textract_inline` | `python examples/textract_inline/scripts/prepare_document_blobs.py`, then `elspeth run --settings examples/textract_inline/settings.generated.yaml --execute` |
| `join_refused` | `./examples/join_refused/run.sh` |
| `replay_verify` | `./examples/replay_verify/run.sh` |
| `fixed_web_search` (local fixture) | `./examples/fixed_web_search/run_fixture.sh` |
| `multi_worker` | `./examples/multi_worker/run.sh` |
| `multi_worker_showcase` | `./examples/multi_worker_showcase/run.sh` |
| `statistical_batch_plugins` | Run one `settings_*.yaml` file at a time |

Landscape database names vary between variants. Read the selected YAML or the
individual README before using `elspeth explain`.

## Example Index

### Pure Data Processing (no external APIs)

These examples run locally with no credentials or external services.

| Example | What It Demonstrates |
|---------|---------------------|
| [`threshold_gate`](threshold_gate/) | Simplest gate — one numeric threshold, two routes and a gate error sink |
| [`boolean_routing`](boolean_routing/) | Gate routing based on a string field value |
| [`explicit_routing`](explicit_routing/) | Declarative `on_success`/`input` wiring pattern |
| [`error_routing`](error_routing/) | `on_error` diversion to quarantine sinks |
| [`deep_routing`](deep_routing/) | 5 chained gates, 3 transforms, 8 sinks — complex decision tree |
| [`fork_coalesce`](fork_coalesce/) | Fork/join DAG pattern — parallel paths merged with configurable policy (includes ARCH-15 per-branch transforms variant) |
| [`row_union_ab_experiment`](row_union_ab_experiment/) | Fork-based A/B experiment — `row_union` releases both variant branches as one correlated group in long format; variants cover pooled and paired statistics, screening with reject routing, and list-form branches |
| [`batch_aggregation`](batch_aggregation/) | Count-triggered aggregation with group-by statistics |
| [`batch_error_routing`](batch_error_routing/) | One wrongly typed value fails its whole aggregation batch: every row of it goes to the `on_error` sink with its original values and a value-free reason; three configs — a quarantine sink, `on_error: discard`, and a declared `value_transform` output type that routes the bad row before the batch (all exit 1 by design) |
| [`batch_rank_passthrough`](batch_rank_passthrough/) | Aggregation `output_mode: passthrough`: `batch_rank` ranks each prompt's candidates by judge score within the batch and the SAME tokens continue to a shortlist gate; a null score passes through unranked. `settings_transform.yaml` runs the same pipeline in `transform` mode to contrast the lineage (both exit 0) |
| [`report_assemble`](report_assemble/) | Assemble text rows into paginated markdown reports with flush metadata |
| [`statistical_batch_plugins`](statistical_batch_plugins/) | Statistical batch QA: distributions, experiments, classifier metrics, paired preferences, drift, outliers, data quality, top-k, thresholds, and effect sizes |
| [`deaggregation`](deaggregation/) | 1-to-N row expansion via `batch_replicate` |
| [`json_explode`](json_explode/) | Expand nested JSON arrays into individual rows |
| [`scope_collector`](scope_collector/) | `scopes:` + `collectors:` — the barrier that closes an EXPAND group. `require_all` vs `best_effort` on a document with one lost page: no statistic at all, or a mean over the survivors |
| [`transform_pipeline`](transform_pipeline/) | Normalize CSV field types, then compute derived values with `type_coerce` and `value_transform` |
| [`reference_join`](reference_join/) | Enrich a row from a keyed reference table bound as configuration; five configs — flat CSV, nested JSON with a sparse entry, multiple tables, chained lookups, and the default `on_miss: fail` quarantining an unknown key (exit 1 by design) |
| [`reference_join_chain`](reference_join_chain/) | One `reference_join` node: customer lookup produces a region, then the next internal lookup consumes it to select a support policy; original-row quarantine on either miss |
| [`file_inject`](file_inject/) | Write the whole content of files bound as configuration into row fields; three configs — `select` one file per row by its `type` (a text, a JSON and a CSV file, so all three value shapes appear), `all` files on every row, and the default `on_miss: fail` routing a row whose type has no entry (exit 1 by design) |
| [`database_sink`](database_sink/) | Write pipeline output to SQLite via `./examples/database_sink/run.sh`, which provisions the operator-owned target and effect ledger |
| [`checkpoint_resume`](checkpoint_resume/) | Crash recovery via checkpointing and `elspeth resume` |
| [`retention_purge`](retention_purge/) | Check the cleanup refusal and inspect retained payloads |
| [`blob_transforms`](blob_transforms/) | Blob-backed ingestion: offline CSV expansion via `run.sh`, plus opt-in hosted tutorial HTML fetch via `run_hosted_fetch.sh` |
| [`pdf_rasterize`](pdf_rasterize/) | Multipage PDF to PNG page rows via `run.sh`, with a malformed-document quarantine |
| [`audit_export`](audit_export/) | Export the Landscape audit trail to JSON |
| [`landscape_journal`](landscape_journal/) | Event journaling for real-time audit monitoring |
| [`multi_flow`](multi_flow/) | Two independent named source flows in one run |
| [`multi_source_queue`](multi_source_queue/) | Multiple named sources fan into a durable pass-through queue |
| [`schema_contracts_demo`](schema_contracts_demo/) | DAG-time schema validation (`guaranteed_fields` / `required_input_fields`) |
| [`large_scale_test`](large_scale_test/) | Performance testing with large datasets |

### Container Deployment

| Example | What It Demonstrates |
|---------|---------------------|
| [`threshold_gate_container`](threshold_gate_container/) | The threshold-gate pipeline packaged with `/app/pipeline/` paths for Docker |

### RAG retrieval (Azure AI Search)

Retrieval uses the `azure_ai_search` transform. The Chroma examples were
removed in 0.8.18 with Chroma support.

| Example | What It Demonstrates |
|---------|---------------------|
| [`azure_search_rag`](azure_search_rag/) | RAG retrieval against an existing Azure AI Search index — field mapping, search modes, score ranges, managed identity (requires `AZURE_SEARCH_ENDPOINT`, `AZURE_SEARCH_INDEX`, `AZURE_SEARCH_API_KEY`) |

### 0.6.0 — Multi-Worker & Concurrent Scheduling

New in 0.6.0: examples that demonstrate concurrent in-process token scheduling
(ADR-026) and multi-worker packs (ADR-030, `elspeth join`).

| Example | What It Demonstrates |
|---------|---------------------|
| [`concurrent_scheduler`](concurrent_scheduler/) | Count-6 two-source rendezvous — proves the scheduler holds multiple token lifecycles open at once (pure-data, self-verifying) |
| [`multi_worker`](multi_worker/) | `elspeth join` — leader + follower(s) share one RUNNING run; asserts ≥2 workers shared the rows (ChaosLLM, self-verifying) |
| [`join_refused`](join_refused/) | The same admission path **refusing** — a follower whose settings differ from the leader's by one scalar is rejected with `JoinRefusedError` and registers nothing, while a matching follower keeps working (ChaosLLM, self-verifying) |
| [`multi_worker_showcase`](multi_worker_showcase/) | 4-worker swarm with live stats and a shared-work assertion (ChaosLLM, self-verifying) |

### OpenRouter LLM (real API — requires `OPENROUTER_API_KEY`)

Row data goes to OpenRouter and the model provider at your account’s expense.
Obtain an [OpenRouter API key](https://openrouter.ai/keys) and export it
as `OPENROUTER_API_KEY`. Load the saved `ELSPETH_FINGERPRINT_KEY` for audit fingerprints.
For a new installation, generate the [fingerprint key](../docs/reference/environment-variables.md#elspeth_fingerprint_key)
once with `openssl rand -hex 32` and keep it in your secret store for reuse.
The multi-query stress example schedules 5,000 queries before retries.

| Example | What It Demonstrates |
|---------|---------------------|
| [`llm_source`](llm_source/) | One authored prompt becomes one generated row through the source-native `llm` plugin |
| [`openrouter_sentiment`](openrouter_sentiment/) | Single-query sentiment analysis (sequential and pooled modes) |
| [`openrouter_multi_query_assessment`](openrouter_multi_query_assessment/) | Multi-query matrix (case studies x criteria) with stress/overflow variants |
| [`schema_contracts_llm_assessment`](schema_contracts_llm_assessment/) | LLM pipeline with DAG-time schema contract validation |
| [`template_lookups`](template_lookups/) | Jinja2 template-driven prompts with lookup data |

### Azure (requires Azure credentials)

Azure charges your subscription for service use. Review which files, rows and prompts go to each service before running.

| Example | What It Demonstrates |
|---------|---------------------|
| [`azure_openai_sentiment`](azure_openai_sentiment/) | Azure OpenAI endpoint (sequential and pooled) |
| [`azure_blob_sentiment`](azure_blob_sentiment/) | Azure Blob Storage source with LLM processing |
| [`azure_keyvault_secrets`](azure_keyvault_secrets/) | Secret resolution from Azure Key Vault |
| [`multi_query_assessment`](multi_query_assessment/) | Azure-backed multi-query assessment matrix |

### Power Automate

[Power Automate](power_automate/) uses two secret flow trigger URLs.
The source reads a snapshot in pages. The sink checks the status of each
delivery by ID when reconciling writes. Start with the credential-free check.

### AWS (requires AWS credentials)

Document contents go to Amazon Textract. Your AWS account pays for analysis.

| Example | What It Demonstrates |
|---------|---------------------|
| [`textract_inline`](textract_inline/) | Synchronous Amazon Textract analysis of local documents: stage JPEG/PNG/single-page PDF blobs, `blob_rows` custody rows, one billable audited `AnalyzeDocument` per row |

### ChaosLLM / ChaosWeb (local fault injection — no provider API keys needed)

These examples use local fault injection servers to test pipeline resilience
without real API credentials or OpenRouter traffic. The ChaosLLM settings still
contain a fake `api_key` field required by the OpenAI-compatible client.
Convenience launchers generate a process-scoped `ELSPETH_FINGERPRINT_KEY` so
ELSPETH can safely fingerprint that field; manual commands must set one as
shown in the individual READMEs.

| Example | What It Demonstrates |
|---------|---------------------|
| [`chaosllm_sentiment`](chaosllm_sentiment/) | Sentiment analysis against ChaosLLM (mirrors `openrouter_sentiment`) |
| [`llm_ordered_chain`](llm_ordered_chain/) | One `llm` node: typed receipt extraction feeds a later policy query through ordered internal bindings; local request-sensitive fixture and audited dependency checks |
| [`ab_llm_experiment`](ab_llm_experiment/) | Two-arm A/B over ChaosLLM; `run.sh` starts its own server, runs all three configs and self-verifies each |
| [`reference_join_fork_llm`](reference_join_fork_llm/) | Enrich once with `reference_join`, then fork into two LLM branches on separate endpoints and merge with a `require_all` / `merge: nested` coalesce; `run.sh` starts both ChaosLLM servers with zero fault injection |
| [`document_review_panel`](document_review_panel/) | Two-reviewer panel per page over ChaosLLM; `run.sh` runs the clean, cascade and run-as-one-row configs and self-verifies each |
| [`chaosllm_endurance`](chaosllm_endurance/) | Multi-query endurance test with fault injection |
| [`rate_limited_llm`](rate_limited_llm/) | LLM pipeline with rate limiting (30 req/min cap) |
| [`chaosweb`](chaosweb/) | Web scraping resilience with ChaosWeb fault injection |
| [`chaosllm`](chaosllm/) | Response data used by ChaosLLM server (not a runnable pipeline) |

### Replay and Verify (local fixture server, no credentials)

| Example | What It Demonstrates |
|---------|---------------------|
| [`replay_verify`](replay_verify/) | `run_mode: live` → `replay` → `verify` against one recorded run. `web_scrape` fetches pages from a deterministic local server, then replay answers from the audit trail with the server stopped, and verify re-fetches and records a verdict per call in `call_verifications`. `run.sh` also asserts three negative cases: a missing `replay_from` run, drifted settings, and a changed page. The README lists the current replay and verification limits |
| [`fixed_web_search`](fixed_web_search/) | A fixed node URL plus a row-mapped query value; the local fixture and ABN Lookup configuration use different addresses and query names. The fixture runner asserts three live requests, offline replay, and three matching verification calls. |

### Expected Non-Complete Demonstrations

Some examples deliberately exercise failure accounting:

| Example or variant | Expected result |
|--------------------|-----------------|
| `deep_routing`, `error_routing` | `PARTIAL`, exit 1; packaged blocked-content rows reach quarantine |
| `pdf_rasterize` | `PARTIAL`, exit 1; 1 malformed PDF is quarantined by design (3 page rows still succeed) |
| `fork_coalesce/settings_union_fail.yaml` | `FAILED`, exit 2; every row's group fails `union_field_collision` (the run never aborts) |
| `row_union_ab_experiment/settings_screened_at_settlement.yaml` | `PARTIAL`, exit 1; screened pairs fail closed and remain audited |
| `scope_collector/settings.yaml` | `PARTIAL`, exit 1; one page is malformed by construction and `require_all` withholds that document's statistics |
| `scope_collector/settings_best_effort.yaml` | `PARTIAL`, exit 1; the same lost page, but `best_effort` still reports over the survivors |
| `ab_llm_experiment/settings_arm_loss.yaml` | `PARTIAL`, exit 1; 3 of 24 cases lose one arm and each surviving sibling is invalidated with it |
| `document_review_panel/settings_incomplete.yaml` | `PARTIAL`, exit 1; one page loses a reviewer, so the page and then the document verdict fail closed |
| `document_review_panel/settings_run_as_row.yaml` | `PARTIAL`, exit 1; the same loss with the run as a single row — nothing is published, and the empty sink is the pass |
| `batch_error_routing/settings.yaml` | `PARTIAL`, exit 1; 1 wrongly typed amount fails its batch, and all 3 rows of that batch reach `failed_batches` |
| `batch_error_routing/settings_discard.yaml` | `PARTIAL`, exit 1; the same failed batch under `on_error: discard`, its 3 rows recorded as quarantined |
| `batch_error_routing/settings_declared.yaml` | `PARTIAL`, exit 1; a declared `amount_cents: int` routes the 1 bad row before the batch, and every batch completes |
| ChaosLLM / ChaosWeb realistic fault profiles | Stochastic `COMPLETED`, `PARTIAL`, or preflight failure depending on injected faults; verify every ingested row reached a result or error sink |

## Resetting examples

Check `landscape.url` and `payload_store.base_path` in the selected settings.
For example, `threshold_gate` keeps `audit.db` and `payloads/` together in
`runs/`. Some variants use `runs_<variant>/`. ELSPETH refuses a payload
directory that belongs to another audit database.

Use a fresh checkout for a fresh run. Keep each database, its journal, payloads
and outputs unchanged with the application that wrote them. `examples/reset.sh`
clears audit records across **all** examples, including variant folders.

---

## If You Want to See...

| You want to learn about... | Look at... |
|---------------------------|-----------|
| **How wiring works** | [`explicit_routing`](explicit_routing/) — the canonical minimal example |
| **Named source roots** | [`multi_source_queue`](multi_source_queue/) — two sources feeding one queue |
| **Independent flows in one run** | [`multi_flow`](multi_flow/) — two source→transform→sink branches with shared audit |
| **Simple routing** | [`threshold_gate`](threshold_gate/) or [`boolean_routing`](boolean_routing/) |
| **Complex decision trees** | [`deep_routing`](deep_routing/) — 5 gates, 8 sinks, 9-node longest path |
| **Fork/join patterns** | [`fork_coalesce`](fork_coalesce/) — parallel paths with merge policies |
| **Fork/union patterns (A/B)** | [`row_union_ab_experiment`](row_union_ab_experiment/) — both branches kept as separate correlated rows for cross-variant statistics |
| **A/B testing two prompts or two models** | [`ab_llm_experiment`](ab_llm_experiment/) — each arm calls ChaosLLM; one config varies the prompt, the other the model |
| **What a lost fork branch costs** | [`ab_llm_experiment`](ab_llm_experiment/) `settings_arm_loss.yaml` — a lost arm invalidates its sibling, so the row contributes nothing |
| **Fork nested inside a batch group** | [`document_review_panel`](document_review_panel/) — two LLM reviewers per page, pages closed by a collector, documents summarised at run level |
| **Making an entire run fail closed** | [`document_review_panel`](document_review_panel/) `settings_run_as_row.yaml` — encapsulate the run as one row so a scope's `require_all` spans the whole corpus |
| **Closing an expand group (completeness)** | [`scope_collector`](scope_collector/) — a collector barrier, and the `require_all` / `best_effort` policy that decides what an incomplete group means |
| **Error handling / quarantine** | [`error_routing`](error_routing/) — `on_error` diversion pattern |
| **Aggregation (N to 1)** | [`batch_aggregation`](batch_aggregation/) — count triggers, group-by stats; [`report_assemble`](report_assemble/) — paginated markdown reports |
| **A failed batch (N rows, one bad)** | [`batch_error_routing`](batch_error_routing/) — the whole batch fails and `on_error` takes every row of it; the reason names field and types, never the value |
| **Annotating a batch but keeping every row (passthrough)** | [`batch_rank_passthrough`](batch_rank_passthrough/) — rank within a batch, then route on the rank; the token that reaches the sink is the one the source created |
| **Statistical batch QA** | [`statistical_batch_plugins`](statistical_batch_plugins/) — prompt/model score comparisons, classifier metrics, drift, outlier annotation, data quality, top-k, thresholds, and effect sizes |
| **Deaggregation (1 to N)** | [`deaggregation`](deaggregation/), [`json_explode`](json_explode/), or [`blob_transforms`](blob_transforms/) |
| **PDF to page images** | [`pdf_rasterize`](pdf_rasterize/) — one PNG page row per page, with malformed-document quarantine |
| **Type normalization and derived fields** | [`transform_pipeline`](transform_pipeline/) — coerce CSV strings to typed values, then compute dependent fields |
| **LLM as a source (no input rows)** | [`llm_source`](llm_source/) — one static authored prompt produces one generated row |
| **LLM integration (quick start)** | [`openrouter_sentiment`](openrouter_sentiment/) — simplest real LLM pipeline |
| **LLM without API keys** | [`chaosllm_sentiment`](chaosllm_sentiment/) — same pipeline, local ChaosLLM server |
| **Multi-query LLM matrices** | [`openrouter_multi_query_assessment`](openrouter_multi_query_assessment/) — case studies x criteria |
| **Several questions about one row at the same time** | [`openrouter_multi_query_assessment`](openrouter_multi_query_assessment/) — `pool_size` with `queries` |
| **Rate limiting** | [`rate_limited_llm`](rate_limited_llm/) — throttled API calls with ChaosLLM |
| **Schema contracts** | [`schema_contracts_demo`](schema_contracts_demo/) (pure data) or [`schema_contracts_llm_assessment`](schema_contracts_llm_assessment/) (with LLM) |
| **Jinja2 templates** | [`template_lookups`](template_lookups/) — lookup data and template-driven prompts |
| **Web scraping** | [`chaosweb`](chaosweb/) — fault-injected scraping with content gates |
| **Fixed-site web search** | [`fixed_web_search`](fixed_web_search/) — row-sourced search terms against a fixed URL |
| **Database output** | [`database_sink`](database_sink/) — write to SQLite or PostgreSQL |
| **Replaying or re-verifying a recorded run** | [`replay_verify`](replay_verify/) — `run_mode: replay` / `verify` with `replay_from`, verdicts in `call_verifications` |
| **Crash recovery / resume** | [`checkpoint_resume`](checkpoint_resume/) — checkpoint + Ctrl-C + `elspeth resume` |
| **Graceful shutdown** | [`checkpoint_resume`](checkpoint_resume/) — covers Ctrl-C shutdown behaviour |
| **Payload retention / blob refs** | [`retention_purge`](retention_purge/) shows how to inspect retained files after cleanup is refused. [`blob_transforms`](blob_transforms/) fetches and stores blobs and expands CSV blobs. |
| **Audit trail export** | [`audit_export`](audit_export/) — JSON export with optional signing |
| **Event journaling** | [`landscape_journal`](landscape_journal/) — real-time audit event stream |
| **Azure integration** | [`azure_openai_sentiment`](azure_openai_sentiment/), [`azure_blob_sentiment`](azure_blob_sentiment/), [`azure_keyvault_secrets`](azure_keyvault_secrets/) |
| **Docker deployment** | [`threshold_gate_container`](threshold_gate_container/) — containerised pipeline |
| **Retry under faults** | [`chaosllm_endurance`](chaosllm_endurance/) — 5 attempts with exponential backoff against ChaosLLM |
| **Stress testing** | [`large_scale_test`](large_scale_test/) or [`chaosllm_endurance`](chaosllm_endurance/) |
| **RAG against Azure AI Search** | [`azure_search_rag`](azure_search_rag/) — hybrid retrieval from an existing index |
