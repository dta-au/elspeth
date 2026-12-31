"""Validated review authority survives normal set_pipeline proposal preparation.

These are pure candidate/finalization proofs. The unchanged HTTP R4 regression
separately requires the physical SDK authoring and all three durable receipts.
"""

from __future__ import annotations

import socket
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import litellm
import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import SetPipelineArgumentsModel
from elspeth.web.composer.tool_batch import (
    _finalize_complete_set_pipeline_candidate,
    _preserve_candidate_review_requirements,
)
from elspeth.web.composer.tools import build_set_pipeline_candidate
from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_SHIELD_USER_TERM
from tests.helpers.tool_calls import open_call
from tests.unit.web.composer.test_planner_authoring_aids import _custody_context, _guardrail_profile_view
from tests.unit.web.composer.test_required_control_autowire import _INLINE_CONTENT, _bare_llm_candidate, _with_authored_controls
from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _linear_args, _structured_llm_args, _trained_context


@pytest.fixture(autouse=True)
def prohibit_provider_or_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("pure candidate normalization attempted provider or network execution")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(litellm, "acompletion", forbidden)
    monkeypatch.setattr(litellm, "completion", forbidden)


def _wire_pending_tone_review(node: dict[str, Any]) -> None:
    options = node["options"]
    draft = "Use a concise factual tone."
    text = options["prompt_template"] + " "
    options["prompt_template"] = text + draft
    options["prompt_template_parts"] = [
        {"kind": "text", "text": text},
        {"kind": "interpretation_ref", "requirement_id": f"tone:{node['id']}"},
    ]
    options[INTERPRETATION_REQUIREMENTS_KEY] = [{"kind": "vague_term", "user_term": "tone", "draft": draft}]


def _pending_arguments(tmp_path: Path, container: str) -> dict[str, Any]:
    arguments = _structured_llm_args(tmp_path)
    for query in arguments["nodes"][0]["options"]["queries"]:
        query.pop("template", None)
    _wire_pending_tone_review(arguments["nodes"][0])
    source = arguments["source"]
    source["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "kind": "source_data_contract",
            "user_term": "source_data_contract",
            "draft": "The text column contains operator-supplied statements.",
        }
    ]
    if container == "sources":
        arguments["sources"] = {"statements": arguments.pop("source")}
    return arguments


def _without_reviews(arguments: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(arguments)
    blocks = list(result["nodes"])
    if "source" in result:
        blocks.append(result["source"])
    if "sources" in result:
        blocks.extend(result["sources"].values())
    for block in blocks:
        options = block["options"]
        if INTERPRETATION_REQUIREMENTS_KEY in options:
            del options[INTERPRETATION_REQUIREMENTS_KEY]
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["source", "sources"])
async def test_finalization_preserves_actual_candidate_reviews_and_other_authored_bytes(tmp_path: Path, container: str) -> None:
    arguments = _pending_arguments(tmp_path, container)
    before = deepcopy(arguments)
    state = _empty_state()
    context = _trained_context(data_dir=tmp_path)
    public = build_set_pipeline_candidate(arguments, state, context)
    assert public.acceptable is True, [(entry.error_code, entry.message) for entry in public.result.validation.errors]
    capture = open_call("set_pipeline", state, context)
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        state,
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=capture,
    )
    # The server's review rows change what is applied, never what the call is recorded as.
    authored = project_admitted_arguments(SetPipelineArgumentsModel.model_validate(before)).to_dict()
    assert capture.operation is not None and capture.operation.arguments_hash == stable_hash(authored)
    assert result.reviewed is not None
    reviewed = result.reviewed.to_wire()
    assert result.context._interpretation_requirements_are_internal is True
    assert result.context.tool_arguments_hash == composer_authority_hash(CustodySafeArguments.of_call("set_pipeline", reviewed).to_wire())
    assert arguments == before
    assert _without_reviews(reviewed) == _without_reviews(before)
    node_rows = reviewed["nodes"][0]["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert node_rows == deep_thaw(public.result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY])
    assert {row["kind"] for row in node_rows} == {"vague_term", "llm_prompt_template", "pipeline_decision"}
    (card,) = [row for row in node_rows if row["kind"] == "pipeline_decision"]
    assert card["user_term"] == PROMPT_SHIELD_USER_TERM and card["status"] == "pending"
    assert "steer the model" in card["draft"]
    source_name = "source" if container == "source" else "statements"
    source = reviewed["source"] if container == "source" else reviewed["sources"][source_name]
    assert INTERPRETATION_REQUIREMENTS_KEY not in source["options"]
    assert INTERPRETATION_REQUIREMENTS_KEY not in public.result.updated_state.sources[source_name].options
    trusted = build_set_pipeline_candidate(reviewed, state, result.context)
    assert trusted.acceptable is True, trusted.result.to_dict()
    assert trusted.result.updated_state == public.result.updated_state == result.candidate.result.updated_state
    refused = build_set_pipeline_candidate(reviewed, state, context)
    assert refused.acceptable is False
    assert {entry.error_code for entry in refused.result.validation.errors} == {"interpretation_requirements_invalid"}


@pytest.mark.asyncio
async def test_finalization_drops_a_source_review_the_accepted_candidate_cannot_carry(tmp_path: Path) -> None:
    arguments = _pending_arguments(tmp_path, "source")
    arguments["source"]["options"]["schema"] = {
        "mode": "flexible",
        "fields": ["text: str"],
        "guaranteed_fields": ["text"],
    }
    state = _empty_state()
    context = _trained_context(data_dir=tmp_path)
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        state,
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", state, context),
    )

    assert result.candidate.acceptable is True
    assert result.reviewed is not None
    assert INTERPRETATION_REQUIREMENTS_KEY not in result.reviewed.to_wire()["source"]["options"]
    assert INTERPRETATION_REQUIREMENTS_KEY not in result.candidate.result.updated_state.sources["source"].options


