# ELSPETH Execution Graph Contract

> **Status:** FINAL (v1.2)
> **Last Updated:** 2026-12-28
> **Authority:** This document is the master reference for DAG construction, validation, and traversal.
> **Companions:** [Plugin Protocol](plugin-protocol.md) (Source/Transform/Sink), [System Operations](system-operations.md) (Gates/Forks/Coalesces).

## Overview

Every ELSPETH pipeline compiles to a **Directed Acyclic Graph (DAG)** before execution. The DAG is the single source of truth for how data flows — every edge, the available routes and static field declarations are established at construction. Observed contracts are inferred at runtime.

```
Pipeline YAML              Execution Graph              Row Processing
─────────────              ───────────────              ──────────────

sources:                   ┌────────┐
  input: {plugin: csv, …}  │ source │
                           └───┬────┘
transforms:                    │
  - plugin: passthrough    ┌───┴────────┐
                           │ transform  │
gates:                     └───┬────────┘
  - name: quality              │
    routes:                ┌───┴──────┐
      "true": output       │ gate     │
      "false": review      └─┬─────┬──┘
    on_error: discard        │     │
sinks:                     ┌─┴──┐ ┌┴──────┐
  output: ...              │sink│ │sink   │
  review: ...              │out │ │review │
                           └────┘ └───────┘
```

### Why a DAG?

1. **Deterministic execution** — Topological sort guarantees consistent processing order across runs and resumes. It places each producer before its consumers.
2. **Pre-flight validation** — Schema compatibility, reachability, and routing completeness are checked before any rows flow.
3. **Audit completeness** — Every routing path is an edge in the graph. If it is not in the graph, it cannot happen.
   **Not yet met in 0.8.21:** a route to `discard` has no edge. The token outcome names it.
4. **Checkpoint/resume** — Deterministic node IDs (hash-based) ensure resumed runs reconnect to the same graph structure.

---

## Node Types

The graph contains nine node types, each with specific roles and schema semantics.

### NodeInfo Contract

```python
from elspeth.core.dag.models import NodeInfo
```

`NodeInfo` is a frozen dataclass with a `NodeID`, a `NodeType`, the plugin name,
node configuration, input and output schemas and schema configurations,
field declarations, forwarding flags and rename mappings.
```text
NodeInfo(node_id, node_type, plugin_name, config=..., input_schema=None,
         output_schema=None, input_schema_config=None, output_schema_config=None, ...)
```

### NodeType Enum

```python
from enum import StrEnum

class NodeType(StrEnum):
    SOURCE = "source"
    QUEUE = "queue"
    TRANSFORM = "transform"
    GATE = "gate"
    AGGREGATION = "aggregation"
    COALESCE = "coalesce"
    ROW_UNION = "row_union"
    COLLECTOR = "collector"
    SINK = "sink"
```

### Node Semantics

| Type | Count | Input Schema | Output Schema | Modifies Row Data? | Stateful? |
|------|-------|-------------|---------------|-------------------|-----------|
| **Source** | 1+ | N/A | Yes (declared) | N/A (produces rows) | No |
| **Queue** | 0+ | Multiple inputs | Pass-through | No | No |
| **Transform** | 0+ | Yes | Yes | Yes | No (except aggregation) |
| **Gate** | 0+ | Yes | Pass-through | No | No |
| **Aggregation** | 0+ | Yes | Yes | Yes (batch processing) | Yes (buffer) |
| **Coalesce** | 0+ | Yes (multi-branch) | Pass-through (merged) | Yes (merge strategy) | Yes (pending tokens) |
| **Row union** | 0+ | Fork siblings | Branch rows | No | Yes |
| **Collector** | 0+ | Group members | Batch result | Yes | Yes |
| **Sink** | 1+ | Yes | N/A | N/A (consumes rows) | No |

**Pass-through semantics:** Gates inherit the upstream schema. Coalesce derives its output from the branch schemas, merge strategy and policy.

### Semantic Type Aliases

```python
from typing import NewType

NodeID = NewType("NodeID", str)
CoalesceName = NewType("CoalesceName", str)
BranchName = NewType("BranchName", str)
SinkName = NewType("SinkName", str)
GateName = NewType("GateName", str)
AggregationName = NewType("AggregationName", str)
```

These `NewType` aliases provide mypy-enforced type safety — you cannot accidentally pass a `SinkName` where a `NodeID` is expected.

