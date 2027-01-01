"""Private owned-state authority contracts for lossless freeform proposals."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from enum import StrEnum
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import FrozenJsonArray, deep_thaw
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.authority_hashing import composer_authority_hash, project_composer_authority_payload
from elspeth.web.composer.pipeline_commit import PipelineDispatchAuditBinding
from elspeth.web.composer.pipeline_proposal import (
    OWNED_COMPOSITION_STATE_AUTHORITY,
    AbsentBase,
    PipelineProposal,
    _project_owned_composition_state,
    is_owned_composition_state_authority,
    owned_composition_state_authority,
    owned_composition_state_execution_arguments_from_restored,
    owned_composition_state_review_arguments,
    restore_owned_composition_state_authority,
)
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionRestoreError, CompositionState
from elspeth.web.interpretation_state import SOURCE_AUTHORING_KEY
from elspeth.web.sessions.proposal_blob_refs import proposal_blob_reference_ids
from tests.helpers.proposal_admission import admitted
from tests.helpers.tool_calls import begin_dispatch

_BLOB_A = "00000000-0000-4000-8000-00000000000a"
_BLOB_B = "00000000-0000-4000-8000-00000000000b"


def _state(*, version: int = 7, blob_ids: tuple[str, ...] = (_BLOB_A,)) -> CompositionState:
    sources = {
        f"source_{index}": {
            "plugin": "csv",
            "on_success": f"rows_{index}",
            "options": {
                "path": f"/private/blobs/session/{blob_id}_manifest.csv",
                "blob_ref": blob_id,
                "mode": "bind_source",
                SOURCE_AUTHORING_KEY: {"modality": "upload"},
                "schema": {"mode": "fixed", "fields": ["amount: float"]},
            },
            "on_validation_failure": "discard",
        }
        for index, blob_id in enumerate(blob_ids, start=1)
    }
    return CompositionState.from_dict(
        {
            "version": version,
            "sources": sources,
            "nodes": [
                {
                    "id": "prompt_shield_auto_1",
                    "node_type": "transform",
                    "plugin": "aws_bedrock_prompt_shield",
                    "input": "rows_1",
                    "on_success": "screened_rows",
                    "on_error": "discard",
                    "options": {
                        "profile": "deployment",
                        "interpretation_requirements": [
                            {
                                "id": "required_control_auto_wiring:prompt_shield_auto_1",
                                "kind": "pipeline_decision",
                                "user_term": "Required deployment control auto-wiring",
                                "status": "pending",
                                "draft": "The deployment policy requires this control.",
                                "event_id": None,
                                "accepted_value": None,
                                "accepted_artifact_hash": None,
                                "resolved_prompt_template_hash": None,
                            }
                        ],
                    },
                }
            ],
            "edges": [],
            "outputs": [
                {
                    "name": "screened_rows",
                    "plugin": "json",
                    "options": {
                        "path": "/private/outputs/session/result.jsonl",
                        "schema": {"mode": "observed"},
                        "format": "jsonl",
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
            "metadata": {"name": "Owned proposal", "description": "Exact authored content"},
        }
    )


def _proposal(authority: dict[str, Any]) -> PipelineProposal:
    return PipelineProposal.create(
        pipeline=authority,
        base=AbsentBase(),
        repair_count=0,
        skill_hash=stable_hash("composer-skill"),
    )


def _dispatch_result() -> dict[str, object]:
    return {
        "success": True,
        "validation": {
            "is_valid": True,
            "errors": [],
            "warnings": [],
            "suggestions": [],
            "semantic_contracts": [],
            "graph_repair_suggestions": [],
        },
        "affected_nodes": ["prompt_shield_auto_1", "screened_rows"],
        "version": 8,
        "pipeline_content_hash_schema": "composer.pipeline-dispatch-result.v1",
        "pipeline_content_hash": stable_hash({"state": "owned"}),
    }


def test_owned_state_authority_round_trips_exact_content_without_lifecycle_version() -> None:
    state = _state()
    authority = owned_composition_state_authority(state)

    assert is_owned_composition_state_authority(authority)
    assert authority["authority_kind"] == OWNED_COMPOSITION_STATE_AUTHORITY
    assert "version" not in authority
    restored = restore_owned_composition_state_authority(authority, version=19)
    expected = state.to_dict()
    expected["version"] = 19
    assert restored.to_dict() == expected

    execution = owned_composition_state_execution_arguments_from_restored(restored)
    assert execution["sources"] == expected["sources"]
    assert execution["outputs"][0] == {
        "sink_name": "screened_rows",
        "plugin": "json",
        "options": expected["outputs"][0]["options"],
        "on_write_failure": "discard",
    }


def test_owned_state_review_projection_withholds_blob_custody_but_keeps_control_evidence() -> None:
    authority = owned_composition_state_authority(_state(blob_ids=(_BLOB_A, _BLOB_B)))
    review = owned_composition_state_review_arguments(authority)
    review_text = canonical_json(review)

    assert _BLOB_A not in review_text
    assert _BLOB_B not in review_text
    assert "/private/blobs/" not in review_text
    assert SOURCE_AUTHORING_KEY not in review_text
    assert review["nodes"][0]["plugin"] == "aws_bedrock_prompt_shield"
    assert review["sources"]["source_1"]["options"] == {"schema": {"mode": "fixed", "fields": ["amount: float"]}}
    assert proposal_blob_reference_ids("set_pipeline", authority) == (_BLOB_A, _BLOB_B)


def test_owned_state_review_projection_does_not_mutate_serialized_options(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _state()
    authority = owned_composition_state_authority(state)
    shared_payload = state.to_dict()
    before = deepcopy(shared_payload)
    monkeypatch.setattr(CompositionState, "to_dict", lambda self: shared_payload)

    review = owned_composition_state_review_arguments(authority)

    assert "blob_ref" not in review["sources"]["source_1"]["options"]
    assert shared_payload == before


@pytest.mark.parametrize("mutation", ["extra", "missing", "wrong_kind", "bad_version"])
def test_owned_state_authority_rejects_malformed_closed_shapes(mutation: str) -> None:
    malformed = _project_owned_composition_state(_state())
    version: object = 1
    if mutation == "extra":
        malformed["version"] = 7
    elif mutation == "missing":
        del malformed["sources"]
    elif mutation == "wrong_kind":
        malformed["authority_kind"] = "owned_composition_state.v2"
    elif mutation == "bad_version":
        version = True

    with pytest.raises(AuditIntegrityError, match="owned composition-state"):
        restore_owned_composition_state_authority(malformed, version=version)  # type: ignore[arg-type]


def test_owned_state_draft_hash_binds_every_private_source_identity() -> None:
    first = _proposal(owned_composition_state_authority(_state(blob_ids=(_BLOB_A,))))
    second = _proposal(owned_composition_state_authority(_state(blob_ids=(_BLOB_B,))))

    assert first.draft_hash == "31a511570c04b5da821db712ed080df6152ebffbed2d5af73e276ce81fbaa24b"
    assert first.draft_hash != second.draft_hash


def test_owned_state_dispatch_keeps_private_binding_and_persists_only_review_projection() -> None:
    authority = owned_composition_state_authority(_state())
    audit = begin_dispatch("call-owned-state", "set_pipeline", authority, version_before=7, actor="test")
    invocation = admitted(finish_success(audit, result_payload=_dispatch_result(), version_after=8))

    private_binding = PipelineDispatchAuditBinding.from_invocation(invocation)
    assert private_binding.arguments_hash == composer_authority_hash(authority)
    assert _BLOB_A in invocation.arguments_canonical
    assert "/private/blobs/" in invocation.arguments_canonical

    _content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    persisted = envelope["invocation"]
    assert type(persisted) is dict
    persisted_text = json.dumps(persisted, sort_keys=True)
    assert _BLOB_A not in persisted_text
    assert "/private/blobs/" not in persisted_text
    assert "aws_bedrock_prompt_shield" in persisted_text

    expected_redacted = redact_tool_call_arguments(
        "set_pipeline",
        owned_composition_state_review_arguments(authority),
        telemetry=NoopRedactionTelemetry(),
    )
    expected_canonical = canonical_json(expected_redacted)
    expected_authority_canonical = canonical_json(project_composer_authority_payload(expected_redacted))
    assert persisted["arguments_canonical"] == expected_canonical
    assert persisted["arguments_hash"] == hashlib.sha256(expected_canonical.encode()).hexdigest()
    assert persisted["authority_arguments_canonical"] == expected_authority_canonical
    assert persisted["authority_arguments_hash"] == hashlib.sha256(expected_authority_canonical.encode()).hexdigest()

    persisted_binding = PipelineDispatchAuditBinding.from_persisted_envelope(envelope)
    assert persisted_binding.arguments_hash == composer_authority_hash(expected_redacted)
    assert deep_thaw(authority)["sources"]["source_1"]["options"]["blob_ref"] == _BLOB_A


def _authority_payload() -> dict[str, Any]:
    """Return a mutable owned-state authority payload for staleness probes."""
    return deepcopy(owned_composition_state_authority(_state()))


def _coalesce_node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "join_rows",
        "node_type": "coalesce",
        "plugin": None,
        "input": "screened_rows",
        "on_success": "joined_rows",
        "on_error": None,
        "options": {},
        "branches": ["left", "right"],
    }
    node.update(overrides)
    return node


@pytest.mark.parametrize(
    ("section", "mutate"),
    [
        ("node", lambda payload: payload["nodes"][0].update({"undeclared": "x"})),
        ("source", lambda payload: payload["sources"]["source_1"].update({"undeclared": "x"})),
        ("output", lambda payload: payload["outputs"][0].update({"undeclared": "x"})),
        (
            "edge",
            lambda payload: payload["edges"].append(
                {
                    "id": "e1",
                    "from_node": "source",
                    "to_node": "prompt_shield_auto_1",
                    "edge_type": "on_success",
                    "label": None,
                    "undeclared": "x",
                }
            ),
        ),
        ("metadata", lambda payload: payload["metadata"].update({"undeclared": "x"})),
    ],
)
def test_owned_state_authority_names_a_field_the_state_model_does_not_define(
    section: str,
    mutate: Any,
) -> None:
    payload = _authority_payload()
    mutate(payload)

    with pytest.raises(AuditIntegrityError, match="carries a field the composer state model does not define"):
        restore_owned_composition_state_authority(payload, version=1)


def test_owned_state_authority_reports_a_malformed_section_before_an_undeclared_field() -> None:
    """Every section's container shape is checked before any record's field names."""
    payload = _authority_payload()
    payload["sources"]["source_1"]["undeclared"] = "x"
    payload["outputs"].append("not a record")

    with pytest.raises(AuditIntegrityError, match="owned composition-state authority sections are malformed"):
        restore_owned_composition_state_authority(payload, version=1)


def test_owned_state_authority_names_a_non_text_record_key_as_an_undeclared_field() -> None:
    payload = _authority_payload()
    payload["nodes"][0][1] = "x"

    with pytest.raises(AuditIntegrityError, match="carries a field the composer state model does not define"):
        restore_owned_composition_state_authority(payload, version=1)


def test_owned_state_authority_names_an_explicit_null_encoding_of_an_absent_field() -> None:
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None

    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null"):
        restore_owned_composition_state_authority(payload, version=1)


@pytest.mark.parametrize("frozen_root", [False, True], ids=["plain", "frozen-root"])
@pytest.mark.parametrize("value", [frozenset({"z", "a"}), ("z", "a")], ids=["unordered-set", "untagged-tuple"])
def test_direct_owned_authority_never_reinterprets_unadmitted_sequences(frozen_root: bool, value: object) -> None:
    payload = _authority_payload()
    if frozen_root:
        supplied = _with_unchecked_frozen_option(payload, value)
    else:
        payload["nodes"][0]["options"]["arbitrary"] = value
        supplied = payload
    with pytest.raises(AuditIntegrityError, match="authority payload is malformed"):
        restore_owned_composition_state_authority(supplied, version=1)


def _with_unchecked_frozen_option(payload: dict[str, Any], value: object) -> MappingProxyType[str, Any]:
    frozen = _proposal(payload).pipeline
    node = frozen["nodes"][0]
    options = MappingProxyType({**node["options"], "arbitrary": value})
    nodes = FrozenJsonArray((MappingProxyType({**node, "options": options}), *frozen["nodes"][1:]))
    return MappingProxyType({**frozen, "nodes": nodes})


@pytest.mark.parametrize("plain_child", [["z", "z"], {"z": "z"}], ids=["list", "dict"])
def test_frozen_authority_refuses_mixed_plain_container_carriers(plain_child: object) -> None:
    supplied = _with_unchecked_frozen_option(_authority_payload(), plain_child)
    with pytest.raises(AuditIntegrityError, match="authority payload is malformed"):
        restore_owned_composition_state_authority(supplied, version=1)


@pytest.mark.parametrize("nominal_key", [False, True], ids=["kind", "key"])
def test_owned_authority_header_requires_exact_text(nominal_key: bool) -> None:
    class Header(StrEnum):
        KEY = "authority_kind"
        KIND = "owned_composition_state.v1"

    payload = _authority_payload()
    if nominal_key:
        kind = payload.pop("authority_kind")
        payload[Header.KEY] = kind
        diagnosis = "authority fields are malformed"
    else:
        payload["authority_kind"] = Header.KIND
        diagnosis = "authority kind is malformed"
    with pytest.raises(AuditIntegrityError, match=diagnosis):
        restore_owned_composition_state_authority(payload, version=1)


def test_tagged_frozen_authority_keeps_nested_array_order_and_duplicates() -> None:
    payload = _authority_payload()
    options = {"z": ["z", "a", "z", {"numbers": [1, 1.0]}], "a": {}}
    payload["nodes"][0]["options"] = options
    proposal = _proposal(payload)
    assert type(proposal.pipeline) is MappingProxyType

    restored = restore_owned_composition_state_authority(proposal.pipeline, version=1)

    assert json.dumps(restored.to_dict()["nodes"][0]["options"]) == json.dumps(options)


@pytest.mark.parametrize(("node", "first"), [({"node_type": "gate", "branches": None}, "id"), ({"branches": ["z", "a"]}, "node_type")])
def test_owned_state_authority_wraps_the_first_malformed_node_lookup(node: dict[str, Any], first: str) -> None:
    payload = _authority_payload()
    payload["nodes"] = [{**node, "fork_to": 17}]

    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as raised:
        restore_owned_composition_state_authority(payload, version=1)
    assert type(raised.value.__cause__) is CompositionRestoreError
    assert type(raised.value.__cause__.__cause__) is KeyError
    assert raised.value.__cause__.__cause__.args == (first,)


def test_malformed_metadata_keeps_ordinary_and_strict_reader_errors() -> None:
    raw = dict(_state().to_dict())
    authority = _authority_payload()
    del raw["metadata"]["description"]
    del authority["metadata"]["description"]

    with pytest.raises(CompositionRestoreError) as ordinary:
        CompositionState.from_dict(raw)
    assert type(ordinary.value.__cause__) is KeyError
    assert ordinary.value.__cause__.args == ("description",)

    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as strict:
        restore_owned_composition_state_authority(authority, version=1)
    assert type(strict.value.__cause__) is CompositionRestoreError
    assert type(strict.value.__cause__.__cause__) is KeyError
    assert strict.value.__cause__.__cause__.args == ("description",)


def test_owned_source_authority_wraps_the_first_missing_required_field() -> None:
    payload = _authority_payload()
    source = payload["sources"]["source_1"]
    del source["plugin"], source["on_validation_failure"]
    source["description"] = None

    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as error:
        restore_owned_composition_state_authority(payload, version=1)
    assert type(error.value.__cause__) is CompositionRestoreError
    assert type(error.value.__cause__.__cause__) is KeyError
    assert error.value.__cause__.__cause__.args == ("plugin",)


def test_owned_source_authority_distinguishes_required_nulls_from_absent_description() -> None:
    payload = _authority_payload()
    source = payload["sources"]["source_1"]
    valid_source = dict(source)
    source.update(plugin=None, on_success=False, options=None, on_validation_failure=3)

    with pytest.raises(AuditIntegrityError, match="authority payload is malformed") as malformed:
        restore_owned_composition_state_authority(payload, version=1)
    assert str(malformed.value.__cause__) == "source.plugin must be text"

    payload["sources"]["source_1"] = {**valid_source, "description": None}
    with pytest.raises(
        AuditIntegrityError, match=r"^owned composition-state authority encodes an absent optional field as an explicit null$"
    ):
        _proposal(payload)


@pytest.mark.parametrize(
    "node",
    [
        pytest.param(_coalesce_node(), id="coalesce_without_merge_or_policy"),
        pytest.param(
            _coalesce_node(id="union_rows", node_type="row_union", merge="union", policy="require_all"),
            id="row_union_with_list_branches",
        ),
    ],
)
def test_owned_state_authority_names_normalisation_drift_for_a_pre_normalisation_payload(node: dict[str, Any]) -> None:
    payload = _authority_payload()
    payload["nodes"].append(node)

    with pytest.raises(
        AuditIntegrityError,
        match="does not round-trip under the current composer state normalisation",
    ):
        restore_owned_composition_state_authority(payload, version=1)


@pytest.mark.parametrize(
    "branches",
    [pytest.param([1, 2], id="int_branch_aliases"), pytest.param([], id="empty_branch_list")],
)
def test_owned_state_authority_still_rejects_non_authored_row_union_branch_shapes(branches: list[Any]) -> None:
    payload = _authority_payload()
    payload["nodes"].append(_coalesce_node(id="union_rows", node_type="row_union", branches=branches))

    with pytest.raises(AuditIntegrityError, match="owned composition-state"):
        restore_owned_composition_state_authority(payload, version=1)


def test_owned_authority_reports_stale_coalesce_even_with_written_out_nulls() -> None:
    payload = _authority_payload()
    coalesce = _coalesce_node(merge=None, policy=None)
    payload["nodes"].append(coalesce)

    for _ in range(2):
        with pytest.raises(AuditIntegrityError, match="does not round-trip under the current composer state normalisation"):
            restore_owned_composition_state_authority(payload, version=1)
        coalesce.pop("policy", None)
        coalesce.pop("merge", None)


def test_owned_authority_reports_stale_node_after_a_removable_null_on_another_node() -> None:
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None
    payload["nodes"].append(_coalesce_node(id="union_rows", node_type="row_union", merge="union", policy="require_all"))
    with pytest.raises(AuditIntegrityError, match="does not round-trip under the current composer state normalisation"):
        restore_owned_composition_state_authority(payload, version=1)


def test_owned_authority_reports_null_when_omission_alone_is_the_remedy() -> None:
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None
    payload["outputs"][0]["description"] = None

    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null") as refusal:
        restore_owned_composition_state_authority(payload, version=1)
    assert str(refusal.value.__cause__) == "node.condition must be omitted when absent"
    del payload["nodes"][0]["condition"], payload["outputs"][0]["description"]
    assert owned_composition_state_authority(restore_owned_composition_state_authority(payload, version=1)) == payload


def test_owned_authority_reports_a_malformed_required_field_after_an_optional_null() -> None:
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None
    payload["outputs"][0]["plugin"] = None

    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as refusal:
        restore_owned_composition_state_authority(payload, version=1)
    assert str(refusal.value.__cause__) == "output.plugin must be text"


@pytest.mark.parametrize(
    ("section", "record", "field", "cause"),
    [
        pytest.param("sources", "source_2", "plugin", "source.plugin must be text", id="last-source"),
        pytest.param("nodes", 0, "input", "node.input must be text", id="first-node"),
        pytest.param("nodes", 1, "input", "node.input must be text", id="last-node"),
        pytest.param("outputs", 0, "plugin", "output.plugin must be text", id="first-output"),
        pytest.param("outputs", 1, "plugin", "output.plugin must be text", id="last-output"),
    ],
)
def test_owned_authority_checks_every_record_after_an_optional_null(section: str, record: str | int, field: str, cause: str) -> None:
    payload = deepcopy(owned_composition_state_authority(_state(blob_ids=(_BLOB_A, _BLOB_B))))
    payload["nodes"].append({**deepcopy(payload["nodes"][0]), "id": "second_node"})
    payload["outputs"].append({**deepcopy(payload["outputs"][0]), "name": "second_output"})
    payload["sources"]["source_1"]["description"] = None
    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null"):
        restore_owned_composition_state_authority(payload, version=1)

    payload[section][record][field] = None
    with pytest.raises(AuditIntegrityError, match=r"^owned composition-state authority payload is malformed$") as refusal:
        restore_owned_composition_state_authority(payload, version=1)
    assert str(refusal.value.__cause__) == cause


def test_owned_state_authority_rejects_a_source_name_that_is_not_an_exact_string() -> None:
    payload = _authority_payload()
    payload["sources"][1] = payload["sources"].pop("source_1")

    with pytest.raises(AuditIntegrityError, match="owned composition-state authority sections are malformed"):
        restore_owned_composition_state_authority(payload, version=1)


def test_create_still_round_trips_an_owned_state_authority_before_sealing() -> None:
    """``create`` seals without ``__post_init__``, so it must run the owned-state
    restore itself: a payload that does not round-trip is refused on the
    create path, not only on direct construction or reload."""
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None

    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null"):
        _proposal(payload)


def test_create_and_direct_construction_agree_on_an_owned_state_authority() -> None:
    proposal = _proposal(_authority_payload())

    reverified = PipelineProposal(
        pipeline=proposal.pipeline,
        draft_hash=proposal.draft_hash,
        base=proposal.base,
        repair_count=proposal.repair_count,
        skill_hash=proposal.skill_hash,
    )

    assert reverified == proposal


# Byte values produced by the pre-fix-14 implementation (HEAD ed2b92c0, which
# restored the authority twice per review projection) for ``_state(blob_ids=...)``.
_HEAD_PROJECTION_DIGESTS = {
    (_BLOB_A,): (
        "f8887c0ce33cae431419d0cd3d5c181a365a149e1997727764392c21d863fbf7",
        "96b07def68399fc56e1fae781243ca8fe7452637ac7f581587141d60e00cb779",
    ),
    (_BLOB_A, _BLOB_B): (
        "5078baf4886ff045ef20db1e6ab9110c75708a02b8f906f330a3de50fc2dbab7",
        "0abf2c539e061aa0be2a15c108dad6afe82bcddd6935f3eb5e15c229dabc1cd3",
    ),
}


@pytest.mark.parametrize("blob_ids", list(_HEAD_PROJECTION_DIGESTS), ids=["one-source", "two-sources"])
def test_owned_state_projections_keep_their_pre_fix14_bytes(blob_ids: tuple[str, ...]) -> None:
    authority = owned_composition_state_authority(_state(blob_ids=blob_ids))
    restored = restore_owned_composition_state_authority(authority, version=1)
    review_digest, execution_digest = _HEAD_PROJECTION_DIGESTS[blob_ids]

    assert hashlib.sha256(canonical_json(owned_composition_state_review_arguments(authority)).encode()).hexdigest() == review_digest
    assert (
        hashlib.sha256(canonical_json(owned_composition_state_execution_arguments_from_restored(restored)).encode()).hexdigest()
        == execution_digest
    )


def test_owned_state_review_projection_restores_the_authority_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review projection verifies the authority once and projects from that state.

    Negative control: the pre-fix-14 implementation restored it twice per call;
    the counter below wraps the module global that both of those calls resolved.
    """
    import elspeth.web.composer.pipeline_proposal as pipeline_proposal

    authority = owned_composition_state_authority(_state(blob_ids=(_BLOB_A, _BLOB_B)))
    restores: list[int] = []
    real_restore = pipeline_proposal.restore_owned_composition_state_authority

    def counting_restore(payload: Any, *, version: int) -> CompositionState:
        restores.append(version)
        return real_restore(payload, version=version)

    monkeypatch.setattr(pipeline_proposal, "restore_owned_composition_state_authority", counting_restore)

    pipeline_proposal.owned_composition_state_review_arguments(authority)
    assert restores == [1]