@pytest.mark.asyncio
async def test_finalization_preserves_an_applicable_product_written_source_review(tmp_path: Path) -> None:
    arguments = _linear_args(tmp_path)
    arguments["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "kind": "source_data_contract",
            "user_term": "source_data_contract",
            "draft": "The source fields are supplied by the operator.",
        }
    ]
    state = _empty_state()
    context = _trained_context(data_dir=tmp_path)
    public = build_set_pipeline_candidate(arguments, state, context)
    assert public.acceptable is True
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        state,
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", state, context),
    )

    assert result.candidate.acceptable is True
    assert result.reviewed is not None
    assert result.reviewed.to_wire()["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY] == deep_thaw(
        public.result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
    )


@pytest.mark.asyncio
async def test_no_review_no_control_finalization_keeps_original_arguments_and_context(tmp_path: Path) -> None:
    arguments = _linear_args(tmp_path)
    context = _trained_context(data_dir=tmp_path)
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        _empty_state(),
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", _empty_state(), context),
    )
    assert result.candidate.acceptable is True
    assert result.reviewed is None
    assert result.context is context


@pytest.mark.asyncio
async def test_public_canonical_rows_are_rejected_before_internal_handoff(tmp_path: Path) -> None:
    arguments = _pending_arguments(tmp_path, "source")
    context = _trained_context(data_dir=tmp_path)
    state = _empty_state()
    admitted = build_set_pipeline_candidate(arguments, state, context)
    assert admitted.acceptable is True
    canonical = _preserve_candidate_review_requirements(arguments, admitted.result.updated_state)
    refused = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(canonical),
        state,
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", state, context),
    )
    assert refused.candidate.acceptable is False
    assert refused.reviewed is None
    assert refused.context is context
    assert {entry.error_code for entry in refused.candidate.result.validation.errors} == {"interpretation_requirements_invalid"}


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_field", ["id", "status", "event_id"])
async def test_public_resolver_field_refusal_never_gets_internal_authority(tmp_path: Path, owned_field: str) -> None:
    arguments = _pending_arguments(tmp_path, "source")
    arguments["nodes"][0]["options"][INTERPRETATION_REQUIREMENTS_KEY][0][owned_field] = "forged"
    before = deepcopy(arguments)
    context = _trained_context(data_dir=tmp_path)
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        _empty_state(),
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", _empty_state(), context),
    )
    assert result.candidate.acceptable is False
    assert {entry.error_code for entry in result.candidate.result.validation.errors} == {"interpretation_requirements_invalid"}
    assert result.reviewed is None
    assert result.context is context
    assert arguments == before


