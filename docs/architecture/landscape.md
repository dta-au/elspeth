# Landscape System Architecture

Maintained subsystem reference for 0.8.23.

Landscape is ELSPETH's audit database and lineage read model. It records run
configuration, source rows, DAG nodes and edges, token lineage, node execution
states, external calls, routing events, terminal outcomes, checkpoints, durable
sink and coalesce effects, export snapshots, artifacts, and sidecar-journal
publication.

The maintained system-level overview lives in
[ARCHITECTURE.md](../../ARCHITECTURE.md). This document focuses on the
Landscape subsystem.

## Schema authority

[`schema.py`](../../src/elspeth/core/landscape/schema.py) owns the SQLAlchemy
metadata, constraints, indexes, and `SQLITE_SCHEMA_EPOCH`. ELSPETH 0.8.23
requires Landscape epoch 61 and Sessions epoch 90. Startup accepts an empty
unstamped target or the exact current schema. A fresh Landscape has one
`system_state` row at generation zero. A null `closed_at` means open.
The row is excluded from audit exports and MCP queries.

Epoch 61 numbers the attempts of each output effect in their order.

Epoch 60 records which reading
of a source produced each row and the order of refusals within each source.
The stored text of an accepted row keeps field order and number forms.

Epoch 59 records each declared secret access. Web accesses commit a begin
followed by one terminal outcome. Command-line accesses commit completed
outcomes together. An access made
before run creation can be linked to that run. The same epoch records each
external call when it is admitted, with its effect, and settles it once with
the time of its outcome. Epoch 58 records the order in which a step emits
siblings. Epoch 57 records each run's
payload mode. Runs with a payload store also record the namespace and
input roles. Provision both databases and the payload folder together.
Sessions records the current version separately from unfinished Composer edits
and records credential findings with detector version 4.

Epoch 56 added `cut_short` to `run_sources.lifecycle_state` for a source
that stopped before the end of its input. `cut_short_error_id` names the
validation error that says why. Epoch 55 added `node_states.claim_first_attempt`
to identify the first attempt of a claim. Replay and verify repeat the
attempts of the last claim at a node. Epoch 54 links each failed row
awaiting sink delivery to the decision that routed it there. Recovery checks
that decision against the original scheduler event before claiming the row.
Epoch 53 introduced the payload ledger and bound a payload store to its
Landscape database. Preserve each earlier database and payload store
together with the application that wrote them.
Epoch 52 added the run's effective policy in
`runs.rate_limit_policy_json` and separated `calls.limiter_wait_ms` from
`calls.latency_ms`. Epoch 51 added `run_prompt_inputs`, which records the approved prompt
file identity and content hash a Web run admitted, written in the same
transaction as the run's `runs` row (with a foreign key to it) and before any
provider call. Epoch 50 added durable provider-attempt identity on run calls.
The [schema compatibility runbook](../runbooks/staging-session-db-recreation.md)
requires preserving incompatible stores and provisioning explicitly new compatible
targets. It also retains earlier cutovers as historical reference and covers
preservation of the separate local authentication store.

Source-file and tool counts are transient inventories, not subsystem contracts.
Use the live schema metadata and the [MCP guide](../guides/landscape-mcp-analysis.md)
when inspecting the installed system.

## Trust Model

Landscape data is Tier 1: it is ELSPETH's own audit evidence. The subsystem
should fail loudly on corrupt, cross-run, or internally inconsistent audit data
instead of coercing it into a plausible answer.

Important consequences:

- Row, token, node, and run ownership checks are part of the read and write
  contract.
- Composite keys and composite foreign keys are intentional, not incidental
  schema noise.
- Token outcomes use the ADR-019 two-axis model: `completed`, `outcome`, and
  `path`.
- External calls have exactly one parent: either a node state or a source/sink
  operation.
