# ELSPETH System Operations Contract

> **Status:** FINAL (v1.3)
> **Last Updated:** 2026-12-28
> **Authority:** This document is the master reference for all engine-level system operations.
> **Companion:** [Plugin Protocol Contract](plugin-protocol.md) covers Source, Transform, and Sink plugins.

## Overview

System operations are **engine-level infrastructure** that controls token flow through the DAG. Unlike plugins (which touch row contents and require code), system operations work on **wrapped data** — tokens, routing metadata, and merge buffers — and are driven entirely by configuration.

```
┌──────────────────────────────────────────────────────────────────────┐
│                      DATA FLOW ARCHITECTURE                          │
├──────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  PLUGINS (touch row contents)                                        │
│  ─────────────────────────────                                       │
│  Source ──► [row data] ──► Transform ──► [row data] ──► Sink         │
│                                                                      │
│  SYSTEM OPERATIONS (touch token metadata)                            │
│  ────────────────────────────────────────                            │
│  Gate ──► "where does this token go?"                                │
│  Fork ──► "copy token to parallel paths"                             │
│  Coalesce ──► "merge tokens from parallel paths"                     │
│  Aggregation ──► "batch tokens until trigger fires"                  │
│                                                                      │
└──────────────────────────────────────────────────────────────────────┘
```

### Why These Are Not Plugins

1. **They don't touch row contents** — A gate evaluates a condition but need not modify the row. Fork copies tokens. Coalesce combines branch outputs per config strategy.
2. **They require DAG coordination** — Fork/coalesce semantics span multiple nodes. The engine must track token lineage, manage parallel paths, and handle timeouts.
3. **Config is sufficient** — All behavior is expressible via expressions, policies, and strategies.
4. **100% our code** — These are ELSPETH internals. No user extension points, no defensive programming needed. Bugs crash immediately.

---

## Routing Primitives

Before describing individual operations, these are the foundational routing types shared across all system operations.

### RoutingKind

```python
from enum import StrEnum

class RoutingKind(StrEnum):
    CONTINUE = "continue"           # Continue to next node in pipeline
    ROUTE = "route"                 # Route to a named connection or sink
    FORK_TO_PATHS = "fork_to_paths" # Fork to multiple parallel paths
```

### RoutingMode

```python
from enum import StrEnum

class RoutingMode(StrEnum):
    MOVE = "move"      # Token exits current path, goes to destination only
    COPY = "copy"      # A child token follows each fork branch
    DIVERT = "divert"  # Quarantine, on_error or failsink edge
```

### RoutingAction

```python
from elspeth.contracts.routing import RoutingAction

RoutingAction.continue_()
RoutingAction.route("qualified")
RoutingAction.fork_to_paths(["left", "right"])
```

**Invariants** (enforced by `__post_init__`):

| Kind | Destinations | Mode | Constraint |
|------|-------------|------|------------|
| `CONTINUE` | Empty | `MOVE` (COPY forbidden) | No destination needed |
| `ROUTE` | Exactly one | `MOVE` or `DIVERT` (COPY forbidden) | Use `fork_to_paths` for multi-destination |
| `FORK_TO_PATHS` | One or more | `COPY` only | Path names must be unique, list must not be empty |

**Not yet met in 0.8.22:** `__post_init__` does not check that fork path names are unique. `RoutingAction.fork_to_paths()`, which the engine uses, does.

### RoutingReason (Audit Metadata)

Every routing decision carries a structured reason for the audit trail:

```python
from typing import NotRequired, TypedDict
from elspeth.contracts.errors import QuarantineSubstitutionRecord

# Config gate
class ConfigGateReason(TypedDict):
    condition: str      # The expression evaluated
    result: str         # The route label produced

# Config-gate row-error routing
class ConfigGateErrorReason(TypedDict):
    condition: str      # The expression that failed at row evaluation
    error_type: str     # Exception class name (ExpressionEvaluationError)
    error: str          # Closed, bounded failure classification

# Transform error routing
class TransformErrorReason(TypedDict):
    reason: str         # Error category string

# Source quarantine routing
class SourceQuarantineReason(TypedDict):
    quarantine_error: str   # Description of the validation failure
    substitutions: NotRequired[list[QuarantineSubstitutionRecord]]

class SinkDiversionReason(TypedDict):
    diversion_reason: str   # Why the sink diverted the row

# Discriminated union — field presence distinguishes variants
RoutingReason = (
    ConfigGateReason
    | ConfigGateErrorReason
    | TransformErrorReason
    | SourceQuarantineReason
    | SinkDiversionReason
)
```

