# ELSPETH Plugin Protocol Contract

> **Status:** ELSPETH 0.8.22
> **Last Updated:** 2026-12-28
> **Authority:** This document is the master reference for all plugin interactions.

## Overview

ELSPETH follows the Sense/Decide/Act (SDA) model:

```
SOURCE (Sense) → DECIDE → SINK (Act)
```

**Critical distinction:**

| Layer | What | Requires Code? |
|-------|------|----------------|
| **Plugins** | External system integration + business logic | Yes (validated system code) |
| **System Operations** | Token routing, batching, forking, merging | No (config-driven) |

### Plugins (This Document)

Plugins are **system code** developed by the same team that operates ELSPETH. They are independently validated and treated as trusted components. This is NOT a plugin marketplace—arbitrary external code is not accepted.

| Plugin | Purpose | Touches |
|--------|---------|---------|
| **Source** | Load data from external systems | Row contents |
| **Transform** | Apply business logic to rows | Row contents |
| **Sink** | Write data to external systems | Row contents |

### System Operations (NOT Plugins)

These are **config-driven** infrastructure provided by the ELSPETH engine:

| Operation | Purpose | Config Example |
|-----------|---------|----------------|
| **Gate** | Route tokens based on conditions | `condition: "row['score'] > 0.8"` |
| **Aggregation** | Batch tokens until trigger | `trigger: {count: 100}` |
| **Fork** | Split token to parallel paths | Routing action |
| **Coalesce** | Merge tokens from parallel paths | `policy: require_all` |

System operations work on **wrapped data** (tokens, metadata) and require no custom code.
Plugins work on **row contents** (the actual data) and are validated system code.

---

## Core Principles

### 1. Audit Is Non-Negotiable

Every plugin interaction is recorded. The audit trail must answer:
- What data entered the plugin?
- What did the plugin produce?
- When did it happen?
- Did it succeed or fail?

Plugins MUST return audit-relevant information. "Trust me, I did it" is not acceptable.