---

## Edge Types

Edges represent the routing paths between nodes. The graph uses NetworkX `MultiDiGraph` to support multiple edges between the same node pair (e.g., a gate routing both "high" and "medium" to the same sink, or a fork creating multiple COPY edges from one gate).

### EdgeInfo Contract

```python
from dataclasses import dataclass
from elspeth.contracts.enums import RoutingMode
from elspeth.contracts.types import NodeID

@dataclass(frozen=True, slots=True)
class EdgeInfo:
    from_node: NodeID
    to_node: NodeID
    label: str           # Route label ("continue", sink name, branch name, error label)
    mode: RoutingMode    # MOVE, COPY, or DIVERT
```

### Edge Modes

| Mode | Semantics | Created By |
|------|-----------|------------|
| `MOVE` | Token exits current path, goes to destination only | Sequential, success and gate route edges |
| `COPY` | Token is cloned to destination (fork semantics) | Fork edges (gate → branch paths) |
| `DIVERT` | Token diverted to error/quarantine sink | Source `on_validation_failure`, transform `on_error`, config-gate `on_error` naming a sink, aggregation `on_error`, sink `on_write_failure` naming a failsink |

### Edge Label Conventions

| Edge Type | Label Format | Example |
|-----------|-------------|---------|
| Sequential flow | `"continue"` | source → transform_0 |
| Success to sink | `"on_success"` | transform_1 → sink_output |
| Sink diversion | `"__failsink__"` | sink_output → failed_writes |
| Gate route | Route label from `routes` | gate → high_values_sink |
| Fork branch | Branch name | gate → sentiment_path |
| Error divert | `"__error_{producer_name}__"` | transform_2, quality_gate or batch_stats aggregation → error_sink |
| Quarantine divert | `"__quarantine__"` | source → quarantine_sink |

> **Note:** Error and quarantine labels use the double-underscore ("dunder") convention to prevent collisions with user-defined sink names. Error labels are generated by `error_edge_label()` in `contracts/enums.py`.

### Edge Uniqueness Constraint

From the same source node, no two outgoing edges may share the same label. This prevents routing ambiguity — if a gate has two edges labeled `"high_values"`, the engine cannot determine which to follow.

Enforced at: `ExecutionGraph.validate()`, unique edge labels check.

The virtual gate route target `"discard"` is terminal and does not create an
edge to a node or sink named `discard`. The builder records it in the route
resolution map as `RouteDestination.discard()`, and the processor records
`(SUCCESS, GATE_DISCARDED)` for the token.

---

## Graph Construction

The graph is built by `ExecutionGraph.from_plugin_instances()`, which takes instantiated plugins and configuration and produces a validated DAG.

### Construction Signature

```text
ExecutionGraph.from_plugin_instances(
    *, sources, source_settings_map, transforms=(), sinks=None, aggregations=None,
    gates=(), coalesce_settings=None, queues=None, row_union_settings=None,
    collectors=None, scope_settings=None, max_bound_region_depth=5,
) -> ExecutionGraph
```

`sources` and `source_settings_map` map names to instances and settings.
`transforms` is a sequence of `WiredTransform` objects.

### Deterministic Node ID Generation

Node IDs are deterministic hashes of the node's configuration, ensuring that the same pipeline config always produces the same graph (critical for checkpoint/resume).

The builder hashes the canonical JSON of `node_identity_config(config, plugin_name=plugin_name)` with SHA-256 and uses the first 12 hexadecimal characters.

| Prefix | Node Type | Example |
|--------|-----------|---------|
| `source` | Source | `source_csv_a1b2c3d4e5f6` |
| `transform` | Transform (row) | `transform_enrich_f6e5d4c3b2a1` |
| `config_gate` | Config-driven gate | `config_gate_quality_check_1a2b3c4d5e6f` |
| `aggregation` | Aggregation | `aggregation_batch_stats_abcdef123456` |
| `coalesce` | Coalesce | `coalesce_merge_results_123abc456def` |
| `sink` | Sink | `sink_output_fedcba654321` |

The builder uses the configured transform name, without a sequence suffix.

### Construction Phases

The graph is built in a strict order. Each phase depends on the results of previous phases.