### Multi-Source Fan-In Policy

Direct multi-source fan-in to a sink is allowed without an explicit queue.
Sinks are terminal write boundaries, not ordinary processing nodes. They do
not transform, aggregate, gate, fork, or coalesce row contents; they persist a
terminal result that already carries source attribution through `row_id` and
`source_node_id`.

`ingest_sequence` remains the ordering authority for direct sink fan-in. In
the RC6 contract, sources are ingested sequentially in YAML declaration order,
and the durable scheduler claims ready work by `ingest_sequence` before later
step-order tiebreakers. A sink receiving rows from multiple sources therefore
sees deterministic run order, but it is not a join primitive: it must not be
used to correlate rows from different sources.

Transforms, aggregations, and gates still require an explicit `queue` before
multi-source fan-in. Those nodes execute logic over row data, so accepting
multiple producers without a queue would hide the ordering/batching decision
inside ordinary processing. Coalesce remains a same-`row_id` branch-merge
primitive, not a cross-source join.

---

## Gates

Gates make **routing decisions**. They evaluate a condition on a token's row data and decide where the token goes next. All gates are **config-driven** using a restricted expression parser built on Python's AST — never `eval()`.

### Config Expression Gates

#### Configuration

```yaml
gates:
  - name: quality_check
    input: rows
    condition: "row['confidence'] >= 0.85"
    routes:
      "true": qualified
      "false": review_sink      # Route to named sink
    on_error: gate_errors        # Required sink name or "discard"

  - name: tier_router
    input: qualified
    condition: "row['amount'] > 2500 and 'premium' or (row['amount'] > 1000 and 'high' or 'normal')"
    routes:
      premium: premium_sink
      high: high_value_sink
      normal: normal_sink
    on_error: gate_errors
```

#### Evaluation Flow

```
Token arrives at config gate
    │
    ▼
ExpressionParser(condition)
    │
    ├── Phase 1: ast.parse() — parse expression into AST
    ├── Phase 2: _ExpressionValidator — reject forbidden constructs
    └── Phase 3: _ExpressionEvaluator — evaluate against row
    │
    ▼
Result conversion:
    bool  → "true" / "false"
    str   → use as route label directly
    other → on_error (including null)
    │
    ▼
Route resolution:
    Look up label in gate.routes
    → unknown label: on_error
    → connection name: token goes to the connected node
    → "fork": create child tokens (see Fork section)
    → "discard": token stops with audited gate_discarded terminal outcome
    → sink_name: token routed to sink

Condition failed or result has no route:
    → named on_error sink: failed gate state, DIVERT event, on_error_routed
    → on_error "discard": failed gate state, gate_error_discarded
    → continue with the other rows
```

#### Expression Language Reference

**Allowed constructs:**

| Construct | Example | Notes |
|-----------|---------|-------|
| Field access | `row['field']`, `row.get('field')` | PipelineRow supports dual-name access |
| Comparisons | `==`, `!=`, `<`, `>`, `<=`, `>=` | Standard Python semantics |
| Boolean operators | `and`, `or`, `not` | Short-circuit evaluation |
| Identity | `is`, `is not` | For `None` checks |
| Membership | `in`, `not in` | Lists, dicts, strings |
| Ternary | `x if condition else y` | Conditional expressions |
| Arithmetic | `+`, `-`, `*`, `/`, `//`, `%` | For computed routing |
| Literals | strings, numbers, booleans, `None` | Immutable values |
| Collections | `[1, 2, 3]`, `{'a': 1}`, `(1, 2)`, `{1, 2}` | Lists, dicts, tuples, sets for membership checks |

Permitted built-ins are `len`, `abs`, `lower`, `upper`, `strip`, `casefold`, `starts_with`, `word_count` and `decimal_within`.

**Forbidden constructs (rejected at parse time):**