def test_owned_state_review_projection_still_refuses_an_authority_that_does_not_round_trip() -> None:
    payload = _authority_payload()
    payload["nodes"][0]["condition"] = None

    with pytest.raises(AuditIntegrityError, match="encodes an absent optional field as an explicit null"):
        owned_composition_state_review_arguments(payload)


def _owned_dispatch() -> tuple[Any, Any]:
    from elspeth.web.composer import pipeline_commit

    authority = owned_composition_state_authority(_state(blob_ids=(_BLOB_A, _BLOB_B)))
    audit = begin_dispatch("call-owned-state", "set_pipeline", authority, version_before=7, actor="test")
    payload = _dispatch_result()
    del payload["pipeline_content_hash_schema"], payload["pipeline_content_hash"]
    invocation = admitted(finish_success(audit, result_payload=payload, version_after=8))
    return audit, pipeline_commit._bind_executor_content_hash(invocation, executor_content_hash=stable_hash({"state": "owned"}))


def _count_canonical_rereads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from elspeth.web.composer import pipeline_commit

    reads: list[str] = []
    real = pipeline_commit._validate_exact_canonical_json

    def counting(payload: str) -> Any:
        reads.append(payload)
        return real(payload)

    monkeypatch.setattr(pipeline_commit, "_validate_exact_canonical_json", counting)
    return reads


