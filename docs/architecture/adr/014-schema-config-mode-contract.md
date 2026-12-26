# ADR-014: Schema config mode contract

**Date:** 2026-04-20
**Status:** Accepted
**Deciders:** ELSPETH maintainer
**Tags:** declaration-contract, transform, schema, post-emission, batch-flush, tier-1, audit-integrity
**Supersedes:** None
**Depends on:** [ADR-010](010-declaration-trust-framework.md)
**Amended by:** Amendment 2026-12-27 below: what only the row's data breaks is routed, not Tier 1

> **Amendment 2026-12-27. Limits §"Tier classification" below; the original prose is kept for the audit trail.**
> `_output_schema_config` holds two promises in one list: the author's options (`schema.guaranteed_fields`, required
> `schema.fields`) and what the plugin says it writes (`declared_output_fields`, `created_output_fields()`,
> `carried_output_fields()`). A data error costs its row; only a fault of the plugin's code may end the run. So the
> Tier-1 classification holds for the code side:
>
> | One emission | Side |
> |---|---|
> | A missing field that the plugin says it writes, or that only the plugin's builder guarantees | code |
> | A missing field that only the options promise, and that arrived | code: the step lost it |
> | A missing field that only the options promise, and that did not arrive | data |
> | `mode: fixed`, one field more whose name comes from the data (`dynamic_created_fields`, today only `blob_csv_expand`) | data |
> | Any other field more; mode, lock, field metadata | code |
>
> One finding on the code side makes the whole emission the code's; it is never split. The data side raises
> `SchemaPromiseUnmetByRowViolation`, a `PluginContractViolation`, which the engine already routes: reason
> `missing_field` with the promised names from the options, or `contract_violation` with only the number of the fields
> that the data named.
>
> **Where.** Before a row step runs, the executor checks the author's output promises that only the arriving row can
> satisfy. This requires the concrete step to declare `declares_all_new_fields = True` and to emit at least one row on
> success. A step that learns names from data, such as `blob_csv_expand`, leaves the decision to the output check.
> For emissions, `row_side_miss` in `engine/executors/schema_config_mode.py` decides. As in ADR-013, a declaration contract
> never routes. At a step `post_emission_check` stands back for an emission that is the row's alone, and
> `verify_schema_promises_of_row` raises right after the dispatch, so a fault that any contract finds wins. A step that
> makes several rows fails its one input row and releases none. At an aggregation and a collector
> `verify_schema_promises_of_batch` runs in the shared output check, before the dispatch, because a violation there has
> already written the members' outcomes. At an aggregation it leaves the batch alone when the declaration contracts will
> end the run, and `batch_flush_check` is unchanged. The whole batch or group fails.
>
> **Known limits.** (1) A promised field that the step before guaranteed, that the step before did emit, and that is
> gone on arrival, is our fault but counts as data here: this check has no proof entry for the author's output promises.
> The step before checks its own output, so only a loss between two nodes could hide there. Closing it needs a second
> proof set from the build. (2) In a batch that is not row for row, a field that only some rows brought and that the
> step dropped counts as data, because the result does not say which rows made which (ADR-009, note of 2026-09-26).

## Context

Transforms that expose `_output_schema_config` are making a runtime declaration
about emitted schema semantics, not just a DAG-planning hint. The declaration is
expressed in real repo types:

- config surface: `SchemaConfig.mode` with values `fixed`, `flexible`, `observed`
- runtime surface: `SchemaContract.mode` with values `FIXED`, `FLEXIBLE`, `OBSERVED`
- runtime lock state: `SchemaContract.locked`

Before ADR-014, ELSPETH trusted `_output_schema_config` for downstream
propagation while several runtime output-contract builders preserved input mode
or hard-coded `OBSERVED`. That drift is audit-significant:

- a transform can declare `fixed` output semantics,
- emit a row whose contract advertises `OBSERVED`,
- and still leave the audit trail looking internally consistent unless an
  auditor manually compares config intent to emitted runtime contract shape.

That is a fabrication surface. The transform's declared schema semantics and
the contract attached to emitted rows must agree.

## Decision

Introduce `SchemaConfigModeContract`, a `DeclarationContract` adopter that
registers on:

- `post_emission_check`
- `batch_flush_check`

The contract applies exactly when `plugin._output_schema_config is not None`.
`applies_to` is intentionally O(1): a single direct attribute read. A plugin
missing `_output_schema_config` crashes rather than silently skipping runtime
validation.

### Runtime invariant