- Landscape retains the recorded hash and reference when a file is missing.
  The payload store records `payload_missing` or `payload_damaged` in
  `run_coordination_events` once per run, file and kind. ELSPETH 0.8.22
  removes no stored payload files.
- Per-source schema contracts and per-source lifecycle state (ADR-025) live
  in `run_sources`. The singular run-level `contract_json` writer has been
  removed; resume of a run with no `run_sources` rows raises
  `EmptyResumeStateError` rather than reconstructing a fabricated contract.
- Scheduler lease ownership is CAS-gated (ADR-026). A row in
  `token_work_items.status = 'leased'` with `NULL` or empty `lease_owner` is
  a Tier-1 invariant violation; the schema enforces the invariant
  structurally via `ck_token_work_items_lease_owner_required_when_leased`.
  Mismatched `expected_lease_owner` on a state-changing call raises
  `AuditIntegrityError`; scheduler row tampering is a crash-on-anomaly
  scenario, not a recoverable one.
- Routing events are run-scoped as of schema epoch 22. `routing_events.run_id`
  participates in composite foreign keys to `node_states(state_id, run_id)` and
  `edges(edge_id, run_id)`, so a stored gate decision cannot accidentally bind
  to a state or edge from another run.
- Token ancestry and validation-error associations are run-scoped as of epoch
  29. A token parent or quarantined-row link cannot bind to evidence from a
  different run.
- Sink and audit-export publication is represented as a durable effect stream.
  `UNKNOWN` is a valid blocked recovery result when target evidence cannot prove
  whether a request committed; it is never coerced into permission to retry.

## Module Layout

`src/elspeth/core/landscape/` is split by repository responsibility:

| Module | Responsibility |
|--------|----------------|
| `schema.py` | Authoritative SQLAlchemy Core table definitions, constraints, indexes, and schema epoch. |
| `database.py` | Database construction, validation, SQLite/PostgreSQL connection handling. |
| `_database_ops.py` | Shared database operation helpers. |
| `factory.py` | Composition point for repository instances and plugin audit writer adapters. |
| `run_lifecycle_repository.py` | Run creation, status, export status, runtime manifest, attribution, run-level metadata, and per-source lifecycle in `run_sources`. |
| `data_flow_repository.py` | Rows, tokens, token parents, token outcomes, validation errors, and transform errors. Enforces source-row identity invariants on write (`source_row_index` / `ingest_sequence` are non-fabricable). |
| `execution_repository.py` | Node states, routing events, calls, operations, batches, artifacts, audit-export snapshots, and the sink-effect repository surface. |
| `scheduler_repository.py` | Durable token scheduler (`token_work_items`): claim/lease, CAS-gated state transitions, expired-lease recovery, pending-sink handoff. ADR-026 authoritative surface. |
| `query_repository.py` | Lineage and audit read queries used by explain/MCP/export paths. |
| `model_loaders.py` | Tier-1 row-to-model validation. |
| `exporter.py` | Audit export assembly. |
| `formatters.py` | Human-facing lineage formatting. |
| `reproducibility.py` | Reproducibility grade calculation. |
| `query_repository.py` and `execution/calls.py` | Row and call readers report `missing` when a referenced file is absent. |
| `auth_audit_repository.py` | Web/auth audit records. |

There is no longer a monolithic `core/landscape/recorder.py` file. Older docs
that refer to that file are historical snapshots.

## Table Groups

The main table groups are below; the schema metadata is the complete inventory.

