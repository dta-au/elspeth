"""Review custody for the ref-wiring composer tools.

``wire_blob_inline_ref`` and ``wire_secret_ref`` rewrite a component's options
in place. Two defects lived there:

* an LLM-authored blob could be wired as an ``llm`` node's prompt surface or
  model, where the review enumerators read only strings, so planner-written
  prompt text reached execution with no prompt/model review (finding #1);
* neither tool ran ``reconcile_authoritative_reviews``, so a resolved review
  whose artifact the wire rewrote stayed ``resolved`` while its anchor no
  longer matched, and Execute failed with a bare drift ``ValueError``
  (findings #27, #42 and the wire_secret_ref critic brief).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Literal, cast
from uuid import UUID

import pytest

from elspeth.contracts.enums import CreationModality
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem
from elspeth.web.composer.interpretation_surfacing import _backend_surface_args_for_site
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.composer.tools import ToolResult
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewPending,
    materialize_state_for_execution,
    model_choice_artifact_hash,
    pending_execution_interpretation_sites,
    pipeline_decision_artifact_hash,
    prompt_review_anchor_hash_from_options,
)
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule
from elspeth.web.sessions.models import blobs_table
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.unit.web.composer import test_blob_inline_tools as blob_tools

# Reuse the session/blob fixture the blob-tool suite already owns.
blob_env = blob_tools.blob_env

_MODEL = "openai/gpt-4o"


def _blob_id(result: ToolResult) -> str:
    assert isinstance(result.data, Mapping)
    blob_id = result.data["blob_id"]
    assert isinstance(blob_id, str)
    return blob_id


def _resolved(requirement_id: str, kind: str, user_term: str, *, artifact_hash: str, draft: str) -> dict[str, Any]:
    evidence_field = "accepted_artifact_hash" if kind == "pipeline_decision" else "resolved_prompt_template_hash"
    requirement: dict[str, Any] = {
        "id": requirement_id,
        "kind": kind,
        "user_term": user_term,
        "status": "resolved",
        "draft": draft,
        "event_id": f"evt-{requirement_id}",
        "accepted_value": draft,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }
    requirement[evidence_field] = artifact_hash
    return requirement


def _with_node_options(state: CompositionState, node_id: str, options: dict[str, Any]) -> CompositionState:
    return replace(state, nodes=tuple(replace(node, options=options) if node.id == node_id else node for node in state.nodes))


def _multi_query_options() -> dict[str, Any]:
    return {
        "provider": "openrouter",
        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
        "model": _MODEL,
        "prompt_template": "Base {{ row.x }}",
        "system_prompt": "You are careful.",
        "queries": {"q": {"input_fields": {"x": "x"}, "template": "Q {{ row.x }}"}},
        "required_input_fields": [],
        "schema": {"mode": "observed"},
    }


def _reviewed_multi_query_state() -> CompositionState:
    options = _multi_query_options()
    anchor = prompt_review_anchor_hash_from_options(options)
    assert anchor is not None
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _resolved(
            "llm_prompt_template:classify",
            "llm_prompt_template",
            "llm_prompt_template:classify",
            artifact_hash=anchor,
            draft="surface",
        ),
        _resolved(
            "llm_model_choice:classify",
            "llm_model_choice",
            "llm_model_choice:classify",
            artifact_hash=model_choice_artifact_hash(_MODEL),
            draft=_MODEL,
        ),
    ]
    return _with_node_options(blob_tools._inline_ref_state(), "classify", options)


def _wire_blob(blob_env: dict[str, Any], state: CompositionState, field_path: str, blob_id: str) -> ToolResult:
    return blob_tools.execute_tool(
        "wire_blob_inline_ref",
        {"field_path": field_path, "blob_id": blob_id},
        state,
        blob_tools._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
    )


def _requirement_status(state: CompositionState, node_id: str, kind: str) -> str:
    node = next(node for node in state.nodes if node.id == node_id)
    rows = deep_thaw(node.options)[INTERPRETATION_REQUIREMENTS_KEY]
    status = next(row["status"] for row in rows if row["kind"] == kind)
    assert isinstance(status, str)
    return status


# ── (A) scalar prompt files bind with review; unsupported positions refuse ──


# Every option path the shared guard names: the three prompt/model roots, a
# query's template, and a whole ``queries.<name>`` or ``queries`` value that
# would carry one. Dropping any arm of the guard turns its row red.
_LLM_AUTHORED_MODALITIES = tuple(modality for modality in CreationModality if modality.requires_llm_provenance())
_PROMPT_FILE_FIELDS = ("prompt_template", "system_prompt", "queries.q.template")
_UNSUPPORTED_FILE_FIELDS = ("model", "queries.q", "queries")


def _llm_authored_blob_id(blob_env: dict[str, Any], modality: CreationModality) -> str:
    blob = blob_tools._create_blob(blob_env, content="Planner-written prompt {{ row.x }}", llm_authored=True)
    assert blob.success is True
    blob_id = _blob_id(blob)
    with blob_env["engine"].begin() as conn:
        conn.execute(blobs_table.update().where(blobs_table.c.id == blob_id).values(creation_modality=modality.value))
    return blob_id


@pytest.mark.parametrize("modality", _LLM_AUTHORED_MODALITIES, ids=lambda modality: modality.value)
@pytest.mark.parametrize("field", _UNSUPPORTED_FILE_FIELDS)
def test_llm_authored_blob_is_refused_into_llm_prompt_surface_and_model(
    blob_env: dict[str, Any], field: str, modality: CreationModality
) -> None:
    blob_id = _llm_authored_blob_id(blob_env, modality)
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", _multi_query_options())

    result = _wire_blob(blob_env, state, f"node:classify.options.{field}", blob_id)

    assert result.success is False
    assert result.updated_state is state
    message = result.validation.errors[0].message
    assert "File-backed LLM prompts bind only" in message
    assert "Planner-written prompt" not in message


@pytest.mark.parametrize("field", _PROMPT_FILE_FIELDS)
def test_user_uploaded_blob_is_accepted_into_every_llm_prompt_surface_and_model(blob_env: dict[str, Any], field: str) -> None:
    """Each supported scalar stages a prompt review even for a user file."""
    blob = blob_tools._create_blob(blob_env, content="Uploaded prompt {{ row.x }}")
    assert blob.success is True
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", _multi_query_options())

    result = _wire_blob(blob_env, state, f"node:classify.options.{field}", _blob_id(blob))

    assert result.success is True, [error.message for error in result.validation.errors]
    assert _requirement_status(result.updated_state, "classify", "llm_prompt_template") == "pending"


@pytest.mark.parametrize("modality", _LLM_AUTHORED_MODALITIES, ids=lambda modality: modality.value)
@pytest.mark.parametrize("field", _PROMPT_FILE_FIELDS)
def test_agent_file_wire_stages_prompt_review(blob_env: dict[str, Any], field: str, modality: CreationModality) -> None:
    blob_id = _llm_authored_blob_id(blob_env, modality)
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", _multi_query_options())
    result = _wire_blob(blob_env, state, f"node:classify.options.{field}", blob_id)
    assert result.success is True, [error.message for error in result.validation.errors]
    assert _requirement_status(result.updated_state, "classify", "llm_prompt_template") == "pending"
    assert isinstance(materialize_state_for_execution(result.updated_state), InterpretationReviewPending)


def test_agent_file_manual_patch_stages_prompt_review(blob_env: dict[str, Any]) -> None:
    blob_id = _llm_authored_blob_id(blob_env, CreationModality.LLM_GENERATED)
    record = blob_env["authority"].mutate(blob_env["operation"], lambda transaction: transaction.blobs.read_blob(blob_id=UUID(blob_id)))
    marker = {"blob_ref": blob_id, "mode": "inline_content", "sha256": record.content_hash}
    options = _multi_query_options()
    options["max_capacity_retry_seconds"] = 1
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", options)
    result = blob_tools.execute_tool(
        "patch_node_options",
        {"node_id": "classify", "patch": {"prompt_template": marker}},
        state,
        blob_tools._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
    )
    assert result.success is True, [error.message for error in result.validation.errors]
    assert _requirement_status(result.updated_state, "classify", "llm_prompt_template") == "pending"


def test_llm_authored_blob_refusal_leaves_non_prompt_llm_options_wireable(blob_env: dict[str, Any]) -> None:
    """The guard is scoped to prompt/model review domains, not the whole node."""
    blob = blob_tools._create_blob(blob_env, content="q_input", llm_authored=True)
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", _multi_query_options())

    result = _wire_blob(blob_env, state, "node:classify.options.queries.q.input_fields.x", _blob_id(blob))

    assert result.success is True


def test_user_uploaded_blob_into_system_prompt_is_still_accepted(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="You are an uploaded system prompt.")
    assert blob.success is True
    state = blob_tools._inline_ref_state()

    result = _wire_blob(blob_env, state, "node:classify.options.system_prompt", _blob_id(blob))

    assert result.success is True
    marker = deep_thaw(result.updated_state.nodes[0].options)["system_prompt"]
    assert marker["blob_ref"] == _blob_id(blob)
    assert marker["mode"] == "inline_content"


def test_non_utf8_file_cannot_bind_to_llm_prompt(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="Prompt text")
    assert blob.success
    result = blob_tools.execute_tool(
        "wire_blob_inline_ref",
        {"field_path": "node:classify.options.prompt_template", "blob_id": _blob_id(blob), "encoding": "utf-16"},
        blob_tools._inline_ref_state(),
        blob_tools._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
    )
    assert result.success is False
    assert result.validation.errors[0].error_code == "inline_blob_field_path_invalid"


# ── (B) the wire reconciles authoritative reviews ───────────────────────────


def test_resolved_multi_query_surface_review_reopens_after_user_blob_wire(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="Uploaded query template {{ row.x }}")
    state = _reviewed_multi_query_state()
    assert pending_execution_interpretation_sites(state) == ()

    result = _wire_blob(blob_env, state, "node:classify.options.queries.q.template", _blob_id(blob))

    assert result.success is True
    wired = result.updated_state
    assert _requirement_status(wired, "classify", "llm_prompt_template") == "pending"
    assert _requirement_status(wired, "classify", "llm_model_choice") == "resolved"
    assert _requirement_status(wired, "classify", "pipeline_decision") == "pending"
    assert [(site.component_id, site.kind.value, site.user_term) for site in pending_execution_interpretation_sites(wired)] == [
        ("classify", "llm_prompt_template", "llm_prompt_template:classify"),
        ("classify", "pipeline_decision", "prompt_injection_shield_recommendation"),
    ]
    assert isinstance(materialize_state_for_execution(wired), InterpretationReviewPending)


def test_repoint_to_identical_file_bytes_reopens_prompt_card(blob_env: dict[str, Any]) -> None:
    first = blob_tools._create_blob(blob_env, content="Same reviewed text")
    second = blob_tools._create_blob(blob_env, content="Same reviewed text")
    assert first.success and second.success
    first_wired = _wire_blob(
        blob_env,
        _reviewed_multi_query_state(),
        "node:classify.options.queries.q.template",
        _blob_id(first),
    )
    assert first_wired.success
    options = deep_thaw(first_wired.updated_state.nodes[0].options)
    anchor = prompt_review_anchor_hash_from_options(options)
    assert anchor is not None
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _resolved(
            "llm_prompt_template:classify",
            "llm_prompt_template",
            "llm_prompt_template:classify",
            artifact_hash=anchor,
            draft="reviewed file",
        ),
        _resolved(
            "llm_model_choice:classify",
            "llm_model_choice",
            "llm_model_choice:classify",
            artifact_hash=model_choice_artifact_hash(options["model"]),
            draft=options["model"],
        ),
    ]
    reviewed = _with_node_options(first_wired.updated_state, "classify", options)
    assert pending_execution_interpretation_sites(reviewed) == ()
    repointed = _wire_blob(blob_env, reviewed, "node:classify.options.queries.q.template", _blob_id(second))
    assert repointed.success
    assert _requirement_status(repointed.updated_state, "classify", "llm_prompt_template") == "pending"


def test_wiring_over_reviewed_single_prompt_keeps_a_surfaceable_card(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="New file prompt {{ row.x }}")
    options = _multi_query_options()
    del options["queries"]
    anchor = prompt_review_anchor_hash_from_options(options)
    assert anchor is not None
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _resolved(
            "llm_prompt_template:classify",
            "llm_prompt_template",
            "llm_prompt_template:classify",
            artifact_hash=anchor,
            draft="old prompt",
        )
    ]
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", options)
    result = _wire_blob(blob_env, state, "node:classify.options.prompt_template", _blob_id(blob))
    assert result.success is True
    sites = [site for site in pending_execution_interpretation_sites(result.updated_state) if site.kind.value == "llm_prompt_template"]
    assert len(sites) == 1
    surfaced = _backend_surface_args_for_site(result.updated_state, sites[0])
    assert surfaced is not None
    assert surfaced[0] == "classify"


def test_explicit_model_review_is_surfaceable_with_file_prompt(blob_env: dict[str, Any]) -> None:
    blob = blob_tools._create_blob(blob_env, content="File prompt {{ row.x }}")
    options = _multi_query_options()
    del options["queries"]
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "id": "llm_model_choice:classify",
            "kind": "llm_model_choice",
            "user_term": "llm_model_choice:classify",
            "status": "pending",
            "draft": _MODEL,
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
    ]
    state = _with_node_options(blob_tools._inline_ref_state(), "classify", options)
    result = _wire_blob(blob_env, state, "node:classify.options.prompt_template", _blob_id(blob))
    assert result.success is True
    model_sites = [site for site in pending_execution_interpretation_sites(result.updated_state) if site.kind.value == "llm_model_choice"]
    assert len(model_sites) == 1
    assert _backend_surface_args_for_site(result.updated_state, model_sites[0]) == ("classify", "llm_model_choice:classify", _MODEL)


@pytest.mark.parametrize("field", ["abuse_contact", "scraping_reason"])
def test_web_scrape_http_identity_review_refuses_blob_wire_at_the_tool(blob_env: dict[str, Any], field: str) -> None:
    blob = blob_tools._create_blob(blob_env, content="ops@example.org")
    scrape = NodeSpec(
        id="scrape",
        node_type="transform",
        plugin="web_scrape",
        input="rows",
        on_success="scraped",
        on_error="discard",
        options={
            "url_field": "url",
            "content_field": "content",
            "http": {"abuse_contact": "ops@example.com", "scraping_reason": "research", "allowed_hosts": "public_only"},
        },
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    base = replace(blob_tools._inline_ref_state(), nodes=(scrape,))
    identity_hash = pipeline_decision_artifact_hash(scrape, base, user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)
    options = dict(deep_thaw(scrape.options))
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _resolved(
            "web_scrape_http_identity:scrape",
            "pipeline_decision",
            WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
            artifact_hash=identity_hash,
            draft="identity",
        )
    ]
    state = _with_node_options(base, "scrape", options)
    assert pending_execution_interpretation_sites(state) == ()

    result = _wire_blob(blob_env, state, f"node:scrape.options.http.{field}", _blob_id(blob))

    assert result.success is False
    assert result.updated_state is state
    error = result.validation.errors[0]
    assert error.error_code == "review_reconciliation_failed"
    assert f"http.{field}" in error.message


# ── wire_secret_ref reconciles too ──────────────────────────────────────────


class _AvailableSecretService:
    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        del user_id
        return []

    def has_ref(self, user_id: str, name: str) -> bool:
        del user_id, name
        return True

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        del user_id, name
        return None


def _secret_context() -> ToolContext:
    policy = SecretWiringPolicy(
        rules=(
            SecretWiringRule(
                secret="OTHER_API_KEY",
                component_type="transform",
                plugin="llm",
                option_key="api_key",
            ),
        )
    )
    return ToolContext(
        catalog=cast(Any, None),
        plugin_snapshot=cast(Any, None),
        secret_service=_AvailableSecretService(),
        secret_wiring_policy=policy,
        user_id="test-user",
    )


def _llm_state_with_model_review(model_value: object) -> CompositionState:
    base = blob_tools._inline_ref_state()
    options = dict(deep_thaw(base.nodes[0].options))
    options["model"] = model_value
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _resolved(
            "llm_model_choice:classify",
            "llm_model_choice",
            "llm_model_choice:classify",
            artifact_hash=model_choice_artifact_hash(_MODEL),
            draft=_MODEL,
        )
    ]
    return _with_node_options(base, "classify", options)


_SECRET_TARGETS = ("node", "source", "output")


def _secret_option_key(target: str) -> str:
    return "api_key" if target == "node" else "sas_token"


def _with_declared_secret_target(state: CompositionState, target: str) -> CompositionState:
    if target == "source":
        source = state.sources["source"]
        return replace(state, sources={"source": replace(source, plugin="azure_blob", options={"schema": {"mode": "observed"}})})
    if target == "output":
        output = state.outputs[0]
        return replace(state, outputs=(replace(output, plugin="azure_blob", options={"schema": {"mode": "observed"}}),))
    return state


def _secret_wire(state: CompositionState, target: str) -> tuple[dict[str, Any], ToolContext]:
    """Arguments and a wiring policy that admit ``OTHER_API_KEY`` at a declared path on ``target``."""
    option_key = _secret_option_key(target)
    if target == "node":
        return {"name": "OTHER_API_KEY", "target": "node", "target_id": "classify", "option_key": option_key}, _secret_context()
    component_type: Literal["source", "sink"]
    if target == "source":
        component_type = "source"
        plugin = state.sources["source"].plugin
        args: dict[str, Any] = {"name": "OTHER_API_KEY", "target": "source", "option_key": option_key}
    elif target == "output":
        component_type = "sink"
        plugin = state.outputs[0].plugin
        args = {"name": "OTHER_API_KEY", "target": "output", "target_id": state.outputs[0].name, "option_key": option_key}
    else:
        raise AssertionError(f"unknown secret target {target!r}")
    context = replace(
        _secret_context(),
        secret_wiring_policy=SecretWiringPolicy(
            rules=(
                SecretWiringRule(
                    secret="OTHER_API_KEY",
                    component_type=component_type,
                    plugin=plugin,
                    option_key=option_key,
                    origin="https://reviews.blob.core.windows.net",
                ),
            )
        ),
    )
    return args, context


def _wired_component_options(state: CompositionState, target: str) -> Mapping[str, Any]:
    if target == "node":
        return state.nodes[0].options
    if target == "source":
        return state.sources["source"].options
    return state.outputs[0].options


@pytest.mark.parametrize("target", _SECRET_TARGETS)
def test_wire_secret_ref_every_target_arm_refuses_a_drifted_resolved_review(target: str) -> None:
    """Every target arm reconciles, not only the node arm.

    Reconciliation reads the whole state, so a drifted review on the llm node
    refuses a secret wire into the node, the source or the output. Reverting
    any arm to an unreconciled result turns its row red.
    """
    drifted_model = {"blob_ref": "00000000-0000-4000-8000-000000000001", "mode": "inline_content", "sha256": "0" * 64}
    state = _with_declared_secret_target(_llm_state_with_model_review(drifted_model), target)
    args, context = _secret_wire(state, target)

    result = call_declared_tool("wire_secret_ref", args, state, context)

    assert result.success is False
    assert result.updated_state is state
    error = result.validation.errors[0]
    assert error.error_code == "review_reconciliation_failed"
    assert "has no model" in error.message


@pytest.mark.parametrize("target", _SECRET_TARGETS)
def test_wire_secret_ref_keeps_a_coherent_resolved_review(target: str) -> None:
    state = _with_declared_secret_target(_llm_state_with_model_review(_MODEL), target)
    args, context = _secret_wire(state, target)

    result = call_declared_tool("wire_secret_ref", args, state, context)

    assert result.success is True, [error.message for error in result.validation.errors]
    wired = result.updated_state
    assert deep_thaw(_wired_component_options(wired, target))[_secret_option_key(target)] == {"secret_ref": "OTHER_API_KEY"}
    assert _requirement_status(wired, "classify", "llm_model_choice") == "resolved"
    assert wired.version == state.version + 1