| Construct | Why Forbidden |
|-----------|---------------|
| Lambda expressions | Code injection vector |
| Comprehensions | Arbitrary iteration |
| Assignment (`:=`) | Side effects |
| `await`, `yield` | Control flow hijacking |
| F-strings with expressions | Arbitrary code execution |
| Attribute access (except `row.get`) | Object traversal |
| Names outside `row`, literals and permitted calls | Scope escape |
| Function calls except `row.get()` and permitted built-ins | Arbitrary execution |
| Imports | Module system access |
| Starred expressions (`*x`, `**x`) | Unpacking abuse |
| Slice syntax (`[1:3]`) | Index manipulation |

An expression like `"__import__('os').system('rm -rf /')"` is rejected at config validation time, not at runtime.

#### Expression Error Handling

| Error Type | When | Behavior |
|------------|------|----------|
| `ExpressionSyntaxError` | Expression is not valid Python syntax | Pipeline fails at config validation (before any rows) |
| `ExpressionSecurityError` | Forbidden construct in expression | Pipeline fails at config validation (before any rows) |
| `ExpressionEvaluationError` | Missing field, invalid arithmetic, incompatible types, unknown route, or unsupported result such as null | Record a failed gate state. The required `on_error` diverts only that row to a named sink or records `(failure, gate_error_discarded)` for `discard`. |

### Gate Execution Contract

1. **Record node state start** — input hash computed, `begin_node_state()` called
2. **Execute gate** — expression evaluation
3. **Populate audit fields** — output hash, duration
4. **Process routing** — based on `RoutingAction.kind`
5. **Complete node state** — `COMPLETED` for a routing decision; `FAILED` for a handled expression-evaluation error
6. **Record routing event(s)** — one per destination, with edge ID and mode

**Terminal state derivation:** Successful gate decisions use `COMPLETED` node
states. A handled expression-evaluation error uses a `FAILED` node state and
producer-declared terminal evidence: a named sink produces
`(failure, on_error_routed)`, while error-policy discard produces
`(failure, gate_error_discarded)`. An intentional route target of `discard`
remains `(success, gate_discarded)`.

### Gate Audit Trail

| Record | Contents |
|--------|----------|
| `node_states` | `state_id`, `token_id`, `node_id`, `status` (`COMPLETED` or handled-error `FAILED`), input/output evidence, duration, and structured error when failed |
| `routing_events` | `state_id`, `run_id`, `edge_id`, `mode` (`MOVE`, `COPY`, or named-error `DIVERT`), structured reason; error-policy discard reaches no edge and records no routing event |
| Row modifications | A gate passes the row through unchanged |

---

## Fork (Token Splitting)

Fork creates **child tokens** from a parent token for parallel processing across multiple DAG paths.

### How Forks Are Triggered

Forks are triggered by gates. A gate returns `RoutingAction.fork_to_paths(["path_a", "path_b", ...])` and the engine creates child tokens.

```yaml
gates:
  - name: parallel_analysis
    input: raw_data
    condition: "True"            # Always fork
    routes:
      "true": fork               # Special keyword triggers fork
      "false": fork
    fork_to:
      - sentiment_path
      - entity_path
      - summary_path
    on_error: discard

# Use these branch names as inputs or as identity branches in coalesce.
```

### Fork Execution Contract

```
Gate returns RoutingAction.fork_to_paths(["path_a", "path_b"])
    │
    ▼
GateExecutor dispatches the fork with the input row
    │
    ▼
TokenManager.fork_token(parent_token, branches, node_id, row_data,
                        member_token=member_token, work_item=work_item)
    │
    ├── DataFlowRepository.fork_token()  ← ATOMIC OPERATION
    │   ├── Creates all child token records in audit DB
    │   ├── Records parent token outcome/path: transient, fork_parent
    │   └── Returns children with fork_group_id
    │
    ├── For each child:
    │   ├── copy.deepcopy(row_data)  ← CRITICAL: prevents sibling mutation
    │   ├── Read branch_name from the fork frame
    │   └── Read fork_group_id from the same frame
    │
    └── Returns (child_infos: list[TokenInfo], fork_group_id: str)
```

### Token Lineage After Fork