| Group | Tables |
|-------|--------|
| Run metadata and admission | `runs`, `run_start_admissions`, `run_attributions`, `auth_events`, `preflight_results`, `secret_resolutions`, `run_web_plugin_policy` |
| Schema identity | `elspeth_schema_identity` |
| Multi-source ingestion (ADR-025) | `run_sources` |
| Static graph | `nodes`, `edges` |
| Data flow | `rows`, `tokens`, `token_parents`, `token_outcomes` |
| Durable scheduler (ADR-026) | `token_work_items`, `scheduler_events` |
| Run coordination (ADR-030) | `run_coordination`, `run_coordination_events`, `run_workers` |
| Unified lineage and group accounting | `token_lineage_frames`, `group_records`, `group_losses`, `collector_group_failures` |
| Execution and outputs | `node_states`, `operations`, `calls`, `routing_events`, `artifacts` |
| Batching and aggregation | `batches`, `batch_members`, `batch_outputs`, `aggregation_results`, `aggregation_result_outputs`, `aggregation_result_members` |
| Replay and verification | Source-call linkage on `calls`, `call_verifications` |
| Errors | `validation_errors`, `transform_errors` |
| Recovery | `checkpoints` |
| Durable coalesce | `coalesce_effects`, `coalesce_effect_members` |
| Durable sink effects | `sink_effect_streams`, `sink_effects`, `sink_effect_members`, `sink_effect_attempts`, `sink_effect_export_snapshots` |
| Audit-export snapshots | `audit_export_snapshots`, `audit_export_snapshot_chunks` |
| Sidecar journal | `sidecar_journal_outbox` |

### Artifact logical-effect identity

`artifacts.idempotency_key` is an opaque logical-effect key scoped by `run_id`.
A non-null key is unique within the run, and an identical registration returns
the first artifact while a divergent retry raises a Tier-1 integrity error.

An artifact has exactly one production authority: a historical node state or a
durable sink effect. Effect-backed artifacts carry a composite reference to
`sink_effects(effect_id, run_id, sink_node_id)` and are registered from the
effect's immutable final descriptor. The artifact records whether publication
was performed and whether its evidence was returned, reconciled, inherited, or
virtual. Audit identity therefore converges with external-effect identity
rather than being added as an unrelated row after I/O.

### Durable sink and export effects

Every supported sink publication follows one persisted lifecycle:

```text
RESERVED -> PREPARED -> IN_FLIGHT -> FINALIZED
```

- `sink_effect_streams` orders all effects of one output in a run and prevents
  a successor from overtaking an uncertain predecessor. An output that is a
  normal target and another output's fallback has one stream; each effect and
  member records in which role its rows came.
- `sink_effects` stores the immutable target binding and plan, current fenced
  lease generation, reconciliation result, and final descriptor.
- `sink_effect_members` binds the ordered pipeline tokens and per-member
  outcome evidence. Failsink members retain the exact primary effect that
  produced them.
- `sink_effect_attempts` records inspect, commit, and reconcile intent before
  the adapter call, then records returned, response-lost, or error state.
  Each effect numbers its attempts from zero in `attempt_ordinal`. A reused
  intent keeps its number through dispatch and settlement. Exports preserve
  that number in `attempt_index`. Timestamps record when the work happened.
  The evidence of a response-lost attempt can name a cause: `result_refused` (the
  returned result was refused, with the type of the refusal), `error_answers`
  (every request of the write got an HTTP error answer, with the ordered list
  of statuses) or `not_sent` (the client reported that no part of the request
  left). Without a cause, no answer is on record.
- `audit_export_snapshots` and `sink_effect_export_snapshots` bind a sealed
  export snapshot to the effect that publishes it.

After a lost response, the coordinator may publish again only when the adapter
proves the exact plan was not applied. A proven application finalizes without
another commit; an `UNKNOWN` result remains blocked. Run-scoped ancestry and
error links keep recovery evidence bound to the effect's original members.
The sidecar journal outbox is written in the audit transaction, so journal
publication can recover without inventing a new audit event.

### Unified lineage and group accounting

`token_lineage_frames` and scheduler `lineage_path_json` are the lineage
authority. The retired `fork_group_id`, `expand_group_id`, and `branch_name`
columns are not alternate readers. `join_group_id` identifies a merge event,
not a lineage path. `group_records` and `group_losses` retain group lifecycle
and losses; `collector_group_failures` records a failed collector verdict even
when no member arrived. The [token lifecycle](token-lifecycle.md) explains how
these records relate to terminal outcomes and recovery.

