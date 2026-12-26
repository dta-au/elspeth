# ADR-017: Sink Required Fields Contract

**Status:** Accepted
**Date:** 2026-04-20
**Supersedes:** none
**Depends on:** ADR-010
**Amended:** 2026-12-23 and 2026-12-26 (a row that does not fit is refused alone; see §Consequences)

## Context

Sinks already had an inline transactional backstop
(`SinkTransactionalInvariantError`) that checks required fields at the commit
boundary. That backstop is intentionally late and exists to catch state
divergence. It does not provide the Layer 1 intent attribution ELSPETH needs
when a row arrives at a sink already missing a declared required field.

## Decision

Introduce `SinkRequiredFieldsContract` as a `boundary_check` adopter under
ADR-010.

- Violation class: `SinkRequiredFieldsViolation`
- Payload schema: `SinkRequiredFieldsPayload`
- Tier: 1 if the build proved the missing field present. Otherwise the violation
  is recorded as the reason of its row and does not end the run (§Consequences)
- Runtime observation: row payload membership (`row_data.keys()`)
- Optional context: use `row_contract` only for richer coalesce-merge
  annotation on the primary sink path
- Call posture: run per row, before the sink's input schema and before sink I/O,
  on both primary and failsink paths

### Violation

`SinkRequiredFieldsViolation` subclasses `DeclarationContractViolation`
and is registered Tier 1 via `@tier_1_error`. The registration holds for a
violation that is raised out of the sink; the sink catches the one of a row that
it refuses.

Payload schema:

```python
class SinkRequiredFieldsPayload(TypedDict):
    declared: Required[list[str]]
    runtime_observed: Required[list[str]]
    runtime_observed_count: NotRequired[int]
    runtime_observed_truncated: NotRequired[bool]
    runtime_observed_omitted_count: NotRequired[int]
    runtime_observed_omitted_hashes: NotRequired[list[str]]
    runtime_observed_omitted_hashes_truncated: NotRequired[bool]
    missing: Required[list[str]]
```

`declared` and `missing` are sorted field-name lists.

The five optional keys have no counterpart in ADR-016's payload, and the
two contracts observe different things: ADR-016 observes
`row_contract.fields ∩ row_data.keys()`, ADR-017 the row payload's own
key set (§Decision above). Measured in
`src/elspeth/engine/executors/sink_required_fields.py`, the sink payload
bounds `runtime_observed` to at most 20 names, each rendered at most 64
characters wide; `runtime_observed_count` carries the true total; the
omitted names are represented by up to 20 sixteen-character SHA-256
prefixes of the *field name*; and the two `*_truncated` flags record that
bounding occurred, so a reader never mistakes the sample for the whole
set. ADR-016 records its three lists unbounded. Neither ADR nor the
contract module records why the sink payload is bounded and the source
payload is not.

## Two-Layer Architecture

- Layer 1: `SinkRequiredFieldsViolation`
  This is the dispatcher-owned pre-write contract.
- Layer 2: `SinkTransactionalInvariantError`
  This remains the inline transactional backstop for divergence between Layer 1
  evaluation and commit.

The two signals are intentionally distinct and must not be merged.

## Consequences

- Missing sink-required fields are attributed before schema validation can mask
  them as generic plugin validation failures.
- A row that does not fit costs that row and not the run (amended 2026-12-26).
  Each row is checked once against the sink's required fields and input schema.
  If it lacks a field, or holds a null, a wrong type or an extra field that the
  schema does not allow, the sink refuses that row alone. It goes the sink's
  `on_write_failure` way, with the reason on its state at the sink, and the
  other rows are written.
- A value of a wrong type is a data error and costs its row, whoever promised the
  type: the source, a transform or nobody. The sink does check the type again.
- These are no fault of the row and end the run:
  - a required field is missing that the build proved present on every row that
    reaches the sink over a live edge. A source or transform promised it, so our
    code lost it. This is the rule of ADR-013 (amendment 2026-09-27), and
    `SinkRequiredFieldsViolation` is raised. The proof covers live edges only.
    For a row that arrives over an error edge the sink assumes no promise: a row
    that its source rejected has none, and for a row that failed at a step the
    build computes none. If such a row lacks a field, it is refused alone;
  - the sink declares a field by its header spelling, which is a wrong setting;
  - Layer 2 finds a field gone that Layer 1 saw.
- Failsinks are first-class sink boundaries and run the same Layer 1 contract.
  There a violation reaches only its own row (amended 2026-12-23): the row is
  discarded, with the violation recorded on its failsink state, and the run
  goes on. A failsink's input schema is not checked: it exists to take rows that
  did not fit.
- The Layer 2 transactional backstop remains in place for the rarer
  post-Layer-1 divergence case.

## Scrubber-audit

Payload keys are structural only:

- `declared`
- `runtime_observed`
- `runtime_observed_count`
- `runtime_observed_truncated`
- `runtime_observed_omitted_count`
- `runtime_observed_omitted_hashes`
- `runtime_observed_omitted_hashes_truncated`
- `missing`

Every value is a field-name list, a count, a bool, or a hash of a field
name. No row values, config dicts, or free-form payloads are recorded, so
no scrubber extension is required in this ADR. Forbidden payload keys for
this contract include `raw_schema_config`, `config_dict`, `options`, and
`sample_row`.
