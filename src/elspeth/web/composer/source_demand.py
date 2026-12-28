"""Demand backtrace for the source data-contract ask flow (elspeth-da68332faf).

Layer: L3 web application.

A graph requires certain fields from a source to exist at all. For a source
whose data cannot be preflight-checked (uploaded file, path-bound, external
fetch, continuous feed — anything without a ``source_authoring``-bound blob)
the guarantee cannot come from content: it is a forward-looking PROMISE the
user makes, surfaced as the ``source_data_contract`` interpretation card and
enforced per row by the source, which rejects a row without a promised field
(ADR-016).

This module computes the card's field set — the MINIMAL set of fields the
pipeline genuinely requires from one source — by DELTA-RUNNING the Stage-1
validator's own edge-contract accounting (``CompositionState.validate()``,
whose ``EdgeContract`` rows are one check per producer->consumer PAIR — the
real upstream walked past forwarding nodes, not one row per graph edge —
produced by the composer twin of the ``core/dag/guarantees.py`` propagation
walk). The demand is DERIVED, never restated: a field is demanded exactly
when it is missing on some pair today AND stamping it into this source's
``schema.guaranteed_fields`` makes that pair's miss go away through the
transparent-node walk. By construction the
set can never contain a field no downstream consumer requires, and never
contains a field an intermediate node already guarantees or that this
source's guarantee cannot reach.

The helpers here are pure state math. The requirement-row-aware wrapper that
strips a previously acknowledged field set before recomputing lives in
``elspeth.web.interpretation_state`` (which owns the requirement-row
vocabulary); keeping this module free of requirement parsing avoids an
import cycle.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from elspeth.contracts.blobs import BlobContentMissingError
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sources.csv_source import CSVSourceConfig
from elspeth.plugins.sources.field_normalization import resolve_field_names
from elspeth.web.composer.source_inspection import inspect_csv_source_content
from elspeth.web.composer.state import SOURCE_AUTHORING_KEY, CompositionState, SourceSpec, ValidationSummary

# Stable user-facing label for the data-contract review row. The card's
# user-visible title ("Data contract") lives in the frontend renderer.
SOURCE_DATA_CONTRACT_USER_TERM: Final[str] = "source_data_contract"

# Wire/audit shape version for the canonical card draft JSON. Version 2
# re-binds acknowledgement authority after the user-facing consequence was
# corrected from quarantine-and-continue to ADR-016's fail-closed behaviour.
# Version 3 re-binds it again: a row without a promised field is rejected, and
# the run goes on with the other rows.
SOURCE_DATA_CONTRACT_DRAFT_VERSION: Final[int] = 3

# Stable semantic identity included in the acknowledgement artifact domain.
# A future consequence change must choose a new token and draft version: field
# equality alone cannot carry user authority across materially different
# consequences.
SOURCE_DATA_CONTRACT_ENFORCEMENT_SEMANTICS: Final[str] = "payload_presence_incomplete_row_rejected"

_SOURCE_DATA_CONTRACT_DRAFT_KEYS: Final[frozenset[str]] = frozenset(
    {"contract_version", "kind", "demanded_fields", "sample_header", "missing_from_sample"}
)

# Bounded read for the ILLUSTRATIVE sample header: the sample is evidence
# shown on the card, never the thing being ratified, so the read is
# best-effort and abstains (None) on any anomaly.
_SAMPLE_HEADER_READ_BYTES: Final[int] = 65536
_SAMPLE_HEADER_MAX_COLUMNS: Final[int] = 512
_SAMPLE_HEADER_MAX_CELL_CHARS: Final[int] = 512

# Every source-demand hypothesis copies the complete missing-field set into
# every card-eligible source.  Keep that Cartesian product bounded before any
# such copy is materialized.  The runtime admits at most 50 sources, so this
# permits (for example) 20 missing fields across a maximal fan-in while
# bounding one hypothesis to 1,000 retained field references.  States above
# the bound remain invalid under the ordinary edge-contract validation; they
# must be repaired with explicit schemas instead of asking the review system
# to construct an unbounded proof.
MAX_SOURCE_DEMAND_HYPOTHESIS_FIELD_REFERENCES: Final[int] = 1_000


class SourceDemandAnalysisLimitError(ValueError):
    """The source-demand proof would exceed its fixed materialization bound."""


def source_data_contract_artifact_hash(fields: Iterable[str]) -> str:
    """Canonical artifact hash binding current semantics and demand fields.

    Mirrors ``accepted_artifact_hash`` binding content for invented_source:
    the acknowledgement attests this contract kind, draft version,
    consequence, and exact field set. A consequence/version or
    demand-set change after acknowledgement therefore re-opens the card. The
    sample header is deliberately NOT part of the domain — it is illustrative
    evidence, and a re-uploaded sample must not drift an otherwise identical
    accepted promise.
    """
    return stable_hash(
        {
            "review_kind": SOURCE_DATA_CONTRACT_USER_TERM,
            "contract_version": SOURCE_DATA_CONTRACT_DRAFT_VERSION,
            "enforcement_semantics": SOURCE_DATA_CONTRACT_ENFORCEMENT_SEMANTICS,
            "demanded_fields": sorted(set(fields)),
        }
    )


@observation_boundary(
    tier=3,
    source="composer/LLM-authored source options mapping (Tier-3) whose schema block shape is unproven",
    source_param="options",
    suppresses=("R5",),
    invariant="returns a stamped copy or None to abstain; every malformed-shape branch abstains, never raises",
)
def stamp_source_options_with_guarantees(
    options: Mapping[str, Any],
    guaranteed_fields: Iterable[str],
) -> Mapping[str, Any] | None:
    """Merge ``guaranteed_fields`` into the options' schema block, or abstain.

    ``None`` means the source cannot honestly carry the stamp: an explicit
    ``schema.fields`` declaration or a non-observed mode is the author's own
    complete claim and this flow never rewrites it; a malformed schema block
    belongs to validation, not to this stamp. Unlike the bind-time
    auto-declare (``tools/sources.py``), an EXISTING ``guaranteed_fields``
    list is unioned rather than abstained over — the ask flow's stamp is an
    explicit user answer widening the source's promise, and re-acknowledging
    a re-opened card must be able to extend a previous acknowledgement.
    """
    schema_key = "schema" if "schema" in options else ("schema_config" if "schema_config" in options else "schema")
    raw_schema = options[schema_key] if schema_key in options else None
    if raw_schema is None:
        schema: dict[str, Any] = {"mode": "observed"}
    elif isinstance(raw_schema, Mapping):
        schema = dict(raw_schema)
    else:
        return None
    if "fields" in schema and schema["fields"]:
        return None
    if "mode" not in schema:
        schema["mode"] = "observed"
    if schema["mode"] != "observed":
        return None
    existing = schema["guaranteed_fields"] if "guaranteed_fields" in schema else ()
    if existing is None:
        existing = ()
    if not isinstance(existing, (list, tuple)) or not all(isinstance(field, str) for field in existing):
        return None
    merged = sorted({*existing, *guaranteed_fields})
    schema["guaranteed_fields"] = merged
    return {**options, schema_key: schema}


@observation_boundary(
    tier=3,
    source="composer/LLM-authored source options mapping (Tier-3) whose schema block shape is unproven",
    source_param="options",
    suppresses=("R5",),
    invariant="returns a stripped copy, or the input unchanged for any malformed shape — the demand walk "
    "abstains on malformed schema blocks, so passing them through never widens a claim",
)
def _source_options_without_guaranteed_fields(
    options: Mapping[str, Any],
    fields: frozenset[str],
) -> Mapping[str, Any]:
    """Return options with ``fields`` removed from ``schema.guaranteed_fields``.

    Used to recompute demand as if a previous acknowledgement had not been
    stamped, so a demand-set change is measured against the graph, not
    against the stamp the previous answer produced. An empty remainder stays
    as an explicit empty list: ``SchemaConfig`` distinguishes that
    participating vote from an absent-key abstention, which is material at a
    fan-in. Malformed shapes are returned unchanged — the demand walk abstains
    on them anyway.
    """
    if not fields:
        return options
    schema_key = "schema" if "schema" in options else ("schema_config" if "schema_config" in options else None)
    if schema_key is None:
        return options
    raw_schema = options[schema_key]
    if not isinstance(raw_schema, Mapping) or "guaranteed_fields" not in raw_schema:
        return options
    existing = raw_schema["guaranteed_fields"]
    if not isinstance(existing, (list, tuple)):
        return options
    remaining = [field for field in existing if not (isinstance(field, str) and field in fields)]
    schema = dict(raw_schema)
    schema["guaranteed_fields"] = remaining
    return {**options, schema_key: schema}


def _unsatisfied_edge_misses(state: CompositionState) -> dict[tuple[str, str], frozenset[str]]:
    """Missing required fields per producer->consumer PAIR, from Stage-1's own ledger.

    Keyed on the ledger's own ``(from_id, to_id)`` — one entry per pair
    Stage 1 checked and found UNSATISFIED, not one per graph edge. An
    absent key conflates two states the ledger does not separate: the pair
    was checked and satisfied, or it was never checked at all (the consumer
    requires nothing, or the producer abstains under ADR-007). Callers that
    read absence as "no misses" are reading the first meaning only.
    """
    return {
        (contract.from_id, contract.to_id): frozenset(contract.missing_fields)
        for contract in state.validate().edge_contracts
        if not contract.satisfied
    }


def _eligible_source_stamp_size(source: SourceSpec) -> int | None:
    """Return the existing stamp size without copying its field collection."""
    options = source.options
    schema_key = "schema" if "schema" in options else ("schema_config" if "schema_config" in options else None)
    if schema_key is None:
        return 0
    raw_schema = options[schema_key]
    if not isinstance(raw_schema, Mapping):
        return None
    if "fields" in raw_schema and raw_schema["fields"]:
        return None
    mode = raw_schema["mode"] if "mode" in raw_schema else "observed"
    if mode != "observed":
        return None
    existing = raw_schema["guaranteed_fields"] if "guaranteed_fields" in raw_schema else ()
    if existing is None:
        return 0
    if not isinstance(existing, (list, tuple)):
        return None
    if len(existing) > MAX_SOURCE_DEMAND_HYPOTHESIS_FIELD_REFERENCES:
        raise SourceDemandAnalysisLimitError("source data-contract demand analysis exceeds the bounded hypothesis-work limit")
    if not all(isinstance(field, str) for field in existing):
        return None
    return len(existing)


def _eligible_sources(state: CompositionState) -> dict[str, tuple[SourceSpec, int]]:
    """Return sources that can carry a review-backed guarantee stamp.

    The predicate mirrors the stamp authority's supported schema spellings
    and abstention rules without materializing the attacker-amplified
    source-by-field product.
    """
    eligible: dict[str, tuple[SourceSpec, int]] = {}
    for name, candidate in state.sources.items():
        if SOURCE_AUTHORING_KEY in candidate.options:
            continue
        existing_count = _eligible_source_stamp_size(candidate)
        if existing_count is not None:
            eligible[name] = candidate, existing_count
    return eligible


def _check_hypothesis_work_bound(*, existing_field_counts: Iterable[int], missing_field_count: int) -> None:
    projected_field_references = sum(existing_count + missing_field_count for existing_count in existing_field_counts)
    if projected_field_references > MAX_SOURCE_DEMAND_HYPOTHESIS_FIELD_REFERENCES:
        raise SourceDemandAnalysisLimitError("source data-contract demand analysis exceeds the bounded hypothesis-work limit")


SOURCE_DEMAND_LIMIT_MESSAGE: Final = (
    f"Source review exceeds {MAX_SOURCE_DEMAND_HYPOTHESIS_FIELD_REFERENCES} field references across observed sources. "
    "Declare explicit source schemas with fixed or flexible fields, then retry this edit."
)


def source_demand_refusal(state: CompositionState, validation: ValidationSummary) -> str | None:
    """Check the candidate's existing ledger before publishing a graph or storing its files."""
    if not state.sources:
        return None
    try:
        eligible = _eligible_sources(state)
        if not eligible:
            return None
        missing = {field for edge in validation.edge_contracts if not edge.satisfied for field in edge.missing_fields}
        if missing:
            _check_hypothesis_work_bound(existing_field_counts=(size for _, size in eligible.values()), missing_field_count=len(missing))
    except SourceDemandAnalysisLimitError:
        return SOURCE_DEMAND_LIMIT_MESSAGE
    return None