`ix_group_losses_unadopted`, partial on `(run_id, recorded_at, loss_id)` where
`adopted_epoch IS NULL`, holds the losses that a leader still has to replay.
`ix_group_records_empty`, partial on
`(run_id, kind, closes_group_id, group_id)` where `member_count = 0`, holds
the groups without members. Every intake pass of a run with a collector looks
there for the empty groups that no verdict has closed.

### Multi-source ingestion (ADR-025)

`run_sources` records per-source lifecycle state, per-source schema
contract, and per-source plugin configuration hash for every named source in a
run. The singular `runs.contract_json` writer has been removed; per-source
contracts are the single source of truth.

| Column | Type | Notes |
|--------|------|-------|
| `run_id` | `String(64)` NOT NULL | FK to `runs.run_id`; composite PK with `source_node_id`. |
| `source_node_id` | `String(64)` NOT NULL | Composite PK with `run_id`; composite FK to `(nodes.node_id, nodes.run_id)`. |
| `source_name` | `String(64)` NOT NULL | Operator-facing name; unique per run via `UniqueConstraint(run_id, source_name)`. |
| `plugin_name` | `String(128)` NOT NULL | Source plugin identifier. |
| `lifecycle_state` | `String(32)` NOT NULL | One of `ready`, `loading`, `exhausted`, `cut_short`, `interrupted` (enforced by `ck_run_sources_lifecycle_state`). Mirrors `RunSourceLifecycleState`. `exhausted`: read to its end. `cut_short`: stopped before its end. |
| `cut_short_error_id` | `String(32)` | FK to `validation_errors.error_id`: the refusal that says why the source stopped. Set if and only if `lifecycle_state` is `cut_short` (`ck_run_sources_cut_short_error`). |
| `config_hash` | `String(64)` NOT NULL | Hash of plugin config at registration. |
| `schema_json` | `Text` | Declared schema (raw form). |
| `schema_contract_json` | `Text` | Resolved per-source `SchemaContract` (authoritative for resume). |
| `schema_contract_hash` | `String(32)` | Canonical hash prefix of `schema_contract_json` for drift detection. |
| `field_resolution_json` | `Text` | Per-field resolution metadata (original_name, normalised name). |
| `recorded_at` | `DateTime(tz)` NOT NULL | When the row was persisted. |

Indexes: `ix_run_sources_run`, `ix_run_sources_source_name`.

The order in which a run used its sources stands in `nodes.sequence_in_pipeline`
of the source nodes. The order of the branches of a coalesce or row_union node
stands in `branch_order` in its `nodes.config_json`. `runs.settings_json` is
canonical JSON with sorted keys and does not show either order.

### Sealed finite-source recovery

With `snapshot_for_resume: true`, a single CSV/JSON source records a bounded,
content-addressed snapshot of its complete validated emission stream before
downstream processing. A completed `source_load` operation binds metadata to
the snapshot payload. Resume requires that unique completed operation and
validates the metadata hash, exact snapshot version, source identity, contracts,
and retained bytes. It restores quarantined emissions with their original
validation-error identities rather than recording a new classification.
The last line of the snapshot says whether the source was read to its end, or
why not; the resume refuses a snapshot that disagrees with the recorded
`lifecycle_state`.

The source lifecycle must have completed before recovery; partial ingestion
has no live-file fallback. Snapshot eligibility does not override checkpoint,
graph, coordination, or external-effect admission. See the
[resume runbook](../runbooks/resume-failed-run.md) for supported sources and limits.