```
Phase 1: Create Nodes
    │
    ├── Source nodes (one per source)
    ├── Sink nodes (one per named sink)
    ├── Queues and named transforms
    ├── Aggregation nodes (with trigger config)
    └── Gates, coalesces, row unions and collectors
    │
    ▼
Phase 2: Wire Edges
    │
    ├── Sequential "continue" edges (source → transform_0 → transform_1 → ...)
    ├── Config gate route edges (gate → sink, gate → named connection)
    ├── Fork edges (gate → branch paths, COPY mode)
    ├── Coalesce incoming edges (branch paths → coalesce node)
    ├── Coalesce outgoing edges (coalesce → connected node or named sink)
    └── DIVERT edges (error/quarantine routing)
    │
    ▼
Phase 3: Schema Validation (inside `from_plugin_instances()`)
    │
    ├── `validate_edge_compatibility()`: edge schema + contract checks
    └── `warn_divert_coalesce_interactions()`: non-fatal DIVERT warnings
    │
    ▼
Phase 4: Structural Validation (called externally by orchestrator)
    │
    └── `validate()`: acyclicity, reachability, source/sink counts, unique edge labels
```

#### Phase 1 Detail: Node Creation

**Source** (one per name):
- Extracts `output_schema` from source instance
- Adds `source_name` to the source configuration

**Sinks** (one per named destination):
- Extracts `input_schema` from sink instance
- Maps `sink_name → node_id` in `_sink_id_map`

**Transforms** (named connections):
- Iterates through transforms in pipeline order
- Registers names and sequence numbers for wiring
- Maps `transform_seq → node_id` in `_transform_id_map`

**Aggregations** (batch-aware transforms):
- Creates dual-schema nodes (input from upstream, output for downstream)
- Stores trigger config, output_mode, options
- Runs the transform at the aggregation node
- `on_error` is NOT part of the aggregation node config, so it never moves a
  node id; a named `on_error` sink is recorded by its DIVERT edge (Phase 2).
  That edge is part of the full topology hash, so naming an `on_error` sink
  (even the aggregation's own success sink, which built before the edge
  existed) changes the hash, and a checkpoint taken without the edge is
  refused by the topology-mismatch check on resume. `discard` adds no edge
  and leaves the hash unchanged.

**Config-driven gates** (after aggregations):
- Created from `GateSettings` config
- Expression validated at construction (not evaluation)
- Routes mapped in `_route_resolution_map`
- Required `on_error` creates a structural DIVERT edge when it names a sink

**Coalesces** (before connecting gates):
- Validates branch uniqueness
- Records branch destinations in `_branch_info`

#### Phase 2 Detail: Edge Wiring

**Fork connections:**
- Routes fork branches to explicit destinations only
- Each branch needs a consumer or sink.

**Gate continue routes:**
- Name the next connection or sink in `routes`. The literal destination `continue` is refused.

**DIVERT edges** (structural error/quarantine routing):
- Source `on_validation_failure` → quarantine sink (if not `"discard"`)
- Transform `on_error` → error sink or enclosing closer unless set to `"discard"`
- Config-gate `on_error` → error sink unless set to `"discard"`
- Aggregation `on_error` → error sink (if not `"discard"`). An unknown sink is
  a `GraphValidationError` here. Unlike transforms and gates there is no rule-9
  closer target: rule 6 keeps aggregations out of every bound region, so a
  closer name is an unknown sink (elspeth-d2e3f29d10)
- Label format: `"__error_{producer_name}__"` or `"__quarantine__"`
- Mode: `RoutingMode.DIVERT`

#### Phase 3 Detail: Validation

See "Graph Validation" section below.

### Internal ID Maps

The `ExecutionGraph` maintains several lookup maps for O(1) access during execution:

| Map | Type | Purpose |
|-----|------|---------|
| `_sink_id_map` | `dict[SinkName, NodeID]` | Sink name → node ID |
| `_transform_id_map` | `dict[int, NodeID]` | Transform sequence → node ID |
| `_config_gate_id_map` | `dict[GateName, NodeID]` | Config gate name → node ID |
| `_aggregation_id_map` | `dict[AggregationName, NodeID]` | Aggregation name → node ID |
| `_coalesce_id_map` | `dict[CoalesceName, NodeID]` | Coalesce name → node ID |
| `_branch_info` | `dict[BranchName, BranchInfo]` | Fork branch → coalesce destination |
| `_route_label_map` | `dict[tuple[NodeID, SinkName], str]` | (gate, sink_name) → route_label |
| `_route_resolution_map` | `dict[tuple[NodeID, str], RouteDestination]` | (gate, label) → resolved destination |