```
Parent Token (T1)
    │ row_id: R1
    │ token_id: T1
    │ outcome/path: transient, fork_parent (terminal)
    │
    ├──► Child Token (T2)
    │    row_id: R1              ← Same source row
    │    token_id: T2            ← Unique instance
    │    branch_name: "sentiment_path"
    │    fork_group_id: FG1      ← Groups siblings
    │
    ├──► Child Token (T3)
    │    row_id: R1
    │    token_id: T3
    │    branch_name: "entity_path"
    │    fork_group_id: FG1
    │
    └──► Child Token (T4)
         row_id: R1
         token_id: T4
         branch_name: "summary_path"
         fork_group_id: FG1
```

### Fork Invariants

1. **Atomicity** — Child token creation and parent `(transient, fork_parent)` outcome are recorded in a single database operation. No partial forks.
2. **Deep copy** — Each child gets an independent `deepcopy` of the row data. Without this, mutations in one branch (e.g., adding a field) would leak to sibling branches via shared mutable objects.
3. **Contract preservation** — All children share the same `SchemaContract` reference (contracts are immutable frozen dataclasses, safe to share).
4. **Parent is terminal** — The parent token reaches `(transient, fork_parent)` and never processes further. Only children continue.
5. **Branch names are unique** — Enforced by `RoutingAction.__post_init__()`.
   **Not yet met in 0.8.22:** `RoutingAction.fork_to_paths()` enforces it instead.
6. **All branches must be wired** — If a gate produces a branch name without a consumer or sink, DAG validation fails at construction time.

### Fork Audit Trail

| Record | Contents |
|--------|----------|
| `tokens` | One record per child: `token_id`, `row_id`. The fork group and branch are in `token_lineage_frames` |
| `token_outcomes` | Parent: `outcome=transient, path=fork_parent`. Children: outcomes determined by their individual journeys |
| `routing_events` | One per branch: `state_id`, `run_id`, `edge_id`, `mode=COPY` |

---

## Coalesce (Token Merging)

Coalesce is the join barrier for fork/join patterns. It waits for tokens from specified branches, then merges them into a single token based on a configurable policy and strategy.

### Configuration

```yaml
coalesce:
  - name: merge_results
    branches:
      - sentiment_path
      - entity_path
      - summary_path
    policy: require_all       # Wait for all branches
    timeout_seconds: 300      # Max wait (5 minutes)
    merge: union              # How to combine row data
```

### Merge Policies

Policies determine **when** to merge.

| Policy | Fires When | On Timeout | On Branch Loss |
|--------|------------|------------|----------------|
| `require_all` | ALL branches arrive | FAIL all pending tokens | FAIL immediately |
| `quorum` | N branches arrive (`quorum_count`) | FAIL if quorum not met, MERGE if met | FAIL if quorum impossible, MERGE if already met |
| `best_effort` | All branches accounted for (arrived + lost) | MERGE whatever arrived | MERGE if all accounted for |
| `first` | ANY branch arrives (first one) | FAIL if none arrived | FAIL if all lost |

### Merge Strategies

Strategies determine **how** to combine row data from branches.

#### Union (Default)

Combine all fields from all branches. `union_collision_policy` defaults to `last_wins` and also accepts `first_wins` or `fail`.

```
Branch A: {id: 1, sentiment: "positive"}
Branch B: {id: 1, entities: ["ACME", "NYC"]}
Branch C: {id: 1, summary: "..."}

Merged:   {id: 1, sentiment: "positive", entities: ["ACME", "NYC"], summary: "..."}
          ↑ "id" appears in all branches — last writer (C) wins
```

**Collision tracking:** Union collisions are recorded in the audit trail metadata so you can trace which branch's value was kept.

#### Nested

Each branch output becomes a nested object keyed by branch name.

```
Branch A: {sentiment: "positive"}
Branch B: {entities: ["ACME", "NYC"]}

Merged:   {sentiment_path: {sentiment: "positive"},
           entity_path: {entities: ["ACME", "NYC"]}}
```

#### Select

Take output from a specific branch only, discard others.

```yaml
coalesce:
  - name: primary_result
    branches: [fast_path, slow_path]
    policy: require_all
    merge: select
    select_branch: fast_path
```

### Coalesce Execution Contract