A plugin MUST NOT mutate its own config after build, including values held inside it such as arrays.
Checkpoints (a resumed run's included) and the audit trail record the configuration as of run start, so a later change is recorded nowhere.

### 2. Plugins Control Their Own Schedule

ELSPETH doesn't dictate internal timing. Plugins may:
- Block waiting for external resources (satellite links, APIs, databases)
- Queue work internally and process on their own schedule
- Batch operations for efficiency

The contract specifies WHEN methods are called, not HOW FAST plugins must respond.

### 3. Exception Handling: Three-Tier Trust Model

ELSPETH uses a three-tier trust model that determines how exceptions should be handled:

| Tier | Trust Level | Coercion | Exception Handling |
|------|-------------|----------|-------------------|
| **External Data** (Source input or transform-side external response) | Zero trust | ✅ Allowed at that external boundary | Validate, coerce, quarantine/return error failures |
| **Pipeline Data** (Post-source rows) | Elevated ("probably ok") | ❌ Forbidden | Check untyped fields and wrap value operations |
| **Our Code** (Plugin internals) | Full trust | ❌ N/A | Let it crash - bugs must surface |

#### The Key Insight: Type-Safe ≠ Operation-Safe

Even when a source validates the **types**, **values** can still cause operation failures. Check the type of any untyped field before use.

```python
from datetime import datetime

from elspeth.plugins.infrastructure.results import TransformResult

# Pipeline data is type-valid (int), but operation fails
row = {"divisor": 0}  # Passed source validation ✓
try:
    result = 100 / row["divisor"]
except ZeroDivisionError:
    result = TransformResult.error({"reason": "invalid_input", "field": "divisor"})

# Pipeline data is type-valid (str), but content is problematic
row = {"date": "not-a-date"}  # Passed as str ✓
try:
    parsed = datetime.fromisoformat(row["date"])
except ValueError:
    parsed = TransformResult.error({"reason": "invalid_input", "field": "date"})
```

#### The Divide-By-Zero Test

```python
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.contract_propagation import propagate_contract
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.results import TransformResult


# THEIR DATA value caused the error → WRAP AND HANDLE
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    try:
        result = row["value"] / row["divisor"]  # User's divisor=0
    except ZeroDivisionError:
        return TransformResult.error(
            {"reason": "invalid_input", "error_type": "division_by_zero", "field": "divisor"},
            retryable=False,
        )
    output = {**row.to_dict(), "result": result}
    output_contract = propagate_contract(row.contract, output, transform_adds_fields=True)
    return TransformResult.success(
        PipelineRow(output, output_contract),
        success_reason={"action": "transformed"},
    )

# OUR CODE caused the error → LET IT CRASH
def process_with_bug(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    # If _batch_count is 0, that's MY bug - I should have initialized it
    average = self._total / self._batch_count  # Let it crash!
    output = {**row.to_dict(), "average": average}
    output_contract = propagate_contract(row.contract, output, transform_adds_fields=True)
    return TransformResult.success(
        PipelineRow(output, output_contract),
        success_reason={"action": "transformed"},
    )
```

#### Coercion Rules by Plugin Type

| Plugin Type | May Coerce Types? | Why |
|-------------|-------------------|-----|
| **Source** | ✅ Yes | Normalizes external data at ingestion boundary (`"42"` → `42`) |
| **Transform** | ❌ No for pipeline rows; ✅ only for new external responses fetched by the transform | Pipeline data is validated; external API/LLM/DB/file responses are fresh Tier 3 boundaries |
| **Sink** | ❌ No | A wrong type is refused, not converted: the row goes the sink's `on_write_failure` way |

If a transform receives `"42"` when its `input_schema` says `int`, the row is rejected through its `on_error`. If a source or an upstream transform promised an `int`, the correct fix is to fix that plugin, NOT to coerce in the transform. If the same transform calls an external service and receives `"42"` in that response, that response is Tier 3 and must be validated/coerced immediately at the call boundary before being merged into the pipeline row.

#### The Boundary

```
┌─────────────────────────────────────────────────────────────────────┐
│                     PLUGIN PROCESSING                                │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  THEIR DATA VALUES (row field values, external responses)           │
│  ─────────────────────────────────────────────────────────          │
│  • Check types the schema leaves unspecified                        │
│  • Values may still cause operation failures                        │
│  • Wrap OPERATIONS in try/catch                                     │
│  • Return error result on failure                                    │
│  • Follow the configured error route                                  │
│                                                                      │
│  Examples:                                                           │
│  • row["value"] / row["divisor"] → catch ZeroDivisionError          │
│  • datetime.fromisoformat(row["date"]) → catch ValueError           │
│  • external_api.call(row["id"]) → catch ApiError                    │
│  • json.loads(row["payload"]) → catch JSONDecodeError               │
│                                                                      │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  THEIR DATA TYPES (at any external boundary)                        │
│  ─────────────────────────────────────────────────────────          │
│  • External data may have wrong types                               │
│  • Sources MAY coerce source input: "42" → 42, "true" → True        │
│  • Transforms MAY coerce fresh external responses they fetch        │
│  • Sources MUST quarantine rows that can't be coerced               │
│  • Transforms/Sinks MUST NOT coerce already-validated pipeline rows │
│                                                                      │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  OUR CODE (internal state, plugin logic)                            │
│  ─────────────────────────────────────────                          │
│  • Do NOT wrap in try/catch                                          │
│  • Let exceptions propagate                                          │
│  • Pipeline crashes - this is a bug to fix                           │
│                                                                      │
│  Examples:                                                           │
│  • self._counter / self._batch_size → if batch_size=0, that's a bug │
│  • self._buffer[index] → if index wrong, that's a bug               │
│  • self._connection.execute() → if connection is None, that's a bug │
│                                                                      │
└─────────────────────────────────────────────────────────────────────┘
```

#### Contract

| Zone | On Error | Plugin Action | ELSPETH Action |
|------|----------|---------------|----------------|
| **Their Data Values** | Row value causes operation error | Catch, return error result | Follow `on_error`, continue |
| **Their Data Types** | Wrong type at Source boundary | Coerce if possible, else error | Quarantine row, continue |
| **Their Data Types** | Wrong type in a row a Transform receives | Do not coerce; return `TransformResult.error(...)` naming the field, expected and found type (never the value) | Route the row via the transform's `on_error`, continue. At a batch node the whole batch fails ([Aggregation](#aggregation-token-batching)) |
| **Their Data Types** | Wrong type, null or missing field in a row a Sink receives | None: the engine checks the row before the sink sees it | Refuse the row, send it the sink's `on_write_failure` way, continue |
| **Our Code** | Internal state causes error | Let it crash | Record in audit, halt pipeline |
| **Lifecycle** | `on_start`/`on_complete`/`close` fails | Let it crash | Halt pipeline (config/code bug) |

**Not yet met in 0.8.22.** If rows reach one step with different types
for the same field, the run can stop. The field can come from two
sources or from a CSV document in `blob_csv_expand`.

**Rules:**
- Plugins MUST wrap operations on row values and return error results on failure
- Sources MAY coerce source input; transforms MAY coerce fresh external responses they fetch; transforms and sinks MUST NOT coerce already-validated pipeline rows
- Plugins MUST NOT wrap operations on internal state - let bugs surface
- If you're tempted to add `try/except` around your own logic, you have a bug to fix
- If a transform receives a wrong type, fix the upstream plugin or schema, never the value: do not coerce it. Reject that row by RETURNING an error. Never raise a bare `TypeError` (or any exception the engine does not convert): it escapes `process()` and aborts the whole run instead of routing one row ([ADR-008](../architecture/adr/008-runtime-contract-cross-check.md) §"TIER_1 registration is load-bearing"). `tests/unit/plugins/test_process_path_type_error_gate.py` refuses an explicit `raise TypeError` that a plugin class's own `process` reaches through its methods, same-module bases and module functions. It does not follow composed helper objects or code in another module, and it does not root a class that inherits `process` from another module, so passing it does not prove a transform cannot abort ([CONTRIBUTING](../../CONTRIBUTING.md#gate-no-bare-typeerror-on-a-plugin-process-path) lists its blind spots).

### 4. Lifecycle Hooks

The protocol requires all lifecycle hooks. Inherit the base hooks unless
the plugin needs setup or cleanup. An empty `on_start()` override skips
the base setup.

**Not yet met in 0.8.22:** The audit trail records every lifecycle event. Even an empty `on_start()` produces an audit record: "plugin started at timestamp X". This is defensible under audit.

Today the engine calls the hooks without writing a separate audit record for each call.

For plugins whose `on_start()` succeeded, the engine calls `on_complete()` during cleanup even on error, then `close()`. Overrides must call `super().on_start(ctx)` and `super().on_complete(ctx)` respectively. Resume and replay skip source lifecycle hooks, and only live runs start sinks.

### 5. Built-In Discovery Is Dynamic

Built-in plugins are discovered by scanning `PLUGIN_SCAN_CONFIG` in
`src/elspeth/plugins/infrastructure/discovery.py`. The scan is non-recursive:
top-level `sources/`, `transforms/`, and `sinks/` modules are discovered
automatically, while new subdirectories must be listed explicitly.
`PluginManager.register_builtin_plugins()` registers the discovered classes via
generated pluggy hook implementations. There is no separate CLI registry for
new built-in plugins.

---

## Plugin Types

### Source

**Purpose:** Load data into the pipeline. A pipeline has one or more named sources.
A [preparation run](../../examples/prepare_payloads.py) that registers files
for a later CLI run processes no rows.

**Data Flow:** Produces rows on its own schedule.

#### Required Attributes

```python
name: str                          # Plugin identifier (e.g., "csv", "api", "satellite")
config_model: type[PluginConfig] | None
output_schema: type[PluginSchema]  # Schema of rows this source produces
node_id: str | None                # Set by orchestrator after registration
determinism: Determinism           # See Determinism Declaration section for all 6 levels
plugin_version: str                # Semantic version for reproducibility
source_file_hash: str | None       # Entry-point module hash for audit identity
declared_guaranteed_fields: frozenset[str]  # Runtime producer guarantee surface (ADR-016)
observed_value_type: ClassVar[str | None]
_output_schema_config: SchemaConfig | None
_on_validation_failure: str
on_success: str | None
```

`source_file_hash` identifies the released plugin file. It is not proof
against changes on the host.

`declared_guaranteed_fields` is the runtime declaration surface used by the
source boundary contract. Sources derive it from their effective
`SchemaConfig` after any source-specific schema rewrite. For example, the text
source's observed-mode column heuristic must be reflected here, not only in the
raw config dict.

A source passes this set to `admit_source_row`, which rejects a row that lacks
one of the fields; the row follows `on_validation_failure`. It also passes
`source_written_fields`, the fields that the plugin writes itself. Their absence
is a fault in the plugin code: such a row reaches the engine's boundary check,
which ends the run. A source whose rows can only have the fields it writes calls
`refuse_unmeetable_guarantees` when its configuration is validated.

`field_renames: SourceFieldRenames` (a property; `BaseSource` provides it from
the `_field_mapping` and `_field_mapping_keys` a mapping-bearing source sets at
construction) is the source's `field_mapping` (key -> row key, empty when the
source renames nothing) together with what the source matches those keys
against: `normalized` — the normalized external name (a header row, JSON object
keys, Dataverse attributes) — or `as_written` — the configured column names
verbatim (headerless CSV: explicit `columns`, or the schema's field names). The
field-name spelling rule resolves every downstream declaration through it at
build time, in the pipeline build and the Web Composer alike, so a source that
renames must expose its renames here, keyed exactly as its own
`resolve_field_names` call keys them.

#### Required Configuration

```yaml
sources:
  my_source:
    plugin: csv
    on_success: validated
    options:
      path: data/input.csv
      schema:
        mode: fixed
        fields: ["name: str", "age: int"]
      on_validation_failure: quarantine_sink  # Sink name, or "discard"
```

**`on_validation_failure`** (REQUIRED):
- Specifies destination for rows that fail schema validation/coercion
- Value must be a sink name or `"discard"` for explicit drop
- Cannot be omitted, empty, or null - operator must acknowledge bad data handling
- Even when `"discard"`, a `validation_errors` row is recorded in the audit trail

**Quarantine behavior:**
1. Source attempts to validate/coerce row against `output_schema`
2. If validation fails:
   - `validation_errors` row recorded (always, even for discard)
   - Row routed to configured sink OR dropped if `"discard"`
   - Row does NOT enter the pipeline
3. If validation succeeds:
   - Row enters pipeline as normal

#### Required Methods

```python
def __init__(self, config: dict[str, Any]) -> None:
    """Initialize with configuration.

    Called once at pipeline construction.
    Validate config here - fail fast if misconfigured.
    """

def load(self, ctx: SourceContext) -> Iterator[SourceRow]:
    """Yield rows from the source.

    MAY BLOCK internally waiting for data (satellite downlink, API polling).
    Yields rows on source's own schedule.
    Iterator exhausts when source has no more data.

    If the rest of the input cannot be read, the source records why with
    ctx.record_validation_error() as its LAST record, locks its contract and
    raises SourceNotReadToEndError(reason, error_id=token.error_id,
    last_row=...) with the same text and the ID from the token of that
    record. last_row is the SourceRow.quarantined() of that refusal, or None
    if it is discarded. It is not yielded before: a stop of the run between
    the two would lose the end. Returning instead would say that the input
    was read to its end. The reason is shown to the user: it names the place
    and the cause, and no value from the input.

    Returns:
        Iterator yielding SourceRow instances - either SourceRow.valid() for
        valid rows or SourceRow.quarantined() for invalid rows.

    See the source example in PLUGIN.md for schema admission and error recording.
    """

def close(self) -> None:
    """Release resources.

    Called after on_complete() or on error.
    MUST NOT raise - log errors internally if cleanup fails.
    """
```

#### Lifecycle Hooks

```python
def on_start(self, ctx: LifecycleContext) -> None:
    """Called before load().

    Use for: Opening connections, authenticating, preparing resources.
    Should be reasonably quick - heavy blocking belongs in load().

    If this fails, it's a CODE BUG - pipeline crashes.
    """

def on_complete(self, ctx: LifecycleContext) -> None:
    """Called during cleanup, including after SourceNotReadToEndError.

    Use for: Finalization, recording completion metrics.

    If this fails, it's a CODE BUG - pipeline crashes.
    """
```

#### Lifecycle

```
__init__(config)
    │
    ▼
on_start(ctx)           ← Setup connections, auth
    │
    ▼
load(ctx) ─► yields rows on source's schedule
    │        (may block internally)
    │
    ▼ (iterator exhausts)
on_complete(ctx)        ← Finalization
    │
    ▼
close()                 ← Release resources
```

#### SourceRow Contract

```python
from elspeth.contracts import SourceRow
```

`SourceRow` is a frozen dataclass. It carries `row`, `is_quarantined`,
`quarantine_error`, `quarantine_destination`, `contract`, `source_row_index`,
`validation_error_id`, `quarantine_header_contract` and `quarantine_substitutions`.
Its factories require a keyword-only source position.

```text
SourceRow.valid(row: dict[str, Any], *, contract: SchemaContract, source_row_index: int) -> SourceRow
SourceRow.quarantined(row: Any, error: str, destination: str, *, source_row_index: int,
                      validation_error_id: str | None = None,
                      header_contract: SchemaContract | None = None) -> SourceRow
SourceRow.to_pipeline_row(self) -> PipelineRow  # raises ValueError for quarantined rows
```

**Usage:**
- Valid rows: `SourceRow.valid(row_dict, contract=schema_contract, source_row_index=source_row_index)`
- Invalid rows: `SourceRow.quarantined(row_data, error_message, destination_sink, source_row_index=source_row_index)`
- The `contract` parameter is required for valid rows; without it the engine cannot create downstream `PipelineRow` values
- Quarantined rows never have contracts

#### Audit Records

- `on_start` called timestamp
- `on_complete` called timestamp
- `run_sources` records the source lifecycle state.
- `rows` records `row_id`, `source_node_id`, `source_row_index`, `ingest_sequence` and `source_data_hash`.
- `validation_errors` records the rejection, including `error_id`, `run_id`, `node_id`, `row_hash`, `row_data_json`, `error`, `schema_mode`, `destination` and `created_at`.

#### Source row identity — no fabrication

**Constraint.** Each persisted row has two identity fields:

- `source_row_index`: the row's position within *this source's own
  emission stream* (0-indexed, monotone, no gaps the source did not
  itself introduce).
- `ingest_sequence`: a global per-run monotone ordering value the engine
  assigns at the boundary where the source's row enters the orchestrator.

The orchestrator raises `OrchestrationInvariantError` for a missing source position. `RowTokenRepository.prepare_source_row` rejects either missing field with `AuditIntegrityError`.

> *Do not fabricate source_row_index or ingest_sequence from row_index.*

**Why.** `source_row_index` and `ingest_sequence` are Tier-1 audit
evidence — see
[Data Trust and Error Handling](../guides/data-trust-and-error-handling.md)
§The Three-Tier Trust Model. They are the durable identity primitives
that resume, replay, and cross-source ordering depend on. Substituting
an arbitrary value (most commonly: `row_index` — the orchestrator's
positional count of yielded rows, which can differ after a discard) gives the audit trail a confident wrong answer. An auditor
running `elspeth explain` on a row with fabricated identity gets back a
value the source never actually asserted; the audit story breaks and the
wrong answer is indistinguishable from a correct one.

This is the fabrication decision test (same guide §The Decision Test)
applied at the source boundary: if the source plugin does not know
`source_row_index` — because it doesn't natively track per-source row
position — then the correct value is **not knowable**, and the only
honest action is to crash. The engine deliberately raises rather than
defaulting.

**What the audit trail looks like under correct identity.**

```
rows.source_node_id        = "source_customer_events_012345abcdef"
rows.source_row_index      = 42          # 43rd row from THIS source
rows.ingest_sequence       = 1024        # 1025th row from ALL sources in this run
rows.row_index             = 42          # orchestrator's count of yielded rows
```

`elspeth explain --run <run_id> --row <row_id> --database <db> --json` shows the row's lineage. Resume uses the durable scheduler journal.

**What the audit trail looks like under fabricated identity.** If a
source plugin computes `source_row_index = self._counter` where
`_counter` resets on retry, or — worse — sets `source_row_index =
row_index` because that field happened to be available, the audit DB
ends up with rows whose identity values reflect orchestrator state, not
source state. Reusing an index for another row from the same source violates the
`(run_id, source_node_id, source_row_index)` unique constraint. A unique
but incorrect index misidentifies the source record even when the engine's
`ingest_sequence` is correct.

**What a source plugin must do.** Track per-source row position
explicitly inside the plugin (an instance counter, an offset field on
the upstream record, a database cursor position — whatever the source
genuinely knows). Pass that value as `source_row_index` on every row.
The orchestrator assigns `ingest_sequence` at the boundary, so plugins
do not compute it; they just must not invent it themselves. If the
source genuinely cannot provide `source_row_index` (a streaming API
with no notion of position, for instance), the source plugin is not
yet engine-compatible — file a design ticket, do not paper over the
gap in plugin code.

**Cross-references.**

- Engine checks in `src/elspeth/engine/orchestrator/source_iteration.py` and
  `src/elspeth/core/landscape/data_flow/tokens.py`.
- Schema invariants on the persisted columns:
  [Landscape — Per-row source identity](../architecture/landscape.md#per-row-source-identity-adr-025).
- Why these fields exist and what they mean for cross-source ordering:
  [ADR-025 §Decision 4](../architecture/adr/025-multi-source-ingestion.md)
  and [ADR-026 §Decision 3](../architecture/adr/026-durable-token-scheduler.md).
- A lint rule that detects `source_row_index = row_index` and similar
  fabricating patterns in Source plugin code is tracked under legacy issue tracker
  `elspeth-92afea0d23`; until it lands, this contract is the
  authoritative discoverable statement of the rule.

---

### Transform

**Purpose:** Apply business logic to rows. Stateless between calls.

**Data Flow:** Row(s) in → row(s) out (possibly modified).

#### Required Attributes

```python
from types import MappingProxyType

name: str
config_model: type[PluginConfig] | None
input_schema: type[PluginSchema]
output_schema: type[PluginSchema]
node_id: str | None
determinism: Determinism
plugin_version: str
source_file_hash: str | None
on_success: str | None
on_error: str | None
requires_runtime_preflight: bool = False
is_batch_aware: bool = False  # Set True for batch processing at aggregation nodes
supports_row_mode_when_batch_aware: bool = False
requires_aggregation_batch_context: bool = False
requires_complete_source_batch: bool = False
max_batch_rows: int | None = None
flush_emits_one_row_per_buffered_row: bool = False
flush_may_emit_multiple_rows: bool = False
creates_tokens: bool = False  # Set True for deaggregation (1→N row expansion)
passes_through_input: bool = False  # Set True only when every emitted row preserves input fields
can_drop_rows: bool = False  # Set True only when pass-through transform may intentionally emit zero rows
forwards_input_fields: bool = False
removed_input_fields: frozenset[str] = frozenset()
header_spelled_lookups: Mapping[str, str] = MappingProxyType({})
preserves_input_values: bool = False
declared_string_input_fields: frozenset[str] = frozenset()
declared_input_fields: frozenset[str] = frozenset()  # Required input-field declaration (single-row only)
declared_output_fields: frozenset[str] = frozenset()  # Guaranteed per-emitted-row output fields
renamed_input_fields: Mapping[str, str] = MappingProxyType({})  # Identity-carrying renames (source spelling -> new name)
_output_schema_config: SchemaConfig | None = None  # Required when output fields are declared
```

`renamed_input_fields` names every field `process()` moves to a new key while
its output contract carries the field's recorded original name onto that key
(`narrow_contract_to_output(renamed_fields=...)` — field_mapper's flat
`mapping`), so a lookup of any spelling of the old field reads the new one.
The key is the rename's source as configured (a LOOKUP, which may be a header
spelling). The field-name spelling rule's build-time resolution follows these
renames between the sources and every declaring node, in the pipeline build
and the Web Composer alike, so a transform that carries a field's identity to
a new name must declare exactly the renames it passes to
`narrow_contract_to_output`.

#### Token Creation (Deaggregation)

Transforms that expand one row into multiple rows must declare `creates_tokens = True`:

```python
from typing import Any

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.contracts.contract_propagation import propagate_contract


class JSONExplode(BaseTransform):
    name = "example_json_explode"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:0000000000000000"  # Replace before CI
    determinism = Determinism.DETERMINISTIC
    creates_tokens = True  # Engine creates new tokens for each output row
    declared_output_fields = frozenset({"item", "item_index"})
    config_model = TransformDataConfig

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = TransformDataConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        self._schema_config = cfg.schema_config
        self.input_schema, self.output_schema = self._create_schemas(
            cfg.schema_config, "ExpandItems", adds_fields=True
        )
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        if "items" not in row:
            return TransformResult.error({"reason": "missing_field", "field": "items"})
        items = row["items"]
        # Row data the source types `any`: check it, never coerce or raise.
        # PipelineRow deep-freezes a list into a tuple.
        if type(items) not in (list, tuple):
            return TransformResult.error(
                {
                    "reason": "invalid_input",
                    "field": "items",
                    "error_type": "wrong_type",
                    "error": f"must be a list, got {type(items).__name__}",
                },
                retryable=False,
            )
        if not items:
            return TransformResult.success_empty(success_reason={"action": "filtered"})
        outputs = [{**row.to_dict(), "item": item, "item_index": i}
                   for i, item in enumerate(items)]
        contract = propagate_contract(row.contract, outputs[0], transform_adds_fields=True)
        contract = self._apply_declared_output_field_contracts(contract)
        contract = self._align_output_contract(contract)
        return TransformResult.success_multi(
            [PipelineRow(output, contract) for output in outputs],
            success_reason={"action": "split", "metadata": {"output_count": len(items)}},
        )
```

**Invariants:**
- `creates_tokens=True` + `success()` → single output (allowed, like passthrough)
- `creates_tokens=True` + `success_multi()` → engine creates new tokens per output row
- `creates_tokens=False` + `success_multi()` → RuntimeError on the single-row transform path. Batch flushes use their own output rules.
- `success_multi([])` is invalid (no silent drops) - use `success_empty()` for intentional zero emission
- If `passes_through_input=True` and zero emission is intentional, the transform must also declare `can_drop_rows=True`

For ADR-009 invariant coverage, a transform participates through three hooks:
`probe_config()`, `forward_invariant_probe_rows()` /
`backward_invariant_probe_rows()`, and
`execute_forward_invariant_probe()` /
`execute_backward_invariant_probe()`. The harness owns discovery and
assertions; the transform owns how to instantiate, shape, and execute a
hermetic representative probe. This keeps external-call and
`BatchTransformMixin` transforms from forcing transport-specific branches into
the invariant harness itself.

#### Zero-Emission Filters

Transforms that intentionally emit zero rows must use `TransformResult.success_empty(...)`.

- `can_drop_rows=False` (default): zero-emission success is a runtime declaration violation for pass-through transforms
- `can_drop_rows=True`: pass-through transform may intentionally terminate the row with terminal outcome `(success, filter_dropped)`
- `can_drop_rows` is governance, not batching: it does not permit `success_multi([])`

**Engine semantics:**
- When a deaggregation transform (`creates_tokens=True`) returns `success_multi()` for a single input token, the engine creates N child tokens via `expand_token()` and the parent token reaches terminal pair `(transient, expand_parent)` (children continue).

#### Batch-Aware Transforms

Transforms can declare `is_batch_aware = True` to receive batched rows when used at aggregation nodes:

```python
from dataclasses import replace
from typing import Any

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract_factory import create_contract_from_config


class SummaryTransform(BaseTransform):
    name = "summary"
    plugin_version = "1.0.0"
    source_file_hash: str | None = "sha256:0000000000000000"  # Replace before CI
    determinism = Determinism.DETERMINISTIC
    is_batch_aware = True
    declared_output_fields = frozenset({"total", "count"})
    config_model = TransformDataConfig

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        cfg = TransformDataConfig.from_dict(config, plugin_name=self.name)
        self._initialize_declared_input_fields(cfg)
        required = set(cfg.schema_config.required_fields or ()) | {"value"}
        self._schema_config = replace(cfg.schema_config, required_fields=tuple(sorted(required)))
        self.input_schema, self.output_schema = self._create_schemas(
            self._schema_config, "Summary", adds_fields=True
        )
        self._output_schema_config = SchemaConfig.from_dict(
            {"mode": "fixed", "fields": ["total: float", "count: int"]}
        )
        self._aggregate_output_contract = create_contract_from_config(self._output_schema_config)

    def process(
        self,
        rows: list[PipelineRow],
        ctx: TransformContext,
    ) -> TransformResult:
        values: list[int | float] = []
        for index, row in enumerate(rows):
            if "value" not in row:
                return TransformResult.error({"reason": "missing_field", "field": "value"})
            value = row["value"]
            # Row data: never coerced, never raised. `type()`, not isinstance:
            # bool is an int. The reason names the row index, field and type,
            # never the value.
            if type(value) not in (int, float):
                return TransformResult.error(
                    {
                        "reason": "invalid_input",
                        "error_type": "wrong_type",
                        "field": "value",
                        "expected": "int or float",
                        "actual_type": type(value).__name__,
                        "error": f"must be int or float, got {type(value).__name__} in row {index}",
                    },
                    retryable=False,
                )
            values.append(value)
        return TransformResult.success(
            PipelineRow(
                {"total": float(sum(values)), "count": len(rows)},
                self._aggregate_output_contract,
            ),
            success_reason={"action": "aggregated", "metadata": {"batch_size": len(rows)}},
        )
```

**How it works:**

1. Transform is configured at an aggregation node (see "Aggregation" below)
2. Engine buffers rows until trigger fires (count, timeout, condition)
3. Engine calls `transform.process(rows: list[PipelineRow], ctx)` with the batch
4. Transform returns the aggregated result, or `TransformResult.error(...)` when
   any buffered row cannot be processed. One bad row fails the WHOLE batch: a
   reductive result over the rows that happened to be good would describe a set
   nobody asked for. A check inside a helper that returns a value raises a
   plugin-owned exception that `process()` catches once and converts; the
   built-in batch transforms use `BatchRowTypeError`
   (`plugins/transforms/_batch_row_types.py`, `as_reason()` renders the
   value-free reason)

> **Implementation note:** Batch-aware transforms implement `BatchTransformProtocol` — a separate protocol from `TransformProtocol`. The key difference is the `process()` signature: `BatchTransformProtocol.process(rows: list[PipelineRow], ctx)` receives a list of `PipelineRow`, while `TransformProtocol.process(row: PipelineRow, ctx)` receives a single row. Both protocols share most attributes (`name`, `input_schema`, `output_schema`, `is_batch_aware`, `creates_tokens`, `declared_output_fields`, and `_output_schema_config`).

**Key points:**
- `is_batch_aware = False` (default): Transform implements `TransformProtocol`, receives single `PipelineRow`
- `is_batch_aware = True`: Transform implements `BatchTransformProtocol`, receives `list[PipelineRow]` at aggregation nodes
- The engine decides when to batch based on pipeline configuration
- `declared_input_fields` is a single-row precondition surface; batch-aware transforms must leave it empty. A batch transform states the columns every buffered row must carry through `schema.required_fields` (`schema_required_input_fields()`), and the flush's input check classifies a miss with the per-row rule (ADR-013 Amendment 2026-09-27): a field the build never proved present and the row does not carry fails the batch through `on_error` (`missing_field`); a proven field missing, or one the payload carries while the contract lost it, aborts (Tier 1)

#### Collector output counts

Set `flush_may_emit_multiple_rows` on the configured transform when a
successful batch flush can produce more than one row. For example, a
summary that groups by a column can emit one row per distinct group.
`BaseTransform` defaults this flag to `False`. Plugins implementing the
protocol directly must supply it. Use `flush_emits_one_row_per_buffered_row`
for a flush that always returns one row per input in order.

A collector inside another scope or a branch that ends at a coalesce or
row union must return exactly one row for its enclosing member on success.
Validation rejects either declaration above in that position. The engine
also checks the actual count before releasing any rows. To keep a single
summary, leave `group_by` unset on `batch_stats` and move replication after
the merge. A top-level collector can emit multiple rows.

#### Error Routing (`on_error`)

```yaml
transforms:
  - name: price_calculator
    plugin: custom_transform
    input: validated
    on_success: priced
    # REQUIRED: where rows go when the transform returns an error
    on_error: failed_calculations  # Sink name, or "discard"
```

**`on_error`** (REQUIRED on every transform and aggregation):
- Specifies destination for rows where transform returns `TransformResult.error()`
- Value must be a sink name or `"discard"` for explicit drop (inside a bound
  region a transform may also name that region's closer)
- A routed row is recorded as `(failure, on_error_routed)` at the named sink;
  under `"discard"` it is `(failure, quarantined_at_source)`. Either way the
  node_state is FAILED and a `transform_errors` row records the reason

**Error vs Bug distinction:**

| Scenario | Signal | Behavior |
|----------|--------|----------|
| **Processing Error** | `TransformResult.error(...)` | Route to `on_error` sink |
| **Transform Bug** | Exception thrown | CRASH immediately |

```python
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.contract_propagation import propagate_contract
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.results import TransformResult


# PROCESSING ERROR - legitimate, uses on_error routing
def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    if row["quantity"] == 0:
        return TransformResult.error(
            {"reason": "invalid_input", "error_type": "division_by_zero", "field": "quantity"},
            retryable=False,
        )
    output = {**row.to_dict(), "unit_price": row["total"] / row["quantity"]}
    output_contract = propagate_contract(row.contract, output, transform_adds_fields=True)
    return TransformResult.success(
        PipelineRow(output, output_contract),
        success_reason={"action": "transformed"},
    )

# TRANSFORM BUG - crashes, does NOT use on_error routing
def process_with_bug(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
    return TransformResult.success(
        PipelineRow({"value": row["nonexistent"]}, row.contract),  # KeyError = BUG
        success_reason={"action": "processed"},
    )
```

#### Required Methods

```python
def __init__(self, config: dict[str, Any]) -> None:
    """Initialize with configuration."""

def process(
    self,
    row: PipelineRow,
    ctx: TransformContext,
) -> TransformResult:
    """Process a single row.

    Args:
        row: Input row as PipelineRow (immutable, supports dual-name access)
        ctx: Plugin context

    Returns:
        TransformResult.success(PipelineRow(...), success_reason={...}) - processed row
        TransformResult.success_multi([PipelineRow(...)], success_reason={...}) - multiple output rows
        TransformResult.error(reason, retryable=bool) - processing failed

    Notes:
        - For batch-aware transforms (is_batch_aware=True), the engine may buffer
          rows and call this with aggregated data when used in aggregation nodes
        - PipelineRow is immutable and supports both normalized and original field names
        - MUST be a pure function for DETERMINISTIC transforms

    Exception handling:
        - Data validation errors → return TransformResult.error()
        - Code bugs → let exception propagate (will crash)
    """

def close(self) -> None:
    """Release resources."""
```

#### Lifecycle Hooks

```python
def runtime_preflight(self, ctx: LifecycleContext) -> None:
    """Check external readiness when requires_runtime_preflight is True."""

def on_start(self, ctx: LifecycleContext) -> None:
    """Called before any rows are processed."""

def on_complete(self, ctx: LifecycleContext) -> None:
    """Called after all rows are processed."""
```

#### TransformResult Contract

```python
from elspeth.plugins.infrastructure.results import TransformResult
```

```text
TransformResult(status, row, reason, retryable=False, rows=None, success_reason=None,
                input_hash=None, output_hash=None, duration_ms=None, context_after=None,
                *, complete_fields=None)
```

Use `row` for one `PipelineRow` or `rows` for a tuple sharing one contract
instance. `is_multi_row` tests whether `rows` is set, including the empty
tuple from `success_empty()`. `has_output_data` tests whether either is set.
The executor sets the hashes and duration. Errors may include `complete_fields`.

**Invariants:**
- `status == "success"` requires `has_output_data == True` AND `success_reason is not None`
- `row` and `rows` are mutually exclusive (exactly one is set on success)
- `status == "error"` requires `reason is not None`
- If `success_reason` is missing on success, `__post_init__` will crash (plugin bug)

**Factory methods:**

```python
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.plugins.infrastructure.results import TransformResult

output_contract = create_contract_from_config(
    SchemaConfig.from_dict({"mode": "fixed", "fields": ["value: int"]})
)
output_dict = {"value": 3}
row1, row2 = {"value": 1}, {"value": 2}

# REQUIRED: success_reason parameter (keyword-only)
TransformResult.success(
    PipelineRow(output_dict, output_contract),
    success_reason={"action": "processed"},
    context_after=None,  # Optional operational metadata
)

output_rows = (PipelineRow(row1, output_contract), PipelineRow(row2, output_contract))
TransformResult.success_multi(
    output_rows,
    success_reason={"action": "split", "metadata": {"count": len(output_rows)}},
    context_after=None,  # Optional operational metadata
)

TransformResult.success_empty(
    success_reason={"action": "filtered"},
    context_after=None,  # Optional operational metadata
)

TransformResult.error(
    reason={"reason": "invalid_input", "field": "amount"},
    retryable=False,
    context_after=None,  # Optional operational metadata from partial execution
)
```

**Multi-row usage:**

```python
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.contract_propagation import propagate_contract
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.results import TransformResult

# For deaggregation see JSONExplode above.
# Batch passthrough with flush_emits_one_row_per_buffered_row = True
def process(self, rows: list[PipelineRow], ctx: TransformContext) -> TransformResult:
    outputs = [{**row.to_dict(), "batch_size": len(rows)} for row in rows]
    shared = rows[0].contract
    for row in rows[1:]:
        shared = shared.merge_for_batch(row.contract)
    contract = propagate_contract(shared, outputs[0], transform_adds_fields=True)
    contract = self._apply_declared_output_field_contracts(contract)
    contract = self._align_output_contract(contract)
    return TransformResult.success_multi(
        [PipelineRow(output, contract) for output in outputs],
        success_reason={"action": "enriched", "metadata": {"batch_size": len(rows)}},
    )
```

#### Lifecycle

```
__init__(config)
    │
    ▼
on_start(ctx)
    │
    ▼
┌─────────────────────────────┐
│ process(row, ctx) × N       │  ← Called for each row
│     │                       │
│     ▼                       │
│ TransformResult             │
└─────────────────────────────┘
    │
    ▼
on_complete(ctx)
    │
    ▼
close()
```

A transform that an aggregation or a collector runs has the same lifecycle.
The run starts and closes the plugin once, and each `process()` call receives
one batch or one group. A follower that joins a run never flushes a collector,
so it does not start the collector's plugin.

#### Audit Records

- Each `process()` call: input_hash, output_hash, duration_ms, status
- Errors: exception type, message, retryable flag
- A **`transform_errors` row** for each row failure routed through `on_error`
  (one per buffered token when a batch fails):
  - `error_id`, `run_id`, `token_id`, `transform_id`
  - `row_hash` and `row_data_json` (the input row)
  - `error_details_json` (the reason from `TransformResult.error()`)
  - `destination` (sink name or `"discard"`)
  - `created_at`

  The token's terminal outcome, with its `error_hash`, is recorded separately
  in `token_outcomes`.

---

### Sink

**Purpose:** Output data to external destination. One or more per run.

**Data Flow:** Receives rows, produces artifacts.

#### Required Attributes

```python
name: str
config_model: type[PluginConfig] | None
input_schema: type[PluginSchema]
node_id: str | None
idempotent: bool                # Legacy metadata; not recovery authority
determinism: Determinism
plugin_version: str
source_file_hash: str | None
declared_required_fields: frozenset[str]
_on_write_failure: str | None
effect_call_type: ClassVar[CallType]
effect_mode_remediation: ClassVar[str | None]
effect_protocol_version: ClassVar[str]  # Must be "sink-effect-v1"
supported_effect_modes: ClassVar[frozenset[str]]
supported_effect_input_kinds: ClassVar[frozenset[SinkEffectInputKind]]
```

#### Required Methods

```python
def __init__(self, config: dict[str, Any]) -> None:
    """Initialize with configuration."""

@classmethod
def _resolve_sink_effect_mode(
    cls, config: Mapping[str, object], *, purpose: SinkEffectExecutionPurpose
) -> ResolvedSinkEffectMode | None:
    """Resolve the mode from validated options."""

def _validate_sink_effect_capability_configuration(
    self, *, mode: str, required_input_kind: SinkEffectInputKind
) -> None:
    """Check the instance configuration for that mode."""

def inspect_effect(
    self,
    request: SinkEffectInspectionRequest,
    ctx: RestrictedSinkEffectContext,
) -> SinkEffectInspection:
    """Inspect the target before planning, or return NO_INSPECTION_REQUIRED."""

def prepare_effect(
    self,
    request: SinkEffectPrepareRequest,
    ctx: RestrictedSinkEffectContext,
) -> SinkEffectPlan:
    """Return the complete immutable plan; this method performs no publication."""

def reconcile_effect(
    self,
    plan: SinkEffectPlan,
    ctx: RestrictedSinkEffectContext,
) -> SinkEffectReconcileResult:
    """Prove NOT_APPLIED, APPLIED_WITH_EXACT_DESCRIPTOR, or UNKNOWN."""

def commit_effect(
    self,
    plan: SinkEffectPlan,
    ctx: RestrictedSinkEffectContext,
) -> SinkEffectCommitResult:
    """Apply exactly the persisted plan and return its exact descriptor/outcomes."""

def close(self) -> None:
    """Release resources.

    Called after on_complete() or on error.
    """
```

`BaseSink` also requires `write(rows, ctx)` and `flush()`. Refuse direct
publication in `write()`. `flush()` can do nothing if effect commit owns all
handles. Neither method establishes whether a write succeeded during recovery.
Publish and reconcile through the four effect methods. Preflight refuses a sink
unless all four methods are callable and its class declares the exact
`sink-effect-v1` version, a nonempty `frozenset` of modes and the required
input kind.

`SinkEffectInputKind.PIPELINE_MEMBERS` carries ordered pipeline rows.
`SinkEffectInputKind.AUDIT_EXPORT_SNAPSHOT` carries a restricted, sealed audit
snapshot reader. An adapter must declare each kind it actually supports.

#### Lifecycle Hooks

```python
def on_start(self, ctx: LifecycleContext) -> None:
    """Called before any writes.

    Use for setup only. Publish through commit_effect().
    """

def on_complete(self, ctx: LifecycleContext) -> None:
    """Called during cleanup, before close, including on error.

    The run CANNOT complete until on_complete() returns for ALL sinks.
    """
```

#### Sink effect result and ArtifactDescriptor contract

`prepare_effect()` returns a `SinkEffectPlan` bound to the effect ID, protocol
version, input kind, target, plan/payload hashes, descriptor mode, inspection
mode, and bounded safe evidence. `commit_effect()` returns the exact
`ArtifactDescriptor`, bounded evidence, and disjoint accepted/diverted member
ordinals. Reconciliation returns a value from a closed result set:

| Result | Meaning | Coordinator action |
|---|---|---|
| `NOT_APPLIED` | The target proves the exact plan is absent. | Commit once only if the recorded history also permits it, then finalize the returned descriptor. |
| `APPLIED_WITH_EXACT_DESCRIPTOR` | The exact plan is proven applied. | Finalize from that descriptor without committing again. |
| `UNKNOWN` | Exact absence and exact application are both unprovable. | Hold that write and its successors. Continue independent outputs and other members of a row-by-row write. |

`NO_INSPECTION_REQUIRED` is an inspection mode, not a reconcile result. It is
valid only where the adapter does not need target state to prepare an exact
plan. It does not waive reconciliation after a response-lost commit.

```python
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

@dataclass(frozen=True, slots=True)
class ArtifactDescriptor:
    artifact_type: Literal["file", "database", "webhook"]
    path_or_uri: str              # Where the artifact lives
    content_hash: str             # SHA-256 of content (REQUIRED)
    size_bytes: int               # Size of artifact (REQUIRED)
    metadata: MappingProxyType[str, object] | None = None  # Type-specific metadata
```

**Factory methods:**

```text
ArtifactDescriptor.for_file(path: str, content_hash: str, size_bytes: int) -> ArtifactDescriptor
ArtifactDescriptor.for_database(url: SanitizedDatabaseUrl, table: str, content_hash: str, payload_size: int, row_count: int) -> ArtifactDescriptor
ArtifactDescriptor.for_webhook(url: SanitizedWebhookUrl, content_hash: str, request_size: int, response_code: int) -> ArtifactDescriptor
```

> **URL sanitization is enforced at the type level.** `for_database()` and `for_webhook()` require pre-sanitized URL types, NOT plain strings. Use `SanitizedDatabaseUrl.from_raw_url(url)` or `SanitizedWebhookUrl.from_raw_url(url)` to strip credentials before passing to the factory. This prevents secrets from entering the audit trail. Both factory methods include `isinstance()` enforcement and raise `TypeError` on plain strings.

#### content_hash Requirement

The `content_hash` field is REQUIRED and proves what was written. Hash computation differs by artifact type:

| Artifact Type | What Gets Hashed | Why |
|---------------|------------------|-----|
| **file** | SHA-256 of file contents | Proves exact bytes written |
| **database** | SHA-256 of canonical JSON payload BEFORE insert | Proves intent (DB may transform data) |
| **webhook** | SHA-256 of request body | Proves what was sent (response is separate) |

**Key principle:** Hash what YOU control, not what the destination does with it. For databases, you hash the payload you're sending, not what the DB stores (it may add timestamps, auto-increment IDs, etc.). This proves intent.

#### Recoverable publication lifecycle

```
__init__(config)
    │
    ▼
on_start(ctx)               ← Open connections; no publication
    │
    ▼
reserve effect              ← Durable identity, members, stream predecessor
    │
    ▼
inspect_effect()            ← Target state or NO_INSPECTION_REQUIRED
    │
    ▼
prepare_effect()            ← Exact plan persisted as PREPARED
    │
    ▼
acquire lease               ← IN_FLIGHT, generation-fenced
    │
    ▼
reconcile_effect()
    ├── NOT_APPLIED ───────► commit_effect() only with proof
    ├── APPLIED_WITH_EXACT_DESCRIPTOR ──► finalize
    └── UNKNOWN ───────────► hold this write, continue independent work
    │
    ▼
finalize                    ← Artifact + member outcomes, FINALIZED
    │
    ▼
on_complete(ctx)            ← Lifecycle completion only
    │
    ▼
close()                     ← Release resources
```

The durable sequence is `RESERVED -> PREPARED -> IN_FLIGHT -> FINALIZED`.
Every inspect, commit, and reconcile call records intent before external I/O.
After a response-lost commit or expired-lease takeover, recovery reuses the
stored plan and reconciles before it may commit. A whole-file or batch write
cannot be split. Direct writes and diversions to the same output share one
order. A held fallback delays the rows that need it. The primary continues
its other groups.

Sinks with `MemberSinkEffectCapability` reconcile and commit each member
separately. For sinks that also opt into `FreshMemberReconcileCapability`, the
coordinator calls `reconcile_fresh_member_effect()` instead of
`reconcile_member_effect()` for a member with no recorded commit attempt and no
recorded reconcile verdict. An exact result is reused. A pipeline resume
asks again after `UNKNOWN`, using ordinary reconciliation for that member
even when no commit was attempted. The
fresh method returns `NOT_APPLIED` for a single differing record to permit the
declared first write, returns `APPLIED_WITH_EXACT_DESCRIPTOR` for an exact
match, and leaves two matching records `UNKNOWN`. An answer that says nothing
about the member raises `SinkEffectTargetUnavailableError` with `answer`, the
adapter's own name for it; the next resume asks again. Once a commit
attempt is recorded, the coordinator uses ordinary member reconciliation when
a new lookup is needed, with one exception: the record proves that no attempt
was applied and no lookup contradicted the plan. For that, every commit attempt of the member must either have sent
nothing or have an HTTP error answer for every request it sent, and
`write_was_refused(statuses)` of the adapter must confirm that these answers
mean nothing was applied. The default says no. Confirm only statuses with which
the target refuses a write before it acts.

A client reports each try of a member's write with `record_member_call_timing`.
It sets `unsent` only where the failure arose before the request was handed to
a connection. The attempt is then recorded as not sent. A client that reports
nothing proves nothing: its failed write counts as possibly applied.

A verdict needs an answer. When the target could not be asked (no connection, a
timeout, no access, a busy or locked target), reconciliation raises
`SinkEffectTargetUnavailableError` with the plugin name and the cause. When the
target was reached but answered with an error that says nothing about the write
(no such table, no right to read), it adds `answer`. The
coordinator records the attempt as `response-lost`, the run ends resumable, and
the next resume asks again. `UNKNOWN` records a contradiction for this plan.
After a commit attempt, a missing file, ledger entry or Dataverse record
alone cannot settle it. Exact proof can. Power Automate can also prove safe
absence or durable rejection for the same delivery ID. A first replacing
file write proven unpublished can be planned again against changed contents.
Audit export recovery retains a recorded `UNKNOWN` and does not repeat
publication.

#### Effect identity and target authority

The deterministic effect ID, plan hash, member effect IDs, and predecessor
stream are the recovery identities. The legacy `idempotent` boolean and
`{run_id}:{token_id}:{sink_name}` key are not enough to authorize replay.

Adapters must provide target-side authority appropriate to the destination:
conditional object-store mutation, verifiable file locking/atomic replacement,
or a database target-side ledger whose unique effect claim commits with the
data mutation. A timeout is never proof that the target was not changed.

#### Resume Capability

`supports_resume` says whether the command line resumes a run that writes to
this sink. It is separate from crash recovery, which always uses the
sink-effect protocol:

```python
supports_resume: bool   # May the command line resume a run that writes to this sink?
```

The CLI uses these methods for sinks that support resume. The `needs_resume_field_resolution` property selects original-header handling.

| Method | Purpose |
|--------|---------|
| `configure_for_resume()` | Called by the command line before a resume. It must not change the write mode or the collision policy: the run's effect chain already carries the rows it delivered |
| `validate_output_target()` | Validate existing output matches configured schema (applied on resume to a sink that appends) |
| `set_resume_field_resolution(resolution_mapping)` | Set source field resolution mapping before validation |

The CLI rejects resume before execution for sinks with `supports_resume=False`. Live writes can also require original-header resolution.

#### Audit Records

- Durable stream, effect, ordered-member, and inspect/commit/reconcile attempt
  records.
- Exact plan and result descriptor hashes, without credentials.
- Artifact `publication_performed` plus evidence kind: `returned`,
  `reconciled`, `inherited`, or `virtual`.
- Disjoint, complete accepted/diverted member outcomes and terminal scheduler
  evidence.

Operational recovery is defined in the [Sink Effect Recovery
runbook](../runbooks/sink-effect-recovery.md).

---

## System Operations (Engine-Level)

The following are **engine-level operations** that coordinate token flow through the DAG. They operate on **wrapped data** (tokens, routing metadata) rather than row contents directly.

```
┌──────────────────────────────────────────────────────────────────┐
│                     DATA FLOW ARCHITECTURE                        │
├──────────────────────────────────────────────────────────────────┤
│                                                                   │
│  PLUGINS (touch row contents)                                    │
│  ────────────────────────────                                    │
│  Source ──► [row data] ──► Transform ──► [row data] ──► Sink    │
│                                    │                              │
│                                    ▼                              │
│  ROUTING DECISIONS                                                │
│  ─────────────────                                               │
│  Gate: "where does this token go?" (config-driven)               │
│                                                                   │
│  STRUCTURAL OPERATIONS (config-driven only)                      │
│  ──────────────────────────────────────────                      │
│  Fork: "copy token to parallel paths"                            │
│  Coalesce: "merge tokens from paths"                             │
│  Aggregation: "batch tokens until trigger"                       │
│                                                                   │
└──────────────────────────────────────────────────────────────────┘
```

---

### Gate (Routing Decision)

**Purpose:** Evaluate a condition on row data and decide where the token goes next.

**Key property:** Gates make routing decisions. They evaluate conditions on row data and determine token destinations.

Gates are **config-driven operations** defined in YAML. They are NOT plugins.

#### Config Expression Gates

Config expressions provide declarative routing.

**Configuration:**

```yaml
gates:
  - name: quality_check
    input: rows
    condition: "row['confidence'] >= 0.85"
    routes:
      "true": qualified         # Input connection for the next transform
      "false": review_sink
    on_error: review_sink
```

**How It Works:**

1. Engine evaluates `condition` expression against row data
2. A boolean result maps to `true` or `false`. A string supplies the route label directly.
3. Engine looks up route label in `routes` config
4. Token is routed to destination (connection, sink, `fork` or `discard`)

#### Expression Language

```python
# Simple field comparison
"row['score'] > 0.8"

# Multiple conditions
"row['status'] == 'active' and row['balance'] > 0"

# Check for a non-null value
"row.get('nullable_field') is not None"
```

#### Expression Safety

Gate conditions are evaluated using a **restricted expression parser**, NOT Python `eval()`.

**Allowed:**
- Field access: `row['field']`, `row.get('field')`
- Comparisons: `==`, `!=`, `<`, `>`, `<=`, `>=`
- Boolean operators: `and`, `or`, `not`
- Identity: `is`, `is not` (for `None` checks)
- Membership: `in`, `not in`
- Arithmetic: `+`, `-`, `*`, `/`, `//`, `%`
- Ternary: `x if condition else y`
- Literals: strings, numbers, booleans, `None`
- Collections: lists, dicts, tuples, sets (for membership checks)

**NOT Allowed:**
- Function calls except `row.get()` and the permitted built-ins `len`, `abs`, `lower`, `upper`, `strip`, `casefold`, `starts_with`, `word_count` and `decimal_within`
- Imports
- Attribute access beyond row fields
- Assignment (including `:=`)
- Lambda/comprehensions
- `await`, `yield`
- F-strings with expressions
- Starred expressions (`*x`, `**x`)
- Slice syntax

This prevents code injection. An expression like `"__import__('os').system('rm -rf /')"` will be rejected at config validation time.

#### GateResult Contract

The engine evaluates gate conditions and produces `GateResult` objects internally.

```python
from elspeth.contracts.routing import RoutingAction
from elspeth.contracts.results import GateResult

# GateResult(row, action, contract=None, input_hash=None, output_hash=None, duration_ms=None)
# Supply a SchemaContract to convert the result with to_pipeline_row().

# RoutingAction options:
RoutingAction.continue_()              # Continue to next node in pipeline
RoutingAction.route("label")           # Route to labeled destination (resolved via routes config)
RoutingAction.fork_to_paths(["path1", "path2"]) # Fork to multiple parallel paths
```

#### Gate Audit Trail

Gates record:
- Condition evaluated: expression text
- Route chosen: label + destination
- Timing: evaluation duration

---

### Fork (Token Splitting)

**Purpose:** Copy a single token to multiple parallel paths for concurrent processing.

**Key property:** Creates child tokens with same row data, different branch identities.

#### Configuration

```yaml
gates:
  - name: parallel_analysis
    input: raw_data
    condition: "True"
    routes:
      "true": fork
      "false": fork
    fork_to: [sentiment_path, entity_path, summary_path]
    on_error: discard
```

#### How It Works

1. Gate evaluates condition
2. If route is `fork`, engine creates N child tokens
3. Each child token:
   - Has same `row_id` as parent
   - Gets unique `token_id`
   - Records `parent_token_id` for lineage
   - Assigned to specific path/branch
4. Parent token marked with terminal pair `(transient, fork_parent)`
5. Child tokens flow through their respective paths

#### Token Lineage

```
Parent Token (T1)
    │ row_id: R1
    │ outcome/path: transient, fork_parent
    │
    ├──► Child Token (T2)
    │    row_id: R1
    │    parent_token_id: T1
    │    branch: sentiment_path
    │
    ├──► Child Token (T3)
    │    row_id: R1
    │    parent_token_id: T1
    │    branch: entity_path
    │
    └──► Child Token (T4)
         row_id: R1
         parent_token_id: T1
         branch: summary_path
```

#### Audit Trail

- Fork event: parent_token_id, child_token_ids, branch assignments
- Fork group ID: links all children from same fork

---

### Coalesce (Token Merging)

**Purpose:** Merge tokens from parallel paths back into a single token.

**Key property:** Waits for tokens from specified branches, combines based on policy.

> **Note:** Coalesce is fully structural — there is no plugin-level coalesce protocol. The engine uses config-driven merge strategies (union/nested/select) via the `CoalesceExecutor` in `engine/coalesce_executor.py`. Configure coalesce behavior via the `coalesce:` section in pipeline YAML.

#### Configuration

```yaml
coalesce:
  - name: merge_results
    branches: [sentiment_path, entity_path, summary_path]
    policy: require_all
    timeout_seconds: 300
    merge: union
    on_success: output
```

```yaml
coalesce:
  - name: merge_results
    # Branch names map to the output connections of their transform chains.
    branches:
      sentiment_path: sentiment_output
      entity_path: entities_output
      summary_path: summary_output
    policy: require_all
    timeout_seconds: 300
    merge: union
    on_success: output
```

> **Note:** List format is syntactic sugar. `branches: [a, b]` normalizes to `branches: {a: a, b: b}` (identity mapping — tokens skip directly to coalesce with no intermediate transforms).

#### Policies

| Policy | Behavior |
|--------|----------|
| `require_all` | Wait for ALL branches, fail if any missing after timeout |
| `quorum` | Wait for N branches (configurable threshold) |
| `best_effort` | Merge arrivals when all branches are accounted for, at timeout or on flush |
| `first` | Merge the first arrival and record late arrivals as failures |

#### Merge Strategies

| Strategy | Behavior |
|----------|----------|
| `union` | Combine all fields (`union_collision_policy` defaults to `last_wins`) |
| `nested` | Each branch output becomes nested object: `{branch_name: output}` |
| `select` | Take output from specific branch only |

#### How It Works

1. Engine tracks arriving tokens by coalesce name, fork group and branch
2. When policy is satisfied (all arrived, quorum met, timeout):
   - Creates new merged token
   - Combines row data per merge strategy
   - Child tokens marked with terminal pair `(success, coalesced)`
3. Merged token continues down pipeline

#### Token Lineage

```
Child Tokens (arriving)
    │
    ├── T2 (sentiment_path): {sentiment: "positive"}
    ├── T3 (entity_path): {entities: ["ACME", "NYC"]}
    └── T4 (summary_path): {summary: "..."}
    │
    ▼ (coalesce with union strategy)
    │
Merged Token (T5)
    row_id: R1
    parent_token_ids: [T2, T3, T4]
    row_data: {
        sentiment: "positive",
        entities: ["ACME", "NYC"],
        summary: "..."
    }
```

#### Audit Trail

- Coalesce event: input_token_ids, output_token_id, policy used
- Timing: wait duration, which branches arrived when
- Merge details: strategy used, any conflicts

---

### Aggregation (Token Batching)

**Purpose:** Collect multiple tokens until a trigger fires, then process as batch.

**Key property:** Converts N input tokens into M output tokens (often N→1 for aggregates).

**Architecture:** Aggregation is **fully structural** - the engine owns the buffer and decides when to flush. There is no plugin-level aggregation protocol. When you need batch processing:

1. Configure an aggregation node in the pipeline's `aggregations:` list
2. Name a batch-aware transform (`is_batch_aware = True`) as its `plugin`
3. Engine buffers rows and calls `transform.process(rows: list[PipelineRow], ctx)` when trigger fires

#### Configuration

```yaml
aggregations:
  - name: event_stats
    plugin: batch_stats         # must be batch-aware
    input: events               # an upstream on_success connection
    on_success: stats_out
    on_error: quarantine        # required: a sink name, or "discard"
    trigger:
      count: 100                # Fire after 100 rows
      timeout_seconds: 3600     # Or after 1 hour
      # condition: "row['batch_age_seconds'] >= 60 and row['batch_count'] >= 10"
    options:
      schema: {mode: observed}
      value_field: amount
```

`elspeth validate` refuses a batch-aware plugin under `transforms:` (it would be
handed one row where it expects a list) unless the plugin also declares
`supports_row_mode_when_batch_aware = True`.

#### Output Mode

Aggregation supports two output modes that determine how batch results are handled:

```yaml
aggregations:
  - name: event_stats
    plugin: batch_stats
    input: events
    on_success: stats_out
    on_error: quarantine
    options:
      schema: {mode: observed}
      value_field: amount
    trigger: { count: 100 }
    output_mode: transform          # default: N inputs → M outputs
    expected_output_count: 1        # optional: validate N→1 cardinality
```

| Mode | Input → Output | Token Handling | While Buffering | Use Case |
|------|----------------|----------------|-----------------|----------|
| `transform` | N → M | New tokens created | `(NULL, buffered)` | Aggregation, group-by, splitting |
| `passthrough` | N → N | Same tokens preserved | `(NULL, buffered)` | Batch enrichment |

**Outcome semantics:**

- **`transform`** (default): Batch transformation. N rows become M rows with new tokens. A successful non-empty flush records `(transient, batch_consumed)` for contributing inputs. `expand_token()` creates the outputs from a representative input. Use `expected_output_count: 1` for classic N→1 aggregation (sum, count, mean) to validate cardinality.

- **`passthrough`**: Batch enrichment. N rows become N enriched rows with the same token IDs. Buffered tokens get `(NULL, buffered)` while waiting and continue downstream on a successful flush. Transform must return `success_multi()` with exactly N rows.

  Passthrough carries only a plugin that **declares** it: a batch plugin whose
  flush emits exactly one row per buffered row sets the class attribute
  `flush_emits_one_row_per_buffered_row = True`. The default (`False`, on
  `BaseTransform`) is refused by `elspeth validate` and by the web composer
  under `output_mode: passthrough`, with the remedy "Use output_mode:
  transform". Both `batch_rank` and
  `batch_duplicate_annotator` declare `True`. A plugin that declares `True` and then returns a
  different row count, a single-row result, or `quarantined_indices` is a
  plugin bug: every buffered token is recorded as a failure with
  `BatchPassthroughShapeError` evidence, then the run aborts.

**Error handling:** All modes are atomic. If the transform returns `error` (for
example because one buffered row carries a wrongly-typed value), ALL buffered
rows fail together, and the aggregation's `on_error` decides where they go:
every buffered row, with its original values, to the named sink as
`(failure, on_error_routed)`, or `(failure, quarantined_at_source)` under
`discard`. The batch's FAILED node_state records the reason the plugin returned,
which names the field, the expected and found type and the batch row index,
never the value. A raised Tier-2 `PluginContractViolation` fails the batch the
same way; any other exception from the plugin aborts the run. At a collector
(a scope's closer, which has no `on_error`) the same returned error fails the
group. Full mechanics, resume included:
[Execution Graph — Aggregation Batch Errors](execution-graph.md#aggregation-batch-errors)
and [Collector Group Failures](execution-graph.md#collector-group-failures).

#### Trigger Types

| Trigger | Fires When |
|---------|------------|
| `count` | N tokens accumulated |
| `timeout_seconds` | Duration elapsed since batch start |
| `condition` | Row matches expression |
| `end_of_source` | Source exhausted (implicit, always checked) |

Multiple triggers can be combined (first one to fire wins).

**Not yet met in 0.8.22:** a `condition` can read `row['batch_count']` and `row['batch_age_seconds']` only, not the fields of the arriving row.

#### How It Works (Engine-Level)

1. Tokens arrive at aggregation node
2. **Engine buffers** the row internally:
   - Assigns `batch_id`
   - Records batch membership in audit trail
   - Updates trigger evaluator
   - Records `(NULL, buffered)` for both modes
3. Engine checks trigger conditions
4. When trigger fires:
   - Engine retrieves buffered rows as `list[PipelineRow]`
   - Engine calls `transform.process(rows, ctx)` with the batch
   - Batch state: `draft` → `executing` → `completed`
   - Output handling depends on `output_mode`:
     - `passthrough`: All buffered tokens continue with enriched data
     - `transform`: New tokens created via `expand_token()` continue
   - Buffer is cleared for next batch

**Important:** The engine owns the buffer, not the transform. Transforms simply receive `list[PipelineRow]` and return a result. This enables:
- Crash recovery (the scheduler journal holds the rows)
- Consistent trigger evaluation
- Clean audit trail

#### Batch Lifecycle

```
Batch B1 (draft) - Engine buffers rows
    │
    ├── Buffer T1.row_data → batch: [row1]
    ├── Buffer T2.row_data → batch: [row1, row2]
    ├── Buffer T3.row_data → batch: [row1, row2, row3]
    │
    ▼ (trigger: count >= 3)
    │
Batch B1 (executing)
    │
    ▼ Engine calls transform.process([row1, row2, row3], ctx)
    │
Batch B1 (completed)
    │
    └──► Output Token T4
         row_data: {count: 3, sum: 150, batch_size: 3, mean: 50.0}

Input tokens T1, T2, T3 → terminal pair (transient, batch_consumed)
```

#### Crash Recovery

The engine keeps buffered tokens durable in the scheduler journal (ADR-029):
- Every buffered token is a BLOCKED `token_work_items` row, written at
  buffer time
- `restore_from_journal()` rebuilds buffers from those rows after a crash;
  batch membership derives from the audit trail
- Trigger evaluators resume from the journal's `barrier_blocked_at`
  timestamps plus the checkpoint's `barrier_scalars_json` trigger latches

This means in-progress batches survive crashes and can be resumed.

#### Audit Trail

- Batch created: `batch_id`, `aggregation_node_id`, `created_at`
- Batch membership: which tokens belong to which batch (ordinal position)
- Batch state transitions: draft → executing → completed/failed
- Trigger event: which condition fired (`trigger_type`, `trigger_reason`), when
- Transform input/output hashes for the batch call

---

### Why Not Plugins?

These operations are engine-level because:

1. **They don't touch row contents** - A gate evaluates a condition but doesn't modify the row. Fork copies tokens but doesn't change data. Coalesce combines outputs but the merge strategy is config, not code.

2. **They require DAG coordination** - Fork/coalesce semantics span multiple nodes. The engine must track token lineage, manage parallel paths, handle timeouts. This is orchestration, not business logic.

3. **Config is sufficient** - All behavior is expressible via:
   - Expressions: `"row['field'] > value"`
   - Policies: `require_all`, `quorum`, `best_effort`
   - Strategies: `union`, `nested`, `select`

4. **100% our code** - These are ELSPETH internals with comprehensive testing. No user extension points, no defensive programming needed.

---

## Exception Handling Summary

| Method | On Failure |
|--------|------------|
| `__init__` | Raise immediately - misconfiguration |
| `on_start` | CODE BUG → crash |
| `on_complete` | CODE BUG → crash |
| `close` | Log error, don't raise |
| `load` (Source) | Validation failure → quarantine via `on_validation_failure`; the rest cannot be read → `SourceNotReadToEndError`; Code bug → crash |
| `process` (Transform) | Processing error → route via `on_error`; Code bug → crash |
| Sink input | Refused rows follow `on_write_failure` |

### Error Routing Summary

| Plugin Type | Config Field | Required? | On Missing Config + Error |
|-------------|--------------|-----------|---------------------------|
| **Source** | `on_validation_failure` | Yes | N/A (config validation fails) |
| **Transform** | `on_error` | Yes (transforms and aggregations) | N/A (settings validation fails) |
| **Sink** | `on_write_failure` | Yes | Settings validation fails |

---

## Determinism Declaration

Plugins declare their determinism level:

```python
from enum import StrEnum

class Determinism(StrEnum):
    DETERMINISTIC = "deterministic"          # Same input → same output, always
    SEEDED = "seeded"                        # Same input → same output given captured seed
    IO_READ = "io_read"                      # Reads from external state (files/env/time)
    IO_WRITE = "io_write"                    # Writes side effects (files/db)
    EXTERNAL_CALL = "external_call"          # Network/API calls (record request/response)
    NON_DETERMINISTIC = "non_deterministic"  # Cannot be reproduced (record outputs)
```

**Implications:**
- `DETERMINISTIC`: Safe to replay; verify can recompute and compare.
  Verify compares the status and ordered output of each deterministic step. It skips this comparison for all other determinism classes.
  **Not yet met in 0.8.22** with several workers: parts of split rows can arrive in a different order when the run is repeated.
- `SEEDED`: Capture and replay with same seed
- `IO_READ`: Capture what was read (inputs/metadata) for replay/verify
- `IO_WRITE`: Side effects; replay requires care and idempotency. An item-lease
  takeover can repeat a call after the old claimant crossed the hard stall
  budget; the engine fences the old scheduler disposition, not its external
  effect.
- `EXTERNAL_CALL`: Record request/response for replay; verify can diff
  responses. Use provider/application idempotency or reconciliation when the
  call changes external state, because takeover execution is at-least-once.
- `NON_DETERMINISTIC`: Record outputs; verify cannot recompute deterministically

---

## Engine Concerns (Not Plugin Contract)

The following are handled by the ELSPETH engine, not by plugins. They are documented here for completeness but are NOT part of the plugin contract.

### Schema Validation

The engine validates schema compatibility between connected nodes at pipeline construction time:
- Source `output_schema` → Transform `input_schema`
- Transform `output_schema` → next Transform `input_schema` or Sink `input_schema`

Plugins declare schemas; the engine enforces compatibility. Plugins do NOT validate schemas themselves.

### Retry Policy

Retry behavior is configured at the engine level, not declared by plugins:

```yaml
retry:
  max_attempts: 3
  initial_delay_seconds: 1.0
  max_delay_seconds: 60.0
  exponential_base: 2.0
```

Plugins indicate whether errors are `retryable` in their result objects. The engine decides whether and when to retry based on policy.

### Rate Limiting

External call rate limits are engine configuration:

```yaml
rate_limit:
  default_requests_per_minute: 120
  services:
    openrouter:
      limiter_wait_seconds: 10
```

Use the registry's service limiter through the audited client. Here
`openrouter` inherits the default rate and waits up to ten seconds for
capacity. The provider timeout starts separately. If the client raises
`LimiterWaitExceeded`, return a nonretryable `TransformResult.error` with
the exception's `to_transform_error_reason()` so the executor can apply
`on_error`. The refused request was never sent.

---

## Version History

| Version | Date | Changes |
|---------|------|---------|
| 1.13 | 2026-09-24 | A wrongly-typed row value at a transform is rejected by a RETURNED error, never a raise (the Contract table no longer tells transforms to "crash"; Sink unchanged); batch-aware example rejects a wrong type instead of summing it; aggregation `on_error` routes the whole failed batch; aggregation config examples brought to the `name`/`plugin`/`input`/`on_error` shape (elspeth-5887fb7928) |
| 1.12 | 2026-05-07 | Accuracy pass for current runtime contracts — documented required `SourceRow.valid(..., contract=...)`, `TransformResult` `PipelineRow`-only outputs, `SinkWriteResult` sink returns, dynamic built-in discovery, `config_model`/`source_file_hash` identity surfaces, and transform-side external Tier 3 boundaries |
| 1.11 | 2026-04-20 | Added `declared_input_fields`, `declared_output_fields`, and `can_drop_rows` transform declarations; documented `TransformResult.success_empty()` and `(success, filter_dropped)` zero-emission semantics |
| 1.10 | 2026-02-13 | RC-3 alignment — Fixed stale "(config OR plugin)" gate description to "(config-driven)" (gate plugins removed 2026-02-11). Corrected gate key property to reflect routing-only behavior (no row modification). |
| 1.9 | 2026-02-08 | Second accuracy pass — Fixed `Determinism` comment (all 6 levels, not 3), `Enum` → `StrEnum`, `list[dict]` → `list[PipelineRow]` in aggregation section, `invalid_data` → `invalid_input` error category, `RoutingAction.route()` parameter clarification, `BatchTransformProtocol` attribute precision |
| 1.8 | 2026-02-08 | Accuracy pass — Fixed `RoutingAction.fork()` → `fork_to_paths()`, documented `SanitizedDatabaseUrl`/`SanitizedWebhookUrl` for ArtifactDescriptor factories, documented `BatchTransformProtocol` as separate protocol, added the legacy adds-fields declaration later superseded by `declared_output_fields`, expanded expression language reference, fixed `ctx.run_started_at` reference, documented sink resume capability, noted `CoalesceProtocol` existence |
| 1.7 | 2026-02-05 | **CRITICAL UPDATES**: (1) `TransformResult.success()` requires `success_reason` parameter (keyword-only, crashes if missing), (2) Row type changed from `dict[str, Any]` to `PipelineRow` in Transform/Gate signatures, (3) Added `context_after` field for operational metadata, (4) Added schema-contract conversion methods on result types, (5) Enhanced `flush()` documentation with durability guarantees, (6) Updated `SourceRow` to document `contract` parameter and `to_pipeline_row()` method, (7) Fixed `load()` return type to `Iterator[SourceRow]` |
| 1.6 | 2026-01-20 | Gate documentation: config expression gates, `GateResult` contract, routing actions |
| 1.5 | 2026-01-19 | Multi-row output: `creates_tokens` attribute, `TransformResult.success_multi()`, `rows` field, aggregation `output_mode` (passthrough/transform), `BUFFERED` and `EXPANDED` outcomes |
| 1.4 | 2026-01-19 | Batch-aware transforms (`is_batch_aware`), structural aggregation (engine owns buffers), crash recovery for batches |
| 1.3 | 2026-01-17 | Source `on_validation_failure` (required), Transform `on_error` (optional), QuarantineEvent, TransformErrorEvent |
| 1.2 | 2026-01-17 | Three-tier trust model, coercion rules by plugin type, type-safe ≠ operation-safe |
| 1.1 | 2026-01-17 | Add content_hash requirements, expression safety, engine concerns |
| 1.0 | 2026-01-17 | Initial contract - Source, Transform, Sink + System Operations |
