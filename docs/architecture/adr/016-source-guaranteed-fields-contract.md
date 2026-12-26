# ADR-016: Source Guaranteed Fields Contract

**Status:** Accepted
**Date:** 2026-04-20
**Supersedes:** none
**Depends on:** ADR-010
**Amended:** 2026-12-26 (the source rejects an incomplete row; see the amendment)

## Context

Source plugins can advertise stable producer guarantees through schema config
and, at runtime, through `declared_guaranteed_fields`. Downstream propagation,
DAG validation, and audit interpretation all rely on those guarantees being
true. Before this ADR, ELSPETH had no dispatcher-owned runtime check that a
source row actually satisfied its declared guarantees.

## Decision

Introduce `SourceGuaranteedFieldsContract` as a `boundary_check` adopter under
ADR-010.

- Violation class: `SourceGuaranteedFieldsViolation`
- Payload schema: `SourceGuaranteedFieldsPayload`
- Tier: 1
- Runtime observation: `row_contract.fields ∩ row_data.keys()`
- Call posture: run after token creation in `RowProcessor.process_row()`, never
  on resume (resume re-drives durable scheduler work and never re-crosses the
  source boundary; the row-replay entry `process_existing_row()` this line
  originally named was deleted 2026-09-28, see the ADR-025 amendment)
- Failure recording: record a terminal `FAILED` token outcome plus a `FAILED`
  source node state before re-raising the Tier 1 exception

### Violation

`SourceGuaranteedFieldsViolation` subclasses
`DeclarationContractViolation` and is registered Tier 1 via `@tier_1_error`.

Payload schema:

```python
class SourceGuaranteedFieldsPayload(TypedDict):
    declared: Required[list[str]]
    runtime_observed: Required[list[str]]
    missing: Required[list[str]]
```

All three fields are sorted lists for canonical audit serialization.

## Rationale

- Source guarantees are producer-side contract claims, not best-effort hints.
- Payload membership alone is insufficient. If the payload contains a key that
  the emitted row contract omits, downstream contract propagation still sees a
  lie.
- Resume runs must not re-cross the source boundary. Re-validating the original
  source output on resume would mint fresh source failures for historical data.

## Consequences

- Valid source rows that violate declared guarantees now fail loudly with
  row-level attribution.
- Quarantined source rows remain on the source-validation path only; they do
  not also run the boundary contract.
- Source plugins must expose `declared_guaranteed_fields` as a runtime
  attribute derived from effective schema config after any source-local schema
  rewrites.

## Scrubber-audit

Payload keys are structural only:

- `declared`
- `runtime_observed`
- `missing`

Each carries field-name lists, not row samples, config dicts, or free-form
payloads. No scrubber extension is required in this ADR. Forbidden payload
keys for this contract include `raw_schema_config`, `config_dict`, `options`,
and `sample_row`.

## Amendment 2026-12-26: the source rejects an incomplete row

A guarantee over outside data is a promise about data that ELSPETH does not
own. Whether a row has the field is a property of that row, so its absence
costs the row and not the run. This follows the rule that only a fault in our
own code ends a run.

- **What the source does.** `admit_source_row`, which every source calls for
  every row, rejects a row that lacks a guaranteed field. The row follows
  `on_validation_failure`, with the missing field as its reason, exactly like a
  row that fails a declared schema. It fixes no field type or name for the rows
  after it. A null or empty value counts as present.
- **What a source writes itself.** Each source names the fields that its own
  code writes (`source_written_fields`). They are left out of this check. For
  `text`, `blob_rows` and `llm` these are all fields of the row; the `llm`
  source rejects an incomplete model answer earlier, when it reads the answer.
- **What the engine's check is for.** `SourceGuaranteedFieldsContract` is
  unchanged and ends the run. It now sees a missing field only if plugin code
  drops a field that it writes, skips the shared admission, or emits a row whose
  contract and data disagree.
- **Guarantees that no row can meet.** A source with a closed list of fields
  refuses, before a run, a guarantee of a field outside that list.

This replaces the first consequence above for rows of outside data. The other
decisions stand.