```
Token arrives at coalesce point
    │
    ▼
CoalesceExecutor.accept(token, coalesce_name, coordination_token=leader)
    │
    ├── Is (coalesce_name, fork_group_id) already completed?
    │   YES → Record late arrival failure, return
    │   NO  → Continue
    │
    ├── Create or retrieve _PendingCoalesce for (coalesce_name, fork_group_id)
    │
    ├── Validate branch_name is in expected branches
    │
    ├── Record token arrival with begin_node_state() (OPEN)
    │
    ├── Evaluate merge condition via _should_merge(settings, pending)
    │   │
    │   ├── require_all:  arrived_count == expected_count
    │   ├── first:        arrived_count >= 1
    │   ├── quorum:       arrived_count >= quorum_count
    │   └── best_effort:  (arrived + lost) >= expected_count
    │
    ├── Condition NOT met → return CoalesceOutcome(held=True)
    │
    └── Condition met → _execute_merge()
        │
        ├── Merge row data per strategy (union/nested/select)
        ├── Build merged SchemaContract
        │   ├── union:  typed → precomputed build-time merge_union_fields() contract
        │   │           (overlaid with winning-branch original_names);
        │   │           all-OBSERVED → merge_union_contracts() across branches
        │   │           (policy-aware: collision policy + require-all semantics)
        │   ├── nested: new contract with branch keys as object fields
        │   └── select: use selected branch's contract directly
        ├── TokenManager.coalesce_tokens(parents, merged_data, node_id,
        │                             parent_completions, coordination_token=leader)
        ├── Record COALESCED outcome for all consumed tokens
        ├── Complete all held node_states with COMPLETED
        ├── Mark key as completed (for late arrival detection)
        └── Return CoalesceOutcome(merged_token=...)
```

### Internal Data Structures

`CoalesceOutcome` carries `held`, `merged_token`, a tuple of `consumed_tokens`,
`coalesce_metadata`, `failure_reason`, `coalesce_name`, `late_arrival`,
`join_group_id`, `first_failure_evidence` and `failed_group_id`.
`_PendingCoalesce` holds `branches` (branch name to `_BranchEntry`),
`first_arrival` and `lost_branches`.

### Timeout Handling

Timeouts are checked at specific points during processing (not via background timers):

```
check_timeouts(coalesce_name, coordination_token=leader)
    │
    ├── For each pending (coalesce_name, fork_group_id):
    │   elapsed = now - first_arrival
    │   if elapsed >= timeout_seconds:
    │       process timeout per policy
    │
    ├── require_all → FAIL all pending tokens
    ├── quorum → FAIL if threshold not met, MERGE if met
    └── best_effort → MERGE whatever arrived
```

**Idle polling:** Coalesce timeout checks are not background timers. They fire
when the next token arrives at the coalesce point, during source completion, and
from the source-idle polling path. Configuring a timeout on any coalesce enables
that idle polling path even when the pipeline has no time-sensitive aggregation
triggers. A coalesce-only streaming pipeline therefore advances timeout checks
while waiting for the next source row; it does not need source-level heartbeat
rows or source completion to make timeout progress while idle polling is active.

### Late Arrivals

A token arriving after its coalesce group has already merged:

```
Token T5 (branch: entity_path) arrives at coalesce
    │
    ├── Check: Is (merge_results, FG1) in _completed_keys?
    │   YES → This is a late arrival
    │
    ├── Record failure in audit trail:
    │   failure_reason = "late_arrival_after_merge"
    │
    └── Return CoalesceOutcome with failure_reason
        (failed node state)
```

**Memory management:** `_completed_keys` is a FIFO-bounded `OrderedDict` with a default limit of 10,000 entries. On a miss the executor checks Landscape for the completed fork group.

### Branch Loss Notification

When an upstream error routes a token to an error sink instead of the coalesce, the engine notifies the coalesce that the branch will never arrive:

```python
def notify_branch_lost(
    self,
    coalesce_name: str,
    fork_group_id: str,
    lost_branch: str,
    reason: str,
    *,
    coordination_token: CoordinationToken,
) -> CoalesceOutcome | None: ...
```

**Policy-specific consequences of branch loss:**

| Policy | On Branch Loss |
|--------|---------------|
| `require_all` | Immediate failure — cannot satisfy "all" |
| `quorum` | Fail if quorum now impossible (remaining + arrived < threshold). Merge if already met. |
| `best_effort` | Merge if all branches now accounted for (arrived + lost = expected) |
| `first` | Fail if all branches are lost before any arrival |

### Token Lineage After Coalesce