The payload ledger binds the store and its namespaces in
`payload_store_identity` and `payload_namespaces`. Review grants and
import decisions use `payload_grants` and `payload_imports`.
`payload_uses` distinguishes registered content, files supplied by a Web
user and review snapshots. A file on disk or a supply record alone does
not establish registration. `payload_refusals` records which row and step
could not use a reference. See [payload storage](../runbooks/database-maintenance.md#payload-retention).

### Replay, verification, and portable export

Replay restores recorded source rows and external responses without live
provider calls. Verify reads current sources and makes admitted external calls
to compare their results with the source run. `calls` links replayed and
verified calls to the original source call; `call_verifications` records
comparison evidence. Missing or incompatible retained evidence cannot silently
downgrade either mode to live execution. Both modes write a new audit run and
suppress configured sink publication. See the
[dated replay/verify design](design-notes/replay-verify-runtime-contract.md).

Audit-export reservations reuse the original durable effect and stream
position on exact retry. Delivered JSON or CSV evidence can be checked without
opening the original Landscape database using `elspeth audit-export verify`.
The verifier captures bounded regular files into private storage and checks
that snapshot's signatures, hashes, projections, and manifest. Its artifact
digest identifies the verified bytes; it does not grant continued custody of
the original path. See the [export guarantees](../release/guarantees.md).

### Durable scheduler (ADR-026)

`token_work_items` is the durable unit of work for the token scheduler.
Every scheduled continuation (initial ingest, downstream node hop, barrier
resolution, pending-sink handoff) writes a row before any in-memory
`WorkItem` is touched. The scheduler row is authoritative for resume;
in-memory `pending_items` is a cache and must never diverge from the
durable row (`SCREAM` invariant in the drain loop).

| Column | Type | Notes |
|--------|------|-------|
| `creation_seq` | Database-generated 64-bit integer PK | Insertion order within a step's emissions. Survives retry. |
| `work_item_id` | `String(64)` UNIQUE NOT NULL | `sha256(f"{run_id}:{token_id}:{node_id or '<terminal>'}:{attempt}")` — deterministic. |
| `run_id` | `String(64)` NOT NULL | Indexed; tenant of the work item. |
| `token_id` | `String(64)` NOT NULL | Composite FK to `(tokens.token_id, tokens.run_id)`. |
| `row_id` | `String(64)` NOT NULL | Composite FK to `(rows.row_id, rows.run_id)`. |
| `node_id` | `String(64)` | Composite FK to `(nodes.node_id, nodes.run_id)`; `NULL` for terminal-handoff rows. |
| `step_index` | `Integer` NOT NULL | Secondary ordering within a token's lifetime. |
| `ingest_sequence` | `Integer` NOT NULL | Cross-source ordering primitive; mirrors `rows.ingest_sequence`. |
| `row_payload_json` | `Text` NOT NULL | Cached row payload. Terminal work is scrubbed. Failed work keeps the row while recovery still owes work. |
| `status` | `String(32)` NOT NULL | One of `ready`, `leased`, `blocked`, `pending_sink`, `terminal`, `failed`. |
| `queue_key`, `barrier_key` | `String(128)` | Used by QUEUE fan-in and barrier-join coalesce. |
| `on_success_sink` | `String(128)` | Sink-bound continuation (preserved across resume). |
| `pending_sink_name` | `String(128)` | Set when the row is in `pending_sink`. |
| `pending_outcome` / `pending_path` / `pending_error_hash` / `pending_error_message` | `String(32)` / `String(64)` / `String(64)` / `Text` | Pre-computed sink-outcome record so the transform does not re-run on lease expiry. |
| `join_group_id` | `String(128)` | Coalesce merge-event identity. |
| `lineage_path_json` | `Text` NOT NULL | Unified lineage path carried into the durable row; the token's frames live in `token_lineage_frames`. |
| `row_union_name`, `collector_name` | `String(128)` | Declared row-union or collector context retained across recovery. |
| `coalesce_node_id`, `coalesce_name` | `String(NODE_ID_COLUMN_LENGTH)` / `String(128)` | Resume-target for coalesce cursors. |
| `attempt` | `Integer` NOT NULL | Incremented when `recover_expired_leases` recovers a transform lease. Preserved for sink redrive. |
| `lease_owner` | `String(128)` | Registered `worker:<run_id>:<uuid>` identity holding the row in production; direct legacy repository harnesses may use an explicit opaque identity. Required non-empty when `status='leased'` (see check constraint). |
| `lease_expires_at` | `DateTime(tz)` | Used by `recover_expired_leases`; CAS predicate. |
| `available_at` | `DateTime(tz)` NOT NULL | Earliest claim time (delayed-retry support). |
| `created_at`, `updated_at` | `DateTime(tz)` NOT NULL | Audit timestamps. |

Constraints:

- `UniqueConstraint(run_id, token_id, node_id, attempt)` — one row per
  attempt per token-node continuation.
- `CheckConstraint ck_token_work_items_lease_owner_required_when_leased`
  — `status='leased'` implies `lease_owner IS NOT NULL` and non-empty.
- Composite FKs to `tokens`, `rows`, `nodes` (twice — `node_id` and
  `coalesce_node_id`).

Indexes:

- `ix_token_work_items_ready` and `ix_token_work_items_pending_sink`, partial
  on `(run_id, ingest_sequence, step_index, creation_seq)` where
  `status='ready'` and `status='pending_sink'` — `claim_ready` and
  `claim_pending_sink` read their first item from them without a sort.
- `ix_token_work_items_intake` partial on `(run_id, barrier_key,
  ingest_sequence, step_index, creation_seq)` where `status='blocked'`,
  `barrier_key IS NOT NULL` and `barrier_adopted_epoch IS NULL` — the
  barrier holds an intake pass still has to adopt.
- `ix_token_work_items_lease` on `(run_id, status, lease_expires_at)` —
  legacy lease-recovery index.
- `ix_token_work_items_recovery` on `(run_id, status, lease_owner,
  lease_expires_at)` — covering index for the multi-worker drain sweep
  (strict `recover_expired_leases` scopes the query to the token's
  `run_id` and filters `lease_owner != coordination_token.worker_id`).
- `uq_token_work_items_terminal_identity` partial unique on
  `(run_id, token_id, attempt)` where `node_id IS NULL` — exactly one
  terminal-handoff row per attempt.

### Per-row source identity (ADR-025)

`rows` carries the source-identity primitives `source_node_id`,
`source_row_index`, and `ingest_sequence` as non-nullable columns. These
fields are Tier-1 evidence and must not be fabricated by sources or by
synthesized-run write paths; the `prepare_source_row` write boundary checks the source index and
ingest sequence. `row_index` is not a substitute
for either source index or ingest sequence. See [Plugin Protocol — Source row identity](../contracts/plugin-protocol.md#source-row-identity--no-fabrication).

| Identity column | Meaning |
|----------------|---------|
| `source_node_id` | Which named source emitted the row. Composite FK to `nodes`. |
| `source_row_index` | The source's own row index within its emission stream. |
| `ingest_sequence` | Global per-run monotone ordering across all sources. |
| `row_index` | Zero-based position among rows yielded by this source. A discarded record can advance `source_row_index` without a yield. |

## Key Schema Rules

- `nodes` is keyed by `(node_id, run_id)`. Join nodes with both keys.
- `edges` carries `run_id` and uses composite foreign keys to nodes.
- `tokens` carries `run_id` and points to source rows.
- `token_outcomes` permits at most one terminal row per token via a partial unique index
  on `completed = 1`.
- `calls` is parented by exactly one of `state_id` or `operation_id`.
- `validation_errors.row_id` is nullable because some validation failures occur
  before a row can be persisted.
- `runtime_val_manifest_json` records the runtime validation manifest in force
  for a run.
- `rows.source_node_id` is `NOT NULL` — every row attributes to a specific
  named source. `(run_id, source_node_id, source_row_index)` is unique;
  `(run_id, ingest_sequence)` is unique (global per-run monotone ordering).
- `rows.source_row_index` and `rows.ingest_sequence` are Tier-1 fields
  that the engine refuses to fabricate. Source plugins supply `source_row_index`.
  The orchestrator assigns `ingest_sequence`. `prepare_source_row` raises
  `AuditIntegrityError` when either is missing. See
  [Plugin Protocol — Source row identity](../contracts/plugin-protocol.md#source-row-identity--no-fabrication).
- `run_sources` is the per-source contract surface: `(run_id,
  source_node_id)` is the PK, `(run_id, source_name)` is unique, and
  `lifecycle_state` is constrained to the five `RunSourceLifecycleState`
  enum values. Resume reconstructs schema contracts by joining
  `rows.source_node_id` to `run_sources.schema_contract_json`.
- `token_work_items` lease state mutations are CAS-gated on
  `expected_lease_owner` (ADR-026). The `LEASED` status carries a
  non-empty `lease_owner` by check constraint; `recover_expired_leases`
  rotates `work_item_id` and `attempt` for a transform lease when its
  holder has left or the expired lease meets the liveness or stall criteria.
  Sink redrive preserves both identifiers and returns to `pending_sink`.
- `token_parents` and `validation_errors` use run-scoped foreign keys; neither
  lineage nor quarantine evidence can cross a run boundary.
- `nodes.output_contract_hash` stores the canonical output-contract identity
  used to detect incompatible graph evolution.
- Sink effects and coalesce effects finalize their result and controlling
  state transition atomically. A result cannot become visible without its
  durable receipt.
- `sidecar_journal_outbox` is written in the audit transaction and owned by one
  canonical journal destination. Recovery cannot move or acknowledge a batch
  through a different sidecar path.

## Write Surfaces

Engine and plugin code should reach Landscape through repository/adaptor
interfaces rather than raw SQL:

- Run lifecycle and export status: `RunLifecycleRepository`.
- Rows, tokens, token outcomes, and errors: `DataFlowRepository`.
- Node states, routing, calls, operations, batches, and artifacts:
  `ExecutionRepository`.
- Durable token work and lease recovery: `SchedulerRepository`.
- Sink-effect reservation, attempts, fencing, and finalization:
  `ExecutionRepository.sink_effects`.
- Plugin-facing audit writes: `PluginAuditWriterAdapter` in `plugin_audit_writer.py`,
  constructed by `RecorderFactory.plugin_audit_writer()`.

Direct SQL belongs in schema migrations, diagnostics, or read-only operator
investigation where a maintained read API is not enough.

## Read Surfaces

Preferred read paths:

- `elspeth explain --run <RUN_ID> --row <ROW_ID> --database <DB>` for operator
  lineage investigations.
- `QueryRepository` for in-process lineage queries.
- `LandscapeExporter` for complete export/reimport evidence.
  **Not yet met in 0.8.22:** ELSPETH verifies a delivered export but has no reimport.
- `elspeth-mcp` for read-only MCP analysis against a Landscape database.

The MCP Landscape server exposes read-only tools from `src/elspeth/mcp/server.py`,
including run listing, token explanation, operations, calls, collisions, schema
description, outcome analysis, sink-effect recovery history, performance
reports, diagnostics, and contract queries.

## Operator References

- [Investigate Routing](../runbooks/investigate-routing.md)
- [Database Maintenance](../runbooks/database-maintenance.md)
- [Backup and Recovery](../runbooks/backup-and-recovery.md)
- [Scheduler Lease Recovery](../runbooks/scheduler-lease-recovery.md)
- [Sink Effect Recovery](../runbooks/sink-effect-recovery.md)
- [Landscape MCP Analysis Server](../guides/landscape-mcp-analysis.md)
- [Token Outcome Assurance](../contracts/token-outcomes/README.md)
- [ADR-025: Multi-Source Ingestion](adr/025-multi-source-ingestion.md)
- [ADR-026: Durable Token Scheduler](adr/026-durable-token-scheduler.md)