def test_commit_binds_its_own_dispatch_without_rereading_the_text_it_produced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the authority projection is re-read (the reversibility check needs it).

    Negative control: the full ``from_invocation`` re-reads all three canonical
    texts (arguments, authority, result), which is what the commit did before fix 14.
    """
    from elspeth.web.composer import pipeline_commit

    audit, invocation = _owned_dispatch()
    reads = _count_canonical_rereads(monkeypatch)

    full = PipelineDispatchAuditBinding.from_invocation(invocation)
    assert reads == [invocation.arguments_canonical, invocation.authority_arguments_canonical, invocation.result_canonical]
    reads.clear()

    own = pipeline_commit._dispatch_binding_for_own_invocation(invocation, audit=audit)
    assert reads == [audit.authority_arguments_canonical]
    assert own == full
    assert own.arguments_hash == composer_authority_hash(owned_composition_state_authority(_state(blob_ids=(_BLOB_A, _BLOB_B))))


def test_commit_binding_falls_back_to_full_verification_for_text_it_did_not_produce(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from elspeth.web.composer import pipeline_commit

    audit, invocation = _owned_dispatch()
    # Equal value, different object: not provably the string this dispatch produced.
    copied = replace(invocation, arguments_canonical="".join(list(invocation.arguments_canonical)))
    assert copied.arguments_canonical == invocation.arguments_canonical
    assert copied.arguments_canonical is not audit.arguments_canonical
    reads = _count_canonical_rereads(monkeypatch)

    assert pipeline_commit._dispatch_binding_for_own_invocation(copied, audit=audit) == PipelineDispatchAuditBinding.from_invocation(
        invocation
    )
    assert len(reads) == 6


def test_commit_binding_still_refuses_an_irreversible_authority_projection() -> None:
    from dataclasses import replace

    from elspeth.web.composer import pipeline_commit

    audit, _invocation = _owned_dispatch()
    foreign = canonical_json(project_composer_authority_payload({"sources": {}, "nodes": [], "edges": [], "outputs": []}))
    forged_audit = replace(
        audit,
        authority_arguments_canonical=foreign,
        authority_arguments_hash=hashlib.sha256(foreign.encode()).hexdigest(),
    )
    payload = _dispatch_result()
    del payload["pipeline_content_hash_schema"], payload["pipeline_content_hash"]
    invocation = pipeline_commit._bind_executor_content_hash(
        finish_success(forged_audit, result_payload=payload, version_after=8),
        executor_content_hash=stable_hash({"state": "owned"}),
    )

    with pytest.raises(AuditIntegrityError, match="authority projection differs from generic arguments"):
        pipeline_commit._dispatch_binding_for_own_invocation(invocation, audit=forged_audit)
    with pytest.raises(AuditIntegrityError, match="authority projection differs from generic arguments"):
        PipelineDispatchAuditBinding.from_invocation(invocation)