```
Child Tokens (arriving from branches)
    │
    ├── T2 (sentiment_path): {sentiment: "positive"}
    │   outcome/path: success, coalesced
    ├── T3 (entity_path): {entities: ["ACME"]}
    │   outcome/path: success, coalesced
    └── T4 (summary_path): {summary: "..."}
        outcome/path: success, coalesced
    │
    ▼ (coalesce with union strategy)
    │
Merged Token (T5)
    row_id: R1
    token_id: T5 (new)
    join_group_id: JG1
    row_data: {sentiment: "positive", entities: ["ACME"], summary: "..."}
    │
    ▼ continues through pipeline...
```

### Coalesce Invariants

1. **Correlation by fork group** — The coalesce name and fork group identify siblings. Separate forks of one source row are distinct groups.
2. **Branch uniqueness** — A branch can only contribute one token per fork group. Duplicate arrivals for the same branch raise an error.
3. **Consumed tokens are terminal** — All tokens consumed in a merge reach `(success, coalesced)` terminal state.
4. **Merged token is new** — The merged token gets a fresh `token_id` with `join_group_id` linking back to consumed tokens.
5. **Schema merge follows the strategy** — `nested` uses a fixed contract, `select` takes the selected contract and `union` combines field declarations.
6. **End-of-source flush** — When *all* sources in the run have exhausted, all pending coalesces are flushed per their policy. `best_effort` merges what arrived; `require_all` fails remaining. End-of-source on a single source does not flush — multi-source runs wait for the last source to drain before applying the flush rule.

### Multi-source coalesce

Coalesce is a same-row token-merging primitive: it joins tokens that share
a fork group and `row_id`. In a multi-source pipeline (ADR-025) every row carries a
durable `source_node_id`, but `row_id` remains globally unique within the
run — two sources never share a `row_id`. Three operational consequences:

- **Coalesce does not merge across sources.** A `coalesce` node whose
  upstream fork was rooted at a single source will only receive tokens
  whose `row_id` came from that source. Authoring a coalesce that
  expects to combine "the same logical record from source A and source
  B" is not the supported pattern — that is a join, not a coalesce, and
  it requires a transform that explicitly correlates by an
  operator-declared join key.
- **`source_node_id` is preserved through coalesce.** The merged token's
  upstream `row_id` retains its original `source_node_id` attribution
  via the `rows` table; an auditor running `elspeth explain` on the
  merged token can trace it back to the single source that produced its
  underlying row.
- **End-of-source semantics are per-run, not per-source.** The
  `best_effort` / `require_all` flush at end-of-source fires when the
  last source in the run finishes ingesting, not when each individual
  source finishes. A run with three sources will hold pending coalesce
  state until all three are drained.

### Coalesce Audit Trail

| Record | Contents |
|--------|----------|
| `node_states` | One per arriving branch (OPEN while held, then COMPLETED on merge or FAILED on group failure). One for merged output. |
| `token_outcomes` | Consumed tokens: `outcome=success, path=coalesced`. Merged token: outcome determined by downstream journey. |
| `routing_events` | Edge from coalesce node to next node (MOVE mode) |
| Metadata | `policy`, `expected_branches`, `branches_arrived`, `arrival_order`, `wait_duration_ms`, `union_field_collisions` (if any) |

---

## Aggregation (Token Batching)

Aggregation collects multiple tokens until a trigger fires, then processes them as a batch. The engine owns the buffer — transforms simply receive `list[PipelineRow]` and return a result.

### Configuration

```yaml
aggregations:
  - name: amount_stats
    plugin: batch_stats             # Must be a batch-aware transform (is_batch_aware = True)
    input: amounts                  # Connection the aggregation consumes
    on_success: stats_out           # Sink or connection for the batch output
    on_error: quarantine            # Required: sink for a FAILED batch's rows, or "discard"
    trigger:
      count: 100                    # Fire after 100 rows
      timeout_seconds: 3600         # Or after 1 hour
    output_mode: transform          # N inputs → M outputs (default)
    expected_output_count: 1        # Optional cardinality validation
    options:
      schema: {mode: observed}
      value_field: amount
```

### Output Modes