def backtraced_source_demand(
    state: CompositionState,
    source_name: str,
    *,
    disregard_fields: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Minimal field set the pipeline genuinely requires from ``source_name``.

    Delta derivation (see module docstring), generalized for fan-in (ruling
    on elspeth-da68332faf: queue/row_union fan-in is an AND over N
    INDEPENDENT per-source promises — every row comes from exactly one arm,
    so a requirement must be promised by EVERY feeding source, each for its
    own rows; the engine already intersects arms in
    ``walk_effective_guarantee_vote``):

    * baseline = the state with ``disregard_fields`` stripped from THIS
      source's guarantee (other sources keep their current guarantees);
    * H_all = every card-eligible source stamped with every baseline-missing
      field;
    * H_not_S = the same, except this source keeps its baseline options.

    A field is demanded of this source exactly when some edge misses it at
    baseline, the miss CLEARS under H_all (sufficiency: the eligible
    sources' promises, together, are what satisfies it through the
    transparent walk), and does NOT clear on that edge under H_not_S
    (necessity: this source's own promise is required — a source that does
    not feed the edge contributes nothing and is never asked). With a single
    eligible source this reduces exactly to the original solo-stamp delta:
    H_all is the solo stamp and H_not_S is the baseline.

    Fields the pipeline does not require never enter the baseline misses;
    fields an intermediate node guarantees are not missing; an INELIGIBLE
    source on an intersection path (explicit ``schema.fields``,
    non-observed mode, composer-authored content) is never stamped, so a
    miss behind it never clears and no card demands it — the shape stays
    fail-closed at validation with the ordinary edge-contract advice.

    Returns ``()`` when there is no demand or when this source cannot carry
    a guarantee stamp at all — a card that acknowledgement could not
    resolve must never be staged.
    """
    source = state.sources[source_name] if source_name in state.sources else None
    if source is None or SOURCE_AUTHORING_KEY in source.options:
        return ()
    baseline_options = _source_options_without_guaranteed_fields(source.options, disregard_fields)
    baseline_source = replace(source, options=baseline_options)
    if _eligible_source_stamp_size(baseline_source) is None:
        return ()
    baseline_state = _state_with_source_options(state, source_name, source, baseline_options)
    baseline_misses = _unsatisfied_edge_misses(baseline_state)
    if not baseline_misses:
        return ()
    all_missing = frozenset().union(*baseline_misses.values())

    # Card-eligible sources, judged on the BASELINE state (so this source's
    # eligibility reflects its stripped options).  Establish eligibility
    # with empty stamps first, then reject an oversized Cartesian hypothesis
    # before copying all_missing into any source.
    eligible_by_name = _eligible_sources(baseline_state)
    if source_name not in eligible_by_name:
        return ()
    _check_hypothesis_work_bound(
        existing_field_counts=(existing_count for _source, existing_count in eligible_by_name.values()),
        missing_field_count=len(all_missing),
    )

    sorted_missing = sorted(all_missing)
    stamped_by_name: dict[str, Mapping[str, Any]] = {}
    for name, (candidate, _existing_count) in eligible_by_name.items():
        stamped = stamp_source_options_with_guarantees(candidate.options, sorted_missing)
        if stamped is None:  # pragma: no cover - eligibility and stamping share one pure authority
            raise AuditIntegrityError("source guarantee-stamp eligibility changed within one demand analysis")
        stamped_by_name[name] = stamped

    h_all_misses = _unsatisfied_edge_misses(_state_with_stamped_sources(baseline_state, stamped_by_name))
    if len(stamped_by_name) == 1:
        # Single eligible source: H_not_S IS the baseline — skip the third
        # validation run and keep the original solo-delta cost.
        h_not_s_misses = baseline_misses
    else:
        without_s = {name: options for name, options in stamped_by_name.items() if name != source_name}
        h_not_s_misses = _unsatisfied_edge_misses(_state_with_stamped_sources(baseline_state, without_s))

    demand: set[str] = set()
    for edge, missing in baseline_misses.items():
        cleared_by_all = missing - (h_all_misses[edge] if edge in h_all_misses else frozenset())
        still_missing_without_s = h_not_s_misses[edge] if edge in h_not_s_misses else frozenset()
        demand |= cleared_by_all & still_missing_without_s
    return tuple(sorted(demand))


def _state_with_stamped_sources(
    state: CompositionState,
    stamped_by_name: Mapping[str, Mapping[str, Any]],
) -> CompositionState:
    if not stamped_by_name:
        return state
    sources = dict(state.sources)
    for name, options in stamped_by_name.items():
        sources[name] = replace(sources[name], options=options)
    return replace(state, sources=sources)


def _state_with_source_options(
    state: CompositionState,
    source_name: str,
    source: SourceSpec,
    options: Mapping[str, Any],
) -> CompositionState:
    if options is source.options:
        return state
    sources = dict(state.sources)
    sources[source_name] = replace(source, options=options)
    return replace(state, sources=sources)


@observation_boundary(
    tier=3,
    source="source options ('path'/'file', 'delimiter', 'encoding') persisted on composer state, and the "
    "bytes of the operator-uploaded file those options point at",
    source_param="source",
    suppresses=("R1", "R5"),
    invariant="returns a bounded header tuple or None to abstain; every unreadable/undecodable/over-limit "
    "branch abstains, never raises — the sample is illustrative card evidence, not a guarantee input",
)
def sample_header_for_source(source: SourceSpec) -> tuple[str, ...] | None:
    """Best-effort ILLUSTRATIVE sample header for a bound csv source.

    The card shows the sample beside the demanded fields and warns on any
    demanded field the sample does not show ("your data doesn't appear to
    have this — fix the data or change the pipeline"). The sample is never
    ratified and never feeds the guarantee stamp, so this read abstains on
    any anomaly rather than raising: a non-csv plugin, an unreadable or
    undecodable file, an over-limit row.
    """
    if source.plugin != "csv":
        return None
    options = source.options
    path_value = options.get("path") if "path" in options else options.get("file") if "file" in options else None
    if not isinstance(path_value, str) or not path_value:
        return None
    # Import locally: the blob service reaches this module through the YAML
    # generator and the interpretation state.
    from elspeth.web.blobs.service import open_source_content

    try:
        with open_source_content(Path(path_value)) as handle:
            raw = handle.read(_SAMPLE_HEADER_READ_BYTES + 1)
    except (OSError, BlobContentMissingError, AuditIntegrityError):
        return None
    try:
        # Source prevalidation consumes blob-binding metadata. Import locally
        # to avoid the interpretation-state demand helpers' initialization cycle.
        from elspeth.web.composer.tools._common import _source_options_for_prevalidation

        prepared = deep_thaw(_source_options_for_prevalidation(options))
        prepared["path"] = path_value
        if "schema" not in prepared and "schema_config" not in prepared:
            prepared["schema"] = {"mode": "observed"}
        prepared["on_validation_failure"] = source.on_validation_failure
        config = CSVSourceConfig.from_dict(prepared)
        facts = inspect_csv_source_content(
            content=raw,
            filename=Path(path_value).name,
            mime_type="text/csv",
            delimiter=config.delimiter,
            skip_rows=config.skip_rows,
            columns=tuple(config.columns) if config.columns is not None else None,
            encoding=config.encoding,
            total_size_bytes=len(raw),
        )
        if facts.runtime_headers is None:
            return None
        if len(facts.runtime_headers) > _SAMPLE_HEADER_MAX_COLUMNS or any(
            len(cell) > _SAMPLE_HEADER_MAX_CELL_CHARS for cell in facts.observed_headers or ()
        ):
            return None
        resolution = resolve_field_names(raw_headers=None, columns=list(facts.runtime_headers), field_mapping=config.field_mapping)
        return resolution.final_headers
    except (PluginConfigError, ValueError):
        return None


def build_source_data_contract_draft(
    demanded_fields: Iterable[str],
    sample_header: tuple[str, ...] | None,
) -> str:
    """Render the canonical, server-computed card draft.

    Deterministic compact JSON (sorted keys) so draft equality checks at the
    tool boundary and the writer boundary compare the same bytes. The
    commitment wording — "whatever I feed this pipeline will carry these
    columns" — and the consequence of a row that breaks it (the source rejects
    that row) are frontend card copy, not draft payload: the draft carries the
    FACTS (demanded fields, sample evidence, per-field sample misses), the
    renderer carries the prose.
    """
    demanded = sorted(set(demanded_fields))
    missing_from_sample = sorted(set(demanded) - set(sample_header)) if sample_header is not None else []
    payload = {
        "contract_version": SOURCE_DATA_CONTRACT_DRAFT_VERSION,
        "kind": SOURCE_DATA_CONTRACT_USER_TERM,
        "demanded_fields": demanded,
        "sample_header": list(sample_header) if sample_header is not None else None,
        "missing_from_sample": missing_from_sample,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


@trust_boundary(
    tier=3,
    source="the persisted source_data_contract card text (a pending interpretation event's llm_draft / "
    "accepted_value) read back from sessions.db storage as untyped JSON; server-authored by "
    "build_source_data_contract_draft at write time, but a stored row carries no type guarantee",
    source_param="value",
    suppresses=("R5",),
    invariant="raises AuditIntegrityError on every malformed card: not valid JSON, not an object with exactly "
    "the canonical keys, an unsupported contract_version or kind, a demanded_fields / sample_header / "
    "missing_from_sample that is not a string list, or sample evidence inconsistent with the demand set; "
    "never filters, coerces, defaults or otherwise repairs a field — corrupt owned evidence crashes",
    test_ref="tests/unit/web/composer/test_source_demand.py::test_parse_source_data_contract_rejects_corrupt_persisted_card",
    test_fingerprint="adf970a8ba05b157ddf617431eba68724ecb08807b02c7b5490ae346b6ecb330",
)
def parse_source_data_contract_accepted_fields(value: str) -> tuple[str, ...]:
    """Read the current server-authored card, raising on corrupt persisted evidence.

    Absence of a review is represented by the caller's optional requirement,
    never by malformed card bytes. A card that exists must satisfy the exact
    current format produced by ``build_source_data_contract_draft``; nothing
    here repairs evidence, because the validated tuple is rehashed by
    ``source_data_contract_fields_for_demand_recompute`` and stamped into the
    source's guaranteed fields, so a silently narrowed set would weaken a
    guarantee the user acknowledged.
    """
    try:
        payload = json.loads(value)
    except (TypeError, ValueError) as exc:
        raise AuditIntegrityError("source data contract draft is not valid JSON", damaged_session_state=True) from exc
    if not isinstance(payload, dict):
        raise AuditIntegrityError("source data contract draft must be a JSON object", damaged_session_state=True)
    if frozenset(payload) != _SOURCE_DATA_CONTRACT_DRAFT_KEYS:
        raise AuditIntegrityError("source data contract draft has invalid keys", damaged_session_state=True)
    raw_version = payload["contract_version"]
    if type(raw_version) is not int or raw_version != SOURCE_DATA_CONTRACT_DRAFT_VERSION:
        raise AuditIntegrityError("source data contract draft has unsupported version", damaged_session_state=True)
    if payload["kind"] != SOURCE_DATA_CONTRACT_USER_TERM:
        raise AuditIntegrityError("source data contract draft has invalid kind", damaged_session_state=True)
    demanded = payload["demanded_fields"]
    if not isinstance(demanded, list) or not all(isinstance(field, str) for field in demanded):
        raise AuditIntegrityError("source data contract demanded_fields must be a string list", damaged_session_state=True)
    if not demanded or demanded != sorted(set(demanded)):
        raise AuditIntegrityError("source data contract demanded_fields must be nonempty, sorted and unique", damaged_session_state=True)
    sample_header = payload["sample_header"]
    if sample_header is not None and (not isinstance(sample_header, list) or not all(isinstance(field, str) for field in sample_header)):
        raise AuditIntegrityError("source data contract sample_header must be a string list or null", damaged_session_state=True)
    missing_from_sample = payload["missing_from_sample"]
    if not isinstance(missing_from_sample, list) or not all(isinstance(field, str) for field in missing_from_sample):
        raise AuditIntegrityError("source data contract missing_from_sample must be a string list", damaged_session_state=True)
    expected_missing = [] if sample_header is None else sorted(set(demanded) - set(sample_header))
    if missing_from_sample != expected_missing:
        raise AuditIntegrityError("source data contract sample evidence is inconsistent", damaged_session_state=True)
    return tuple(demanded)


def source_data_contract_fields_for_demand_recompute(
    value: str,
    artifact_hash: str | None,
) -> tuple[str, ...]:
    """Read acknowledged fields only from an intact current artifact/hash pair."""
    fields = parse_source_data_contract_accepted_fields(value)
    if artifact_hash != source_data_contract_artifact_hash(fields):
        raise AuditIntegrityError("source data contract acknowledged artifact hash is inconsistent", damaged_session_state=True)
    return fields