---

## Graph Validation

Validation is split across two methods, called at different times:

1. **`validate_edge_compatibility()`** — Called inside `from_plugin_instances()` after the graph is fully wired. Checks schema compatibility and contract satisfaction for every edge.
2. **`validate()`** — Called externally by the orchestrator before execution begins. Checks structural invariants (acyclicity, reachability, source/sink counts, unique edge labels).

Both must pass before any rows flow.

### Structural Validation (`validate()`)

| Check | Enforces | Error |
|-------|----------|-------|
| **Acyclicity** | No cycles in graph (it's a DAG) | `GraphValidationError` |
| **Sources exist** | At least one node with `node_type="source"` | `GraphValidationError` |
| **Sinks exist** | At least one sink node | `GraphValidationError` |
| **Reachability** | All nodes reachable from at least one source (no orphans) | `GraphValidationError` |
| **Unique edge labels** | No duplicate outgoing labels from same node | `GraphValidationError` |

### Schema Compatibility Validation (`validate_edge_compatibility()`)

For every edge in the graph (except DIVERT edges), the producer's output schema must be compatible with the consumer's input schema.

```
Edge: transform_enrich → gate_quality_check
    │
    ├── Producer output: {id: int, name: str, amount: float, tier: str}
    ├── Consumer input:  {id: int, amount: float}
    │
    └── Compatible? YES — consumer requires subset of producer output
```

**Validation logic:**

1. **Skip DIVERT edges** — Quarantine/error sinks don't conform to producer schemas (they receive raw/error data).
2. **Resolve effective producer schema** — Walk backwards through pass-through nodes (gates, coalesce) to find the actual schema producer.
3. **Handle observed/dynamic schemas** — If either side is `OBSERVED` mode, bypass type validation (schema discovered at runtime).
4. **Check structural compatibility** — Consumer's required fields must exist in producer's output with compatible types.

**Pass-through schema resolution:**
- **Gates**: Inherit upstream schema (they don't declare their own output)
- **Coalesces**: Effective schema depends on merge strategy:
  - `union`: Union of guaranteed fields with `require_all`, intersection for partial merges
  - `nested`: New schema with branch names as keys
  - `select`: Selected branch's schema

### Contract Validation (Required/Guaranteed Fields)

Beyond type compatibility, the DAG validates that upstream nodes provide the fields downstream nodes require.

```yaml
# Source guarantees these fields
sources:
  orders:
    plugin: csv
    on_success: validated
    options:
      path: orders.csv
      on_validation_failure: discard
      schema:
        mode: observed
        guaranteed_fields: [customer_id, amount]

# Transform requires these fields
transforms:
  - name: forward_orders
    plugin: passthrough
    input: validated
    on_success: output
    on_error: discard
    options:
      schema: {mode: observed}
      required_input_fields: [customer_id, amount]
```

**Validation:**
- `guaranteed_fields` on producer ⊇ `required_input_fields` on consumer
- Missing fields → `ValueError` (fatal — pipeline will not start)

### DIVERT + Coalesce Interaction Warnings

After schema validation, `from_plugin_instances()` calls `warn_divert_coalesce_interactions()` to detect a dangerous pattern: if a transform or intermediate gate between a fork gate and a `require_all` coalesce has `on_error` routing (a DIVERT edge), any row hitting that error path will cause the coalesce to permanently lose a branch. The originating fork gate is the scan boundary: its own `on_error` does not strand a group because the row never forked.

These produce `GraphValidationWarning` objects (non-fatal) with code `DIVERT_COALESCE_REQUIRE_ALL`. The warnings are logged via structlog and returned to the caller.

```python
from dataclasses import dataclass

@dataclass(frozen=True, slots=True)
class GraphValidationWarning:
    code: str                  # e.g., "DIVERT_COALESCE_REQUIRE_ALL"
    message: str               # Human-readable description
    node_ids: tuple[str, ...]  # Affected nodes (transform, gate, coalesce)
```

### DIVERT + Row Union Interaction Warnings

The same build pass calls `warn_divert_row_union_interactions()` for the sibling correlated barrier: if a transform or intermediate gate in a branch chain feeding a `row_union` has `on_error` routing (a DIVERT edge), a diverted row never arrives at the barrier. As with coalesce, the originating fork gate itself is excluded because its diverted row never creates a correlated group.

`row_union` is `require_all` by definition and never releases a partial group, so the blast radius is wider than the coalesce case it mirrors. Losing one branch does not merge a thinner row — it fails the **whole correlated group** closed, discarding the rows the sibling branches produced successfully, and the audit trail records a group failure rather than the branch outputs lost with it.

These produce `GraphValidationWarning` objects (non-fatal) with code `DIVERT_ROW_UNION_GROUP_LOSS`, using the same shape shown above; `node_ids` carries the row_union node followed by the diverting processing nodes. The warnings are logged via structlog. Only `MOVE` incoming edges are inspected — identity branches (a `COPY` straight from the fork gate to the barrier) have no intermediate processing nodes, so nothing in-branch can divert.

Both barrier kinds contribute to a single `set_validation_warnings()` call, which **assigns** rather than appends.

### Schema Modes

```python
from dataclasses import dataclass
from typing import Literal
from elspeth.contracts.schema import AuthoredFieldDefinition

@dataclass(frozen=True, slots=True)
class SchemaConfig:
    mode: Literal["fixed", "flexible", "observed"]
    fields: tuple[AuthoredFieldDefinition, ...] | None = None
    guaranteed_fields: tuple[str, ...] | None = None
    required_fields: tuple[str, ...] | None = None
    audit_fields: tuple[str, ...] | None = None       # Output fields NOT in the stability contract
```

| Mode | Fields | Extras Allowed | Type Validation |
|------|--------|----------------|-----------------|
| `fixed` | Declared upfront | No (extras rejected) | Full |
| `flexible` | Declared + extras OK | Yes | Declared fields only |
| `observed` | Discovered at runtime | Yes | None at construction time |

---

## Topological Ordering

`graph.topological_order()` returns a linearisation of the DAG where every node appears after all its predecessors.

**Properties of topological order:**
- Sources precede their own descendants.
- Sinks follow their own ancestors.
- Parallel branches (fork paths) may interleave, but each path's internal order is preserved
- Coalesce appears after all its incoming branches

**Why NetworkX?** The DAG uses `networkx.MultiDiGraph` for graph operations. ELSPETH delegates cycle detection, topological sort, and reachability to NetworkX rather than reimplementing these algorithms — where a proven library already solves a well-defined problem, ELSPETH takes the dependency instead of hand-rolling the algorithm.

---

## Processing Model

The `RowProcessor` traverses the DAG using a **work queue** model.

### Work Queue

```python
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame, TokenInfo
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.schema_contract_factory import create_contract_from_config

# Branch, fork and expansion IDs are derived from lineage_path.
schema = SchemaConfig.from_dict({"mode": "fixed", "fields": ["value: int"]})
row = PipelineRow({"value": 1}, create_contract_from_config(schema))
frames = (LineageFrame(FrameKind.FORK, "group-1", "left"),)
token = TokenInfo(row_id="row-1", token_id="token-2", row_data=row, lineage_path=frames)
```

Use `token.with_updated_data(new_data)` to create a new `TokenInfo` with updated `row_data` while preserving all lineage fields.

`WorkItem` in `engine/work_items.py` carries a token, its current node ID,
optional barrier destinations, success sink, join group and publication flag.

### Traversal Algorithm

```
Admit the source row and enqueue its initial token.
Claim ready work from the scheduler journal.
    Transform → process the row and follow its configured connection.
    Gate → route, discard or fork.
    Barrier → block the member for leader intake and release.
    Sink → hand off pending work to SinkExecutor.write().
Repeat until the journal drains.

Progress guard: every MAX_WORK_QUEUE_ITERATIONS = 100,000 iterations the
remaining work in the journal must have gone down
```

### Fork Handling in the Work Queue

A fork creates one child per branch. The branch mapping determines each child's first node or sink.

> **Per-branch transforms (ARCH-15):** Fork branches can have intermediate transforms before reaching coalesce. When `CoalesceSettings.branches` uses dict format (`{branch_name: input_connection}`), the branch routes through the transform chain whose output matches the input connection. Identity branches (`branches: [a, b]`, normalized to `{a: a, b: b}`) skip directly to the coalesce node. See `ExecutionGraph.get_branch_first_nodes()` for the routing lookup.

### Coalesce Handling in the Work Queue

The leader calls `CoalesceExecutor.accept(token, coalesce_name, coordination_token=leader)` for an arriving member. A held token waits for siblings. A successful merge releases a new token at the configured destination.

---

## Error and Quarantine Routing

DIVERT edges handle rows that fail validation or processing without crashing the pipeline.

### Source Validation Failures

```yaml
sources:
  orders:
    plugin: csv
    on_success: validated
    options:
      path: orders.csv
      schema: {mode: fixed, fields: ["amount: float"]}
      on_validation_failure: quarantine_sink
```

When a source row fails schema validation:
1. The source records the rejection in `validation_errors`.
2. For a named destination it yields `SourceRow.quarantined(row, error, destination, source_row_index=index)`.
3. The engine routes the quarantine token via the DIVERT edge.
4. Processing continues with the remaining rows.

### Config-Gate Expression Errors

```yaml
gates:
  - name: amount_threshold
    input: validated
    condition: "row['amount'] > 500"
    routes:
      "true": high_values
      "false": standard
    on_error: gate_errors    # Required sink name or "discard"
```

When a gate condition fails on a row or returns no matching route (including null):

1. The gate node state is completed as `FAILED` with structured error evidence.
2. A named `on_error` sink routes the row through the gate's structural DIVERT
   edge and records `(failure, on_error_routed)`.
3. `on_error: discard` records `(failure, gate_error_discarded)` with an
   `error_hash`; no sink or routing event is fabricated.
4. Only that row fails. Processing continues for the other rows.

Syntax and expression-security failures are config errors and never enter this
row-error path.

### Transform Processing Errors

```yaml
transforms:
  - name: price_calculator
    plugin: custom_transform
    input: validated
    on_success: priced
    on_error: failed_calculations    # Required: a sink name or "discard"
```

`on_error` is a required top-level field of every transform (a config that
omits it fails settings validation before the graph is built). Inside a bound
region it may instead name that region's closer (spec §7 rule 9).

When a transform returns `TransformResult.error(...)`:
1. The transform's node state is completed as `FAILED` and a
   `transform_errors` row records the reason.
2. A named sink: the token travels the transform's structural DIVERT edge to
   that sink and records `(failure, on_error_routed)` once the sink write is
   durable.
3. `"discard"`, or the enclosing region's closer: the token records
   `(failure, quarantined_at_source)` with an `error_hash`; no sink write.
4. Only that row is affected; processing continues for the others.

An exception that escapes `process()` is not this path. Apart from the few
the engine converts (retryable, transport and capacity errors, a shutdown
interruption, and a Tier-2 `PluginContractViolation`), it aborts the run: a
wrongly-typed row value must be rejected by returning an error, never by
raising.

### Aggregation Batch Errors

```yaml
aggregations:
  - name: amount_stats
    plugin: batch_stats
    input: amounts
    on_success: stats_out
    on_error: quarantine           # Required: a sink name or "discard"
    options:
      schema: {mode: observed}
      value_field: amount
```

When a batch transform returns `TransformResult.error(...)` at a flush (any
trigger: count, condition, timeout, end of source), the WHOLE batch fails:

1. `AggregationExecutor._complete_error_flush` scrubs the reason and records
   the batch's FAILED verdict in ONE transaction
   (`ExecutionRepository.complete_aggregation_failure`): one
   `transform_errors` row per buffered token (destination = `on_error`), for a
   named sink ONE DIVERT `routing_event` on the flush node_state along
   `__error_<name>__`, the node_state FAILED with the reason, the batch FAILED.
2. Named sink: `RowProcessor._dispose_failed_flush` hands EVERY buffered
   token, with its original row, to the sink as `(failure, on_error_routed)` —
   all members move BLOCKED → PENDING_SINK in one `complete_barrier`, and the
   sink records each terminal after durability.
3. `"discard"`: every buffered token is `(failure, quarantined_at_source)`,
   the per-row discard pair, written inside that same `complete_barrier`
   transaction.

Each member's failure message, and so its error hash, is the reason's
canonical JSON — the text the verdict records.

A recorded verdict is final (operator ruling 2026-09-23). If the run crashes
after step 1 commits but before step 2 or 3 completes, resume does not retry
the batch: `handle_incomplete_batches` never sees it (`get_incomplete_batches`
excludes a recorded verdict, and `retry_batch` refuses one), and the journal
restore completes the recorded disposition from the recorded reason and
destination (`BarrierRestoreReadModel.list_recorded_aggregation_failures`),
without invoking the batch transform again. A flush that died before step 1
committed recorded no verdict, and resume re-runs it.

A raised Tier-2 `PluginContractViolation` fails the batch the same way, before
anything is recorded (`AggregationExecutor.execute_flush` converts it to a
returned error with the violation's field-and-type reason). That covers the
plugin's own violation, a buffered row that fails the aggregation's typed
input `schema`, and the engine's checks on a success result: output schema
validation, `expected_output_count`, and non-canonical output. What still
aborts the run: the Tier-1 errors (`TIER_1_ERRORS`, including the
`PluginContractViolation` subclass `SinkTransactionalInvariantError`), lost
run leadership or membership, any other exception the batch transform
raises, and the processor's declaration cross-check, which runs after the
flush and writes each member's terminal before it raises.

### Collector Group Failures

A collector (a scope's closer) has no `on_error`: a failed group is a
structural verdict. It fails when a `require_all` roster closes with a lost
member (the plugin never runs), when the plugin returns
`TransformResult.error`, or when a Tier-2 `PluginContractViolation` is raised by
the plugin or by the engine's checks on the members or the output. The
verdict is ONE leader-fenced transaction
(`ExecutionRepository.complete_collector_failure`). The flush node_state, if
the plugin ran, and every arrived member's accept-time hold node_state are
completed FAILED together; each hold carries the `CollectorGroupFailure`
reason. The settle seam then terminalizes the members as
`(failure, unrouted)` (or escalates to an enclosing scope) and releases their
journal rows.

The holds are the verdict's witness on resume. OPEN holds mean no verdict was
recorded (the flush died first), and the group is re-flushed from the rows the
members arrived with. FAILED `CollectorGroupFailure` holds on members the
journal still holds BLOCKED mean a recorded verdict. The journal restore
completes its disposition with the recorded reason, without invoking the
plugin again (`BarrierRestoreReadModel.get_recorded_collector_group_failures`),
and refuses a verdict that covers only some of the held members. Any other
exception the plugin raises at the flush aborts the run with no verdict, and
resume re-flushes the group.

### DIVERT Edge Properties

- DIVERT edges are **structural** — they exist in the graph at construction time
- They are **skipped** during schema compatibility validation (error/quarantine sinks receive non-conformant data by design)
- They use label format `"__error_{producer_name}__"` or `"__quarantine__"`
- They always use `RoutingMode.DIVERT`

---

## Graph Access API

The `ExecutionGraph` class provides these methods for querying the graph:

### Node Queries

| Method | Returns | Purpose |
|--------|---------|---------|
| `get_sources()` | `list[NodeID]` | Get all source nodes |
| `get_sinks()` | `list[NodeID]` | Get all sink nodes |
| `get_node_info(node_id)` | `NodeInfo` | Get metadata for any node |
| `get_nodes()` | `list[NodeInfo]` | Get all nodes |
| `has_node(node_id)` | `bool` | Check if node exists in graph |
| `node_count` | `int` | Number of nodes |

### Edge Queries

| Method | Returns | Purpose |
|--------|---------|---------|
| `get_edges()` | `list[EdgeInfo]` | Get all edges as typed contracts |
| `get_incoming_edges(node_id)` | `list[EdgeInfo]` | Get incoming edges to node |
| `edge_count` | `int` | Number of edges |

### ID Map Accessors

All map accessors return copies to prevent external mutation of graph state.

| Method | Returns | Purpose |
|--------|---------|---------|
| `get_sink_id_map()` | `dict[SinkName, NodeID]` | Sink name → node ID |
| `get_transform_id_map()` | `dict[int, NodeID]` | Transform sequence → node ID |
| `get_config_gate_id_map()` | `dict[GateName, NodeID]` | Config gate name → node ID |
| `get_aggregation_id_map()` | `dict[AggregationName, NodeID]` | Aggregation name → node ID |
| `get_coalesce_id_map()` | `dict[CoalesceName, NodeID]` | Coalesce name → node ID |
| `get_branch_to_coalesce_map()` | `dict[BranchName, CoalesceName]` | Fork branch → coalesce destination |

### Routing Queries

| Method | Returns | Purpose |
|--------|---------|---------|
| `get_route_label(from_node_id, sink_name)` | `str` | Edge label for gate→sink routing |
| `get_route_resolution_map()` | `dict` | All (gate, label) → destination mappings |

### Graph Operations

| Method | Returns | Purpose |
|--------|---------|---------|
| `topological_order()` | `list[str]` | Nodes in topological order |
| `is_acyclic()` | `bool` | DAG validity check |
| `validate()` | `None` | Structural validation (raises `GraphValidationError`) |
| `validate_edge_compatibility()` | `None` | Schema + contract validation (raises `ValueError`) |
| `warn_divert_coalesce_interactions(...)` | `list[GraphValidationWarning]` | Non-fatal DIVERT + coalesce interaction checks |
| `get_nx_graph()` | `MultiDiGraph` | Get a frozen copy of the NetworkX graph |

---

## Linear Pipelines as Degenerate DAGs

A simple pipeline with no gates, forks, or coalesces compiles to a degenerate DAG — a single path from source to sink:

```
source → transform_0 → transform_1 → sink_output
```

All edges here use `MOVE`. The processing edges use `"continue"` and the last transform reaches the sink via `"on_success"`. This is the common case and benefits from the same validation, deterministic IDs, and audit trail as complex DAGs.

---

## Composite Primary Key: nodes Table

**CRITICAL:** The `nodes` audit table has a composite primary key `(node_id, run_id)`. The same `node_id` can exist in multiple runs when the same pipeline config runs multiple times (because node IDs are deterministic hashes of config).

**Queries touching `node_states` must use `node_states.run_id` directly:**

```python
from sqlalchemy import select
from elspeth.core.landscape.schema import calls_table, node_states_table, nodes_table

run_id = "example"
# WRONG — Ambiguous join when node_id is reused across runs
query = (
    select(calls_table)
    .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
    .join(nodes_table, node_states_table.c.node_id == nodes_table.c.node_id)  # BUG!
    .where(nodes_table.c.run_id == run_id)
)

# CORRECT — Use denormalized run_id on node_states
query = (
    select(calls_table)
    .join(node_states_table, calls_table.c.state_id == node_states_table.c.state_id)
    .where(node_states_table.c.run_id == run_id)  # Direct filter
)
```

The `node_states` table has a denormalized `run_id` column (schema comment: "Added for composite FK"). Use it directly instead of joining through `nodes` table.

---

## Key Invariants

1. **Determinism** — Node IDs are deterministic hashes of config (RFC 8785 + SHA-256). Same config → same graph.
2. **Acyclicity** — The graph never contains cycles (enforced at validation).
3. **Reachability** — All nodes are reachable from at least one source (no orphan nodes).
4. **Single terminal state** — Each token reaches exactly one terminal outcome. Invariant 9 covers the tokens of a run that ended early.
5. **Unique edge labels** — From the same node, no duplicate outgoing labels.
6. **Declared or locked schemas** — A source's contract is inferred and locked on its first valid row and every later row is validated against it. A transform's output contract is DECLARED before the first row (operator type > plugin type > `any`, nullable) and enforced on every emitted value; its field set may evolve, its types never do. Where several producers' rows meet — the sink batch contract and display headers — the contract is an order-independent description (the J1 join: a field typed differently by two producers is `object`). See [ADR-050](../architecture/adr/050-transform-outputs-declare-sources-infer-and-lock.md).
7. **Atomic fork/coalesce** — Parent outcome recorded atomically with children.
8. **Audit completeness** — Every routing decision is traceable to an edge in the graph.
   **Not yet met in 0.8.21:** a route to `discard` has no edge. The token outcome names it.
9. **No silent drops** — Every row that enters the pipeline reaches a terminal state. Undecided tokens in a non-resumable failed or interrupted run are recorded as `abandoned`.
10. **DIVERT edges are structural** — Error routing paths exist at construction time, not discovered at runtime.

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.0 | 2026-02-08 | Initial contract — Node types, edge types, graph construction, validation, schema propagation, processing model, error routing |
| 1.1 | 2026-02-08 | Accuracy pass — Fixed edge label formats (dunder convention), node ID prefixes, validation phase separation, fork semantics, contract error severity. Added TokenInfo contract, ID map accessors, GraphValidationWarning, audit_fields. |
| 1.2 | 2026-08-03 | Added config-gate row-error policy edges and terminal/audit semantics; generalized error-edge labels to processing-node producer names. |
| 1.3 | 2026-09-25 | Invariant 6 restated per ADR-050: sources infer-and-lock, transform outputs declare before the first row, multi-producer sink seams join. |