| Mode | Input → Output | Token Handling | While Buffering | Use Case |
|------|----------------|----------------|-----------------|----------|
| `transform` | N → M | New tokens created via `expand_token()` | `(NULL, buffered)` (non-terminal) | Classic aggregation (sum, count, mean) |
| `passthrough` | N → N | Same tokens preserved | Tokens: `BUFFERED` (non-terminal) | Batch enrichment |

### Trigger Types

| Trigger | Fires When | Combined Behavior |
|---------|------------|-------------------|
| `count` | N tokens accumulated | First trigger to fire wins |
| `timeout_seconds` | Duration elapsed since batch start | Checked before each row and during source-idle polling |
| `condition` | Row matches expression | Immediate flush |
| End-of-source | Source exhausted | Always checked (implicit) |

**Not yet met in 0.8.22:** a `condition` can read `row['batch_count']` and `row['batch_age_seconds']` only, not the fields of the arriving row.

### Aggregation Execution Flow

```
Token T1 arrives at aggregation node
    │
    ▼
Leader adopts the blocked journal entry
    │
    ├── Record batch membership and (NULL, buffered) for both modes
    ├── AggregationExecutor.accept_adopted_row buffers the input
    │
    ├── Evaluate triggers:
    │   count >= threshold?     → FLUSH
    │   timeout elapsed?        → FLUSH
    │   condition matches row?  → FLUSH
    │   source exhausted?       → FLUSH
    │
    ├── No trigger → return (token held)
    │
    └── Trigger fires → execute_flush()
        │
        ├── Batch state: draft → executing
        ├── Retrieve buffered rows as list[PipelineRow]
        ├── Call transform.process(rows, ctx)
        ├── Returned error → the WHOLE batch fails (see Aggregation Invariants 2):
        │   ONE transaction records the verdict — one transform_errors row per
        │   member, one DIVERT routing_event for a named on_error sink, the
        │   state and batch executing → failed — then every member goes to
        │   on_error (below). Nothing else in this diagram runs.
        ├── Batch state: executing → completed
        │
        ├── transform mode:
        │   └── Create new tokens via expand_token()
        │       (contributing inputs reach (transient, batch_consumed))
        │
        └── passthrough mode:
            └── Enriched rows continue with original token IDs
                (the downstream path decides their outcomes)
```

### Crash Recovery

Aggregation buffers are durable in the scheduler journal (ADR-029): every
buffered token is a BLOCKED `token_work_items` row, written at buffer time.

- `restore_from_journal()` rebuilds buffers from BLOCKED journal rows after
  a crash; batch membership and counters derive from the audit trail
- Trigger evaluators resume from the journal's `barrier_blocked_at`
  timestamps plus the checkpoint's `barrier_scalars_json` trigger latches
- In-progress batches survive crashes and can be resumed
- A batch whose flush died before recording a verdict (the transform raised,
  or the process died mid-flush) is retried: `handle_incomplete_batches`
  marks it failed and creates a retry batch, and the restore follows the retry
  chain
- A batch whose FAILED verdict was recorded is never retried: resume completes
  that verdict's disposition (the named `on_error` sink or the discard pair,
  with the recorded reason) without invoking the transform again, so crash
  timing cannot change a failed batch's outcome

### Timeout Behavior

Timeout triggers are checked **before** each row is processed and while source
iteration is waiting for the next row. Buffered aggregation data can therefore
flush during true source-idle periods without requiring source-level heartbeat
rows.

### Aggregation Invariants

1. **Engine owns the buffer** — Transforms never manage batch state. This enables crash recovery, consistent trigger evaluation, and clean audit trail.
2. **Atomic batch execution** — If the transform returns `error`, ALL buffered rows fail together, and every one of them follows the aggregation's `on_error` (elspeth-d2e3f29d10). A named sink receives each buffered row with its ORIGINAL values as `(failure, on_error_routed)` — all members hand off BLOCKED → PENDING_SINK in one `complete_barrier`, and the sink records each terminal after durability. `discard` records each member `(failure, quarantined_at_source)`, the per-row discard pair, inside that same transaction. Either way each member gets a `transform_errors` row carrying the batch reason, which names the row index, field and expected/found type, never a row value; those rows, the DIVERT, and the FAILED state and batch are one transaction, and once it commits the verdict is final — a resume completes its disposition and never re-runs the batch. A Tier-2 plugin contract violation raised before the flush records anything — a buffered row that fails the aggregation's typed input schema, the plugin raising one, or a success result failing its output checks — fails the batch the same way (operator ruling 2026-09-23). A Tier-1 error, the batch-flush declaration cross-check, and any other exception the transform raises still abort the run.
3. **Cardinality validation** — If `expected_output_count` is set and the transform returns a different count, the batch fails.
4. **Passthrough preserves token identity** — In `passthrough` mode, the same `token_id` values continue after enrichment.
5. **Transform mode creates new lineage** — New tokens are created via `expand_token()` with parent linkage.

