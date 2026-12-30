"""Trust-tier regressions for the execution-validation refactor surface."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from elspeth_lints.rules.trust_tier.tier_model.rule import scan_file_with_observations

# Discovered from the package directory rather than hand-listed so a future
# `_validation_*.py` sibling cannot be extracted with zero trust-tier pin
# coverage and no test failure. The count floor guards the glob itself.
_KNOWN_PRODUCTION_FILE_COUNT = 8


def _production_files(execution_root: Path) -> list[str]:
    discovered = sorted(path.name for path in execution_root.glob("_validation_*.py"))
    discovered.append("validation.py")
    assert len(discovered) >= _KNOWN_PRODUCTION_FILE_COUNT, "validation package glob found fewer modules than the split created"
    return discovered


# These R5s are policy-wrong, adjudication-ready nominal checks over owned
# concrete classes: one admits the real scoped-resolver implementation instead
# of a runtime Protocol impostor; the other two discriminate owned closed
# result/exception unions. The `_reframe_settings_missing_parts` R1/R5 trio
# ran ACTIVE at base under three judge-signed allowlist entries whose
# rationales explicitly ruled the decorator mechanism inapplicable; the move
# to `_validation_diagnostics.py` staled those path-keyed signatures, so the
# findings run active here as re-adjudication candidates for the release-end
# signing ceremony. No filename/name exemption may hide any check.
_ADJUDICATION_CANDIDATES = {
    "_validation_authoring.py": ["R5:_secret_ref_exists", "R5:review_interpretations"],
    # The two R1 `.get()` reads on pydantic ErrorDetails were converted to
    # the visible membership-then-subscript form (tier-remediation
    # 2026-08-31); only the R5 shape probes remain as candidates.
    "_validation_diagnostics.py": [
        "R5:_reframe_settings_missing_parts",
        "R5:_infer_component_type_from_plugin_error",
    ],
    # A missing or non-ready blob, and stored bytes that are absent or no
    # longer hash to their blob record (BlobContentMissingError /
    # BlobIntegrityError), are converted to a field-scoped blob_inline_refs
    # refusal; re-raising would bypass that user-facing validation result
    # (it surfaced as a bare HTTP 500). R6 does not recognize the accumulated
    # violations.
    "_validation_materialization.py": ["R6:materialize_validation_yaml"] * 4,
    # Only OutputConfigError carries the configured output name in the
    # PluginConfigError family. Only InvalidDatabaseURL supplies a reason
    # enum in the constructor error union. Both checks use owned classes.
    # Graph validation distinguishes BlockingControlSharedOutputError by its owned class.
    "_validation_runtime.py": ["R5:validate_runtime_plugins", "R5:validate_runtime_plugins", "R5:validate_graph_structure"],
    # Same closed-union discrimination as review_interpretations, at the
    # compiled-id identity seam (elspeth-ba01834a57): the strict materializer
    # returns CompositionState | InterpretationReviewPending, both owned types.
    # The second check in _validate_pipeline_impl asks whether the resolver is
    # the owned one that records each secret access; any other is refused.
    "validation.py": ["R5:_identity_state_for_compiled_ids", "R5:_validate_pipeline_impl", "R5:_validate_pipeline_impl"],
}

_EXPECTED_SUPPRESSION_OBSERVATIONS = {
    "_validation_authoring.py": Counter(
        {
            "R1:lower_plugin_policy": 1,
            "R5:lower_plugin_policy": 1,
            # One of the two R1 `.get()` reads left with the chroma_sink
            # absent-path skip (`output.options.get("mode")`) in 0.8.18.
            "R1:validate_path_policy": 1,
            "R5:validate_path_policy": 1,
            "R5:validate_web_network_policy": 3,
            "R5:validate_web_resource_policy": 1,
            "R5:_collect_secret_refs": 2,
        }
    ),
    "_validation_diagnostics.py": Counter(
        {
            "R1:_find_identity_node_advisories": 3,
            "R5:_find_identity_node_advisories": 4,
            "R1:_find_static_llm_prompt_advisories": 2,
            "R5:_find_static_llm_prompt_advisories": 1,
        }
    ),
}


def _suppression_key(message: str, symbol_context: tuple[str, ...]) -> str:
    marker = "@trust_boundary suppressed "
    assert message.startswith(marker)
    original_rule = message.removeprefix(marker).split(maxsplit=1)[0]
    return f"{original_rule}:{':'.join(symbol_context)}"


def test_touched_validation_files_have_only_explicit_adjudication_candidates() -> None:
    repository_root = Path(__file__).resolve().parents[4]
    source_root = repository_root / "src" / "elspeth"
    execution_root = source_root / "web" / "execution"

    findings_by_file: dict[str, list[str]] = {}
    suppressions_by_file: dict[str, Counter[str]] = {}
    for filename in _production_files(execution_root):
        findings, suppressed = scan_file_with_observations(execution_root / filename, source_root)
        if findings:
            findings_by_file[filename] = [f"{finding.rule_id}:{':'.join(finding.symbol_context)}" for finding in findings]
        if suppressed:
            suppressions_by_file[filename] = Counter(_suppression_key(finding.message, finding.symbol_context) for finding in suppressed)

    assert findings_by_file == _ADJUDICATION_CANDIDATES
    assert suppressions_by_file == _EXPECTED_SUPPRESSION_OBSERVATIONS


def test_completion_gate_parser_needs_no_shape_suppressions() -> None:
    repository_root = Path(__file__).resolve().parents[4]
    source_root = repository_root / "src" / "elspeth"
    findings, suppressed = scan_file_with_observations(
        source_root / "web" / "execution" / "completion_gates.py",
        source_root,
    )

    # Persisted envelopes admit only the closed dict/MappingProxyType
    # representations produced by JSON decoding and owned record freezing.
    # The former arbitrary-Mapping R5 probes no longer need adjudication.
    # Only the new resolver's two nominal checks over owned decision classes
    # remain active adjudication candidates, as required by ADR-032. Pin them
    # explicitly so a new parser shape probe still fails this regression.
    assert [f"{finding.rule_id}:{':'.join(finding.symbol_context)}" for finding in findings] == [
        "R5:resolve_completion_gate_facts",
        "R5:resolve_completion_gate_facts",
    ]
    assert suppressed == []