@pytest.mark.asyncio
async def test_existing_state_review_identity_is_retained_on_recompose_finalization(tmp_path: Path) -> None:
    arguments = _pending_arguments(tmp_path, "source")
    context = _trained_context(data_dir=tmp_path)
    initial = build_set_pipeline_candidate(arguments, _empty_state(), context)
    assert initial.acceptable is True
    node = initial.result.updated_state.nodes[0]
    options = deep_thaw(node.options)
    (tone,) = [row for row in options[INTERPRETATION_REQUIREMENTS_KEY] if row["user_term"] == "tone"]
    tone["id"] = "persisted-tone-review"
    # Both the persisted state and the public recompose input refer to this
    # existing review. The provider still authors only the compact shell.
    options["prompt_template_parts"][1]["requirement_id"] = "persisted-tone-review"
    arguments["nodes"][0]["options"]["prompt_template_parts"][1]["requirement_id"] = "persisted-tone-review"
    current = replace(initial.result.updated_state, nodes=(replace(node, options=options),))
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        current,
        context,
        plugin_snapshot=context.plugin_snapshot,
        policy_catalog=context.catalog,
        admission=open_call("set_pipeline", current, context),
    )
    assert result.candidate.acceptable is True
    assert result.reviewed is not None
    reviewed = result.reviewed.to_wire()
    (retained,) = [row for row in reviewed["nodes"][0]["options"][INTERPRETATION_REQUIREMENTS_KEY] if row["user_term"] == "tone"]
    assert retained["id"] == "persisted-tone-review"
    assert retained["status"] == "pending"
    assert retained["draft"] == "Use a concise factual tone."
    assert result.candidate.result.updated_state.version == current.version + 1


@pytest.mark.asyncio
async def test_covered_candidate_keeps_authored_controls_and_canonical_reviews(tmp_path: Path) -> None:
    (tmp_path / "outputs").mkdir()
    view, snapshot = _guardrail_profile_view(tmp_path)
    arguments = _with_authored_controls(_bare_llm_candidate(), llm_id="assess_ticket")
    # The shield is authored ahead of the LLM step, so address the step by id, not position.
    _wire_pending_tone_review(next(node for node in arguments["nodes"] if node["id"] == "assess_ticket"))
    before = deepcopy(arguments)
    context = _custody_context(tmp_path, _INLINE_CONTENT, view=view, snapshot=snapshot)
    result = await _finalize_complete_set_pipeline_candidate(
        ReceivedToolArguments(arguments),
        _empty_state(),
        context,
        plugin_snapshot=snapshot,
        policy_catalog=view,
        admission=open_call("set_pipeline", _empty_state(), context),
    )
    assert result.candidate.acceptable is True, result.candidate.result.to_dict()
    assert result.reviewed is not None
    assert arguments == before
    nodes = {node["id"]: node for node in result.reviewed.to_wire()["nodes"]}
    assert set(nodes) == {"assess_ticket", "screen_prompt", "screen_response"}
    for node_id in ("screen_prompt", "screen_response"):
        original = next(node for node in before["nodes"] if node["id"] == node_id)
        assert nodes[node_id] == original
    assert {row["kind"] for row in nodes["assess_ticket"]["options"][INTERPRETATION_REQUIREMENTS_KEY]} == {
        "vague_term",
        "llm_prompt_template",
    }
    validation = view.validate_authored_state(result.candidate.result.updated_state)
    assert [finding for finding in validation.findings if finding.stage == "required_control_coverage"] == []


def test_review_copy_refuses_another_candidate_graph(tmp_path: Path) -> None:
    arguments = _pending_arguments(tmp_path, "source")
    context = _trained_context(data_dir=tmp_path)
    candidate = build_set_pipeline_candidate(arguments, _empty_state(), context)
    assert candidate.acceptable is True
    node = candidate.result.updated_state.nodes[0]
    foreign = replace(candidate.result.updated_state, nodes=(replace(node, id="foreign_node"),))
    with pytest.raises(AuditIntegrityError, match="node identities differ"):
        _preserve_candidate_review_requirements(arguments, foreign)