### Aggregation Audit Trail

| Record | Contents |
|--------|----------|
| `batches` | `batch_id`, `trigger_type`, `aggregation_node_id`, `status` (draft/executing/completed/failed) |
| `batch_members` | Which tokens belong to which batch (ordinal position) |
| `node_states` | Transform input/output hashes for the batch call; a failed flush stores the scrubbed batch reason in `error_json` |
| `token_outcomes` | Adopted tokens: `(NULL, buffered)`. Contributing inputs on a non-empty transform flush: `(transient, batch_consumed)`. Output tokens: determined by downstream journey. Failed batch: every input token `(failure, on_error_routed, <sink>)` or `(failure, quarantined_at_source)`. |
| `routing_events` | Failed batch with a named `on_error` sink: ONE DIVERT event on the flush node_state along `__error_<name>__` |
| `transform_errors` | Failed batch: one row per input token, destination = `on_error` |

---

## Token Identity Through Flow Control

Every token carries identity and lineage metadata that tracks its journey through system operations.

### TokenInfo Contract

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

### Identity Semantics

| Field | Stable Across | Changes When | Purpose |
|-------|--------------|--------------|---------|
| `row_id` | Fork, coalesce, aggregation | Never (source row identity) | Correlating tokens from same source row |
| `token_id` | Transform, gate | Fork (new children), coalesce (new merged), expand (new children) | Unique instance in specific DAG path |
| `branch_name` | Within a branch | Derived from the current fork frame | Identifying which branch a token is on |
| `fork_group_id` | Within a branch | Set at fork | Grouping siblings from same fork |
| `tokens.join_group_id` | After coalesce | Set at coalesce | Linking merged token to consumed tokens |
| `expand_group_id` | After expand | Set at expand | Linking expanded children to parent |

### Terminal States from Flow Operations

| Operation | Parent Token State | Child Token State |
|-----------|-------------------|-------------------|
| **Fork** | `(transient, fork_parent)` (terminal) | Determined by downstream journey |
| **Coalesce** | `(success, coalesced)` (terminal) for consumed tokens | Merged token continues |
| **Aggregation (transform mode)** | `(transient, batch_consumed)` (terminal) | New tokens via `expand_token()` |
| **Aggregation (passthrough mode)** | `(NULL, buffered)` → continue downstream | Same tokens continue |
| **Deaggregation** | `(transient, expand_parent)` (terminal) | New tokens via `expand_token()` |

### Complete Token State Diagram

```
Source token → processing → decision (success, failure or transient)
                   ↕
             (NULL, buffered)
```

A completed run decides each token exactly once. A non-resumable failed
or interrupted run records `(NULL, abandoned)` for undecided tokens.
See the [legal outcome and path pairs](token-outcomes/00-token-outcome-contract.md#legal-pairs).

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.3 | 2026-08-03 | Added row-scoped config-gate expression-error routing, failed-state audit semantics, and `gate_error_discarded` terminal provenance. |
| 1.2 | 2026-02-13 | RC-3 alignment — Removed plugin gate references (GateProtocol, BaseGate, PluginGateReason, GateResult, GateOutcome). Gate plugins were removed from the codebase on 2026-02-11. All gates are config-driven via GateSettings + ExpressionParser. |
| 1.1 | 2026-02-08 | Accuracy pass — Fixed RoutingReason union type (added TransformErrorReason, SourceQuarantineReason), corrected terminal states diagram (QUARANTINED/COALESCED/EXPANDED as independent states), fixed FORK_TO_PATHS minimum, added ExpressionSyntaxError, expanded fork_token() signature, added MANUAL trigger type, expanded expression language/forbidden constructs |
| 1.0 | 2026-02-08 | Initial contract — Gates (config + plugin), Forks, Coalesces, Aggregation, Token identity, Routing primitives |