For every emitted row, compare `plugin._output_schema_config` to the emitted
`PipelineRow.contract` using the existing schema-factory mapping logic:

```python
declared_mode = output_schema_config.mode          # fixed / flexible / observed
expected_mode = map_schema_mode(declared_mode)     # FIXED / FLEXIBLE / OBSERVED
declared_locked = True
observed_mode = emitted.contract.mode.lower()
observed_locked = emitted.contract.locked
```

Raise when:

- `observed_mode != declared_mode`, or
- `observed_locked != True`, or
- declared mode is `fixed` and undeclared output fields appear.

For `fixed`, undeclared extras are computed from the union of runtime contract
fields and runtime payload keys, then compared against the set of fields
declared by `SchemaConfig.fields`, `guaranteed_fields`, and `audit_fields`.
Using the union rather than only `contract ∩ payload` fails closed on one-sided
drift: a field that appears in only one runtime witness is still a runtime
schema-semantic leak.

### Mode-specific semantics

- `fixed`: emitted contract must report `FIXED`, must be locked, and must not
  expose undeclared extras.
- `flexible`: emitted contract must report `FLEXIBLE` and must be locked;
  extras are allowed.
- `observed`: emitted contract must report `OBSERVED` and must be locked;
  field shape is discovered at runtime, but the emitted row still must carry a
  locked runtime contract once it leaves the transform.

### Why `locked` belongs in this contract

ADR-014 keeps `locked` inside the contract payload rather than splitting it into
another adopter. At the dispatcher's observation point, an emitted row contract
is no longer a mutable builder artifact; it is the runtime contract auditors
query. An unlocked contract at that point means the transform leaked an
intermediate construction state into the audit surface.

### Violation

`SchemaConfigModeViolation` subclasses `DeclarationContractViolation` and is
registered Tier 1 via `@tier_1_error`.

Payload schema:

```python
class SchemaConfigModePayload(TypedDict):
    declared_mode: Required[str]
    observed_mode: Required[str]
    declared_locked: Required[bool]
    observed_locked: Required[bool]
    undeclared_extra_fields: NotRequired[list[str]]
```

Forbidden payload keys for this contract include:

- `raw_schema_config`
- `config_dict`
- `options`
- `sample_row`

The payload is structural only: mode strings, bools, and optional field-name
lists.

## Consequences

### Positive

- `_output_schema_config` now has a runtime backstop at both transform-success
  surfaces that matter in Phase 2B.
- Runtime output-contract builders are normalized to the transform's declared
  mode before rows leave the transform, shrinking the drift surface rather than
  merely documenting it.
- `post_emission_check` and `batch_flush_check` each advance another adopter
  toward ADR-010's per-surface rule-of-three closure.

### Negative

- Test doubles that reach the live dispatcher must expose `_output_schema_config`
  honestly, because `applies_to` reads it directly.
- Mode drift that previously hid behind permissive `OBSERVED` contracts now
  fails loudly as Tier 1.

### Neutral

- ADR-014 does not introduce a new config enum. The config surface remains the
  existing `fixed` / `flexible` / `observed` triad; `locked` remains runtime
  state, not user config.

## Tier classification

Tier 1. A transform declaring one schema mode while emitting another corrupts
the contract semantics the auditor queries by. That is an audit-surface lie,
not a recoverable row-level data issue, and `on_error` routing must not absorb
it.

## Reversibility

Reversal is coordinated rollback:

1. Remove `SchemaConfigModeContract` registration and its
   `EXPECTED_CONTRACT_SITES["schema_config_mode"]` manifest entry.
2. Remove the bootstrap import from
   `engine/executors/declaration_contract_bootstrap.py`.
3. Remove `SchemaConfigModeViolation`.
4. Remove the transform-side output-contract alignment helper if the project
   elects to stop treating `_output_schema_config` as a runtime declaration.

Git history preserves the pre-ADR-014 builder behavior if an emergency restore
is needed.

## Scrubber-audit

No scrubber extension is required. Payload keys are structural only:

- `declared_mode`
- `observed_mode`
- `declared_locked`
- `observed_locked`
- `undeclared_extra_fields`

No row snapshots, arbitrary config dicts, or options payloads are recorded.

## References

- [ADR-010](010-declaration-trust-framework.md)
- `src/elspeth/engine/executors/schema_config_mode.py`
- `src/elspeth/contracts/errors.py`
- `src/elspeth/plugins/infrastructure/base.py`
- Phase 2B implementation history: commits `85dfa6608` and `56e003a0c`
