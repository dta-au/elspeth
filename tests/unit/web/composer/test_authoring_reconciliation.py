"""Exact set-pipeline serialization and authoritative review reconciliation."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.redaction import SetPipelineArgumentsModel
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_USER_TERM,
    build_source_data_contract_draft,
    source_data_contract_artifact_hash,
)
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import ToolContext
from elspeth.web.composer.turn_audit import _state_payload_for_compose_turn
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    PROMPT_TEMPLATE_PARTS_KEY,
    SOURCE_AUTHORING_KEY,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewIntegrityError,
    InterpretationReviewPending,
    UnregisteredStoredDecisionReviewError,
    current_source_data_contract_demand,
    interpretation_sites,
    materialize_state_for_execution,
    model_choice_artifact_hash,
    pipeline_decision_artifact_hash,
    reconcile_authoritative_reviews,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_graphs import state_of
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.helpers.tool_calls import execute_tool
from tests.helpers.web_sources import graph_source, upload_source
from tests.unit.web.composer import test_set_source_from_blobs as plural_blob_tests


def _requirement(
    *,
    requirement_id: str,
    kind: InterpretationKind,
    user_term: str,
    status: str = "pending",
    draft: str = "review this",
    accepted_value: str | None = None,
    accepted_artifact_hash: str | None = None,
    resolved_prompt_template_hash: str | None = None,
) -> dict[str, object]:
    return {
        "id": requirement_id,
        "kind": kind.value,
        "user_term": user_term,
        "status": status,
        "draft": draft,
        "event_id": "event-1" if status == "resolved" else None,
        "accepted_value": accepted_value,
        "accepted_artifact_hash": accepted_artifact_hash,
        "resolved_prompt_template_hash": resolved_prompt_template_hash,
    }


def _node(
    *,
    node_id: str = "model",
    plugin: str = "llm",
    options: dict[str, object] | None = None,
    input_name: str = "in",
    output_name: str = "out",
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin=plugin,
        input=input_name,
        on_success=output_name,
        on_error="discard",
        options=options or {"schema": {"mode": "observed"}},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _state(*, nodes: tuple[NodeSpec, ...], source_options: dict[str, object] | None = None) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success=nodes[0].input or "in",
            options=source_options or {"path": "rows.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=nodes,
        edges=(),
        outputs=(
            OutputSpec(
                name=nodes[-1].on_success or "out",
                plugin="json",
                options={
                    "path": "out.jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="reviewed"),
        version=3,
    )


def _exact_arguments(state: CompositionState):
    return call_declared_tool(
        "get_pipeline_state",
        {"component": "set_pipeline_arguments"},
        state,
        _trained_context(),
    )


def _trained_context() -> ToolContext:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
    )


def _resolved_source_contract_state(*, required_fields: list[str]) -> CompositionState:
    acknowledged_fields = ["colour"]
    draft = build_source_data_contract_draft(acknowledged_fields, None)
    requirement = _requirement(
        requirement_id="source-data-contract-source",
        kind=InterpretationKind.SOURCE_DATA_CONTRACT,
        user_term=SOURCE_DATA_CONTRACT_USER_TERM,
        status="resolved",
        draft=draft,
        accepted_value=draft,
        accepted_artifact_hash=source_data_contract_artifact_hash(acknowledged_fields),
    )
    requirement["settled_by_opt_out"] = False
    return _state(
        nodes=(
            _node(
                plugin="passthrough",
                options={
                    "required_input_fields": required_fields,
                    "schema": {"mode": "observed"},
                },
            ),
        ),
        source_options={
            "path": "rows.csv",
            "schema": {
                "mode": "observed",
                "guaranteed_fields": acknowledged_fields,
            },
            INTERPRETATION_REQUIREMENTS_KEY: [requirement],
        },
    )


def test_exact_authoring_payload_validates_and_omits_server_owned_review_fields() -> None:
    model = "bedrock/example.model"
    resolved = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash=model_choice_artifact_hash(model),
    )
    state = _state(
        nodes=(
            _node(
                options={
                    "model": model,
                    "approved_prompt_artifact_hash": "server-owned-node-hash",
                    INTERPRETATION_REQUIREMENTS_KEY: [resolved],
                    "schema": {"mode": "observed"},
                }
            ),
        ),
    )

    result = _exact_arguments(state)

    assert result.success
    assert set(result.data) == {"source", "nodes", "edges", "outputs", "metadata"}
    SetPipelineArgumentsModel.model_validate(result.data)
    assert "version" not in result.data
    assert "inspection" not in result.data
    options = result.data["nodes"][0]["options"]
    assert "approved_prompt_artifact_hash" not in options
    shell = options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert shell == {
        "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
        "user_term": "llm_model_choice:model",
        "draft": model,
    }


def test_default_blob_source_round_trips_as_blob_id_without_storage_metadata() -> None:
    blob_id = "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff"
    source_options = {
        "path": "/data/blobs/session/input.csv",
        "blob_ref": blob_id,
        "mode": "bind_source",
        SOURCE_AUTHORING_KEY: {
            "modality": "composer_generated",
            "content_hash": "a" * 64,
            "review_event_id": "event-source",
            "resolved_kind": InterpretationKind.INVENTED_SOURCE.value,
        },
        "schema": {"mode": "observed"},
    }
    result = _exact_arguments(_state(nodes=(_node(plugin="passthrough"),), source_options=source_options))

    assert result.success
    assert result.data["source"]["blob_id"] == blob_id
    assert not {"path", "blob_ref", "mode", SOURCE_AUTHORING_KEY} & set(result.data["source"]["options"])


@pytest.mark.parametrize("carrier", ["path", "file"])
def test_named_blob_source_round_trips_as_blob_id_without_storage_metadata(carrier: str) -> None:
    state = CompositionState(
        sources={
            "left": SourceSpec(
                plugin="csv",
                on_success="in",
                options={"blob_ref": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff", carrier: "/data/blobs/left.csv"},
                on_validation_failure="discard",
            )
        },
        nodes=(_node(plugin="passthrough"),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )

    result = _exact_arguments(state)

    assert result.success
    assert "source" not in result.data
    assert result.data["sources"]["left"]["blob_id"] == state.sources["left"].options["blob_ref"]
    assert not {"path", "file", "blob_ref", "mode", SOURCE_AUTHORING_KEY} & set(result.data["sources"]["left"]["options"])
    assert result.updated_state is state


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize(
    "source_options",
    [
        {
            "path": "/data/blobs/session/input.csv",
            "blob_ref": None,
            "mode": "bind_source",
            "schema": {"mode": "observed"},
        },
        {
            "path": "/data/blobs/session/input.csv",
            "blob_ref": {"id": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff"},
            "schema": {"mode": "observed"},
        },
    ],
    ids=("missing-identity", "widened-identity"),
)
def test_unsafe_blob_identity_reports_round_trip_unavailable(source_options: dict[str, object], named: bool) -> None:
    state = _state(nodes=(_node(plugin="passthrough"),), source_options=source_options)
    if named:
        state = replace(state, sources={"left": state.sources["source"]})

    result = _exact_arguments(state)

    assert not result.success
    assert result.validation.errors[0].error_code == "round_trip_unavailable"
    assert result.updated_state is state


def test_legacy_resolved_vague_term_without_parts_reports_round_trip_unavailable() -> None:
    prompt = "Tone: warm"
    resolved = _requirement(
        requirement_id="vague:tone",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="friendly",
        status="resolved",
        draft="friendly",
        accepted_value="warm",
        resolved_prompt_template_hash=stable_hash(prompt),
    )
    state = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": prompt,
                    INTERPRETATION_REQUIREMENTS_KEY: [resolved],
                }
            ),
        )
    )

    result = _exact_arguments(state)

    assert not result.success
    assert result.validation.errors[0].error_code == "round_trip_unavailable"
    assert "warm" not in result.validation.errors[0].message
    assert result.updated_state is state


def test_model_choice_review_is_preserved_for_unrelated_drift_and_reopened_for_model_drift() -> None:
    model = "bedrock/example.model"
    resolved = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash=model_choice_artifact_hash(model),
    )
    previous = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    pending = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        draft=model,
    )
    unrelated = replace(
        _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [pending]}),)),
        metadata=PipelineMetadata(name="unrelated metadata edit"),
    )

    reconciled = reconcile_authoritative_reviews(previous, unrelated, turn_start=None)
    carried = reconciled.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert carried["status"] == "resolved"
    assert carried["event_id"] == "event-1"

    changed = _state(
        nodes=(
            _node(
                options={
                    "model": "bedrock/different.model",
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {**pending, "draft": "bedrock/different.model"},
                    ],
                }
            ),
        )
    )
    reopened = reconcile_authoritative_reviews(previous, changed, turn_start=None)
    assert reopened.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "pending"


def test_prompt_template_review_is_preserved_only_for_the_same_prompt_artifact() -> None:
    prompt = "Summarise {{ row.text }}"
    resolved = _requirement(
        requirement_id="prompt_template_review:model",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term="llm_prompt_template:model",
        status="resolved",
        draft=prompt,
        accepted_value=prompt,
        resolved_prompt_template_hash=stable_hash(prompt),
    )
    previous = _state(nodes=(_node(options={"prompt_template": prompt, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    shell = _requirement(
        requirement_id="prompt_template_review:model",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term="llm_prompt_template:model",
        draft=prompt,
    )
    unchanged = _state(nodes=(_node(options={"prompt_template": prompt, INTERPRETATION_REQUIREMENTS_KEY: [shell]}),))
    changed = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": "Classify {{ row.text }}",
                    INTERPRETATION_REQUIREMENTS_KEY: [{**shell, "draft": "Classify {{ row.text }}"}],
                }
            ),
        )
    )

    assert (
        reconcile_authoritative_reviews(previous, unchanged, turn_start=None).nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"]
        == "resolved"
    )
    assert (
        reconcile_authoritative_reviews(previous, changed, turn_start=None).nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"]
        == "pending"
    )


def test_pipeline_decision_review_uses_kind_and_user_term_hash_authority() -> None:
    options = {
        "url_field": "url",
        "content_field": "page_text",
        "http": {
            "abuse_contact": "review@example.com",
            "scraping_reason": "authoritative reconciliation test",
        },
        "schema": {"mode": "observed"},
    }
    node = _node(node_id="scrape", plugin="web_scrape", options=options)
    artifact_hash = pipeline_decision_artifact_hash(
        node,
        state_of(node),
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    )
    resolved = _requirement(
        requirement_id="http-identity:scrape",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        status="resolved",
        accepted_value="approved",
        accepted_artifact_hash=artifact_hash,
    )
    previous = _state(nodes=(replace(node, options={**options, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    shell = _requirement(
        requirement_id="http-identity:scrape",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    )
    proposed = _state(nodes=(replace(node, options={**options, INTERPRETATION_REQUIREMENTS_KEY: [shell]}),))

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert reconciled.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"


def _reviewed_web_scrape_state() -> tuple[CompositionState, dict[str, object]]:
    options: dict[str, object] = {
        "url_field": "url",
        "content_field": "page_text",
        "fingerprint_field": "page_fingerprint",
        "format": "text",
        "http": {
            "abuse_contact": "review@example.gov.au",
            "scraping_reason": "authoritative mutation test",
            "allowed_hosts": "public_only",
        },
        "schema": {"mode": "observed"},
    }
    node = _node(node_id="scrape", plugin="web_scrape", options=options)
    resolved = _requirement(
        requirement_id=f"{WEB_SCRAPE_HTTP_IDENTITY_USER_TERM}:scrape",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        status="resolved",
        draft="Approve the configured web scraping identity.",
        accepted_value="approved",
        accepted_artifact_hash=pipeline_decision_artifact_hash(
            node,
            state_of(node),
            user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        ),
    )
    return (
        _state(nodes=(replace(node, options={**options, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),)),
        options,
    )


@pytest.mark.parametrize("tool_name", ["upsert_node", "patch_node_options"])
@pytest.mark.parametrize("reviewed_field_changed", [False, True], ids=["unrelated-field", "reviewed-field"])
def test_node_mutations_reconcile_review_authority(
    tool_name: str,
    reviewed_field_changed: bool,
) -> None:
    """Every direct node writer preserves only still-coherent review evidence."""
    state, options = _reviewed_web_scrape_state()
    if reviewed_field_changed:
        changed_options = {
            **options,
            "http": {
                **options["http"],
                "scraping_reason": "materially changed identity",
            },
        }
    else:
        changed_options = {**options, "content_field": "body_text"}

    if tool_name == "upsert_node":
        result = call_declared_tool(
            "upsert_node",
            {
                "id": "scrape",
                "node_type": "transform",
                "plugin": "web_scrape",
                "input": "in",
                "on_success": "out",
                "on_error": "discard",
                "options": {
                    **changed_options,
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "kind": InterpretationKind.PIPELINE_DECISION.value,
                            "user_term": WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
                            "draft": "Approve the configured web scraping identity.",
                        }
                    ],
                },
            },
            state,
            _trained_context(),
        )
    else:
        patch = {"http": changed_options["http"]} if reviewed_field_changed else {"content_field": changed_options["content_field"]}
        result = call_declared_tool(
            "patch_node_options",
            {"node_id": "scrape", "patch": patch},
            state,
            _trained_context(),
        )

    assert result.success, result.data
    requirement = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["status"] == ("pending" if reviewed_field_changed else "resolved")
    assert requirement["event_id"] == (None if reviewed_field_changed else "event-1")


def test_exact_payload_round_trips_through_real_set_pipeline_with_authoritative_review() -> None:
    options = {
        "url_field": "url",
        "content_field": "page_text",
        "fingerprint_field": "page_fingerprint",
        "format": "text",
        "http": {
            "abuse_contact": "review@example.gov.au",
            "scraping_reason": "exact authoring reconciliation test",
        },
        "schema": {"mode": "observed"},
    }
    node = _node(node_id="scrape", plugin="web_scrape", options=options)
    resolved = _requirement(
        requirement_id="http-identity:scrape",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        status="resolved",
        accepted_value="approved",
        accepted_artifact_hash=pipeline_decision_artifact_hash(
            node,
            state_of(node),
            user_term=WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        ),
    )
    previous = _state(nodes=(replace(node, options={**options, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    exact = _exact_arguments(previous)

    result = call_declared_tool("set_pipeline", deep_thaw(exact.data), previous, _trained_context())

    assert result.success, result.data
    carried = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert carried["status"] == "resolved"
    assert carried["event_id"] == "event-1"


def test_resolved_source_contract_survives_unrelated_source_patch() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])

    result = call_declared_tool(
        "patch_source_options",
        {"patch": {"skip_rows": 1}},
        previous,
        _trained_context(),
    )

    assert result.success, result.data
    source = result.updated_state.sources["source"]
    assert source.options["skip_rows"] == 1
    carried = source.options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert carried["status"] == "resolved"
    assert carried["accepted_artifact_hash"] == source_data_contract_artifact_hash(["colour"])


@pytest.mark.parametrize("kind", list(InterpretationKind), ids=lambda kind: kind.value)
def test_only_server_owned_source_contract_is_kept_when_the_model_omits_it(kind: InterpretationKind) -> None:
    user_term = PROMPT_SHIELD_USER_TERM if kind is InterpretationKind.PIPELINE_DECISION else kind.value
    row = _requirement(requirement_id=f"review:{kind.value}", kind=kind, user_term=user_term)
    previous = _state(
        nodes=(_node(plugin="passthrough"),),
        source_options={
            "path": "rows.csv",
            "schema": {"mode": "observed"},
            INTERPRETATION_REQUIREMENTS_KEY: [row],
        },
    )
    source = previous.sources["source"]
    proposed = previous.with_named_source(
        "source", replace(source, options={key: value for key, value in source.options.items() if key != INTERPRETATION_REQUIREMENTS_KEY})
    )

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    kept = reconciled.sources["source"].options.get(INTERPRETATION_REQUIREMENTS_KEY, ())
    assert (list(kept) == [row]) is (kind is InterpretationKind.SOURCE_DATA_CONTRACT)


def test_omitted_resolved_source_contract_stays_settled_for_same_content() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    source = previous.sources["source"]
    proposed = previous.with_named_source(
        "source", replace(source, options={key: value for key, value in source.options.items() if key != INTERPRETATION_REQUIREMENTS_KEY})
    )

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert reconciled.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY] == source.options[INTERPRETATION_REQUIREMENTS_KEY]
    assert interpretation_sites(reconciled) == ()


def test_set_pipeline_keeps_an_omitted_resolved_source_contract_settled() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    proposal = deep_thaw(_exact_arguments(previous).data)
    proposal["source"]["options"].pop(INTERPRETATION_REQUIREMENTS_KEY)

    result = call_declared_tool("set_pipeline", proposal, previous, _trained_context())

    assert result.success, result.data
    assert (
        result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
        == previous.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
    )
    assert interpretation_sites(result.updated_state) == ()


def test_omitted_resolved_source_contract_reopens_when_its_guarantee_is_removed() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    source = previous.sources["source"]
    proposed = previous.with_named_source(
        "source",
        replace(source, options={"path": "rows.csv", "schema": {"mode": "observed"}}),
    )

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    (reopened,) = reconciled.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert reopened["status"] == "pending"
    assert reopened["event_id"] is None


def _reviewed_remote_source() -> CompositionState:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    source = previous.sources["source"]
    specimen = graph_source(source.on_success, key="rows.csv")
    options = {**specimen["options"], **source.options}
    del options["path"]
    return previous.with_named_source("source", replace(source, plugin=specimen["plugin"], options=options))


harness = plural_blob_tests.harness


@pytest.mark.parametrize("compact_shell", [False, True])
@pytest.mark.parametrize("skip_rows", [0, 1])
@pytest.mark.parametrize("writer", ["set_source", "set_source_from_blob"])
def test_public_set_source_preserves_unchanged_acknowledgement(
    tmp_path: Path, compact_shell: bool, skip_rows: int, writer: str, harness
) -> None:
    import asyncio

    from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
    from tests.helpers.session_fences import fenced_operation_context

    engine, _, session_id = harness
    if writer == "set_source_from_blob":
        previous = _resolved_source_contract_state(required_fields=["colour"])
        source = previous.sources["source"]
        blob = asyncio.run(upload_source(engine, tmp_path, session_id, b"colour\nred\n", filename="rows.csv"))
        options = deep_thaw(source.options)
        del options["path"]
        stored = {**options, "path": blob.storage_path, "blob_ref": str(blob.id)}
        previous = previous.with_named_source("source", replace(source, options=stored))
        binding = {"blob_id": str(blob.id)}
        change = {"skip_rows": skip_rows}
    else:
        previous = _reviewed_remote_source()
        options = deep_thaw(previous.sources["source"].options)
        binding = {"plugin": previous.sources["source"].plugin}
        change = {"csv_options": {"delimiter": ";" if skip_rows else ","}}
    acknowledged = dict(options[INTERPRETATION_REQUIREMENTS_KEY][0])
    supplied = deep_thaw(options)
    supplied.update(change)
    if compact_shell:
        supplied[INTERPRETATION_REQUIREMENTS_KEY] = [{key: acknowledged[key] for key in ("kind", "user_term", "draft")}]
    context = _trained_context()

    with fenced_operation_context(engine, session_id) as operation:
        result = execute_tool(
            writer,
            {**binding, "options": supplied, "on_success": "in", "on_validation_failure": "discard"},
            previous,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            data_dir=str(tmp_path),
            session_id=session_id,
            session_engine=engine,
            session_operation_context=operation,
            session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            validate_arguments=True,
            require_data_dir_for_paths=True,
        )

    assert result.success, result.data
    carried = deep_thaw(result.updated_state.sources["source"].options)[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert carried == acknowledged
    for key, value in change.items():
        assert result.updated_state.sources["source"].options[key] == value
    persisted = _state_payload_for_compose_turn(result).data
    assert persisted.sources["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY][0]["event_id"] == "event-1"
    assert persisted.sources["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY][0][
        "accepted_artifact_hash"
    ] == source_data_contract_artifact_hash(["colour"])


def test_public_set_source_cannot_erase_blocking_corrupt_acknowledgement(tmp_path: Path) -> None:
    previous = _reviewed_remote_source()
    source = previous.sources["source"]
    options = deep_thaw(source.options)
    options[INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_artifact_hash"] = "a" * 64
    previous = previous.with_named_source("source", replace(source, options=options))
    assert len(interpretation_sites(previous)) == 1
    context = _trained_context()

    result = execute_tool(
        "set_source",
        {"plugin": source.plugin, "options": options, "on_success": "in", "on_validation_failure": "discard"},
        previous,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path),
        session_id="session",
        validate_arguments=True,
        require_data_dir_for_paths=True,
    )

    assert not result.success
    assert result.updated_state is previous
    assert result.validation.errors[0].error_code == "review_reconciliation_failed"
    assert len(interpretation_sites(result.updated_state)) == 1


def test_public_set_source_reopens_acknowledgement_when_guarantee_is_removed(tmp_path: Path) -> None:
    previous = _reviewed_remote_source()
    source = previous.sources["source"]
    options = deep_thaw(source.options)
    supplied = deep_thaw(options)
    supplied["schema"] = {"mode": "observed"}
    context = _trained_context()

    result = execute_tool(
        "set_source",
        {"plugin": source.plugin, "options": supplied, "on_success": "in", "on_validation_failure": "discard"},
        previous,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path),
        session_id="session",
        validate_arguments=True,
        require_data_dir_for_paths=True,
    )

    assert result.success, result.data
    reopened = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert reopened["status"] == "pending"
    assert reopened["event_id"] is None
    assert reopened["accepted_artifact_hash"] is None
    assert isinstance(materialize_state_for_execution(result.updated_state), InterpretationReviewPending)


@pytest.mark.parametrize("row_supplied", [False, True], ids=["omitted", "echoed"])
def test_public_set_source_drops_source_contract_card_from_explicit_schema(tmp_path: Path, row_supplied: bool) -> None:
    previous = _reviewed_remote_source()
    options = {
        **graph_source(key="rows.csv")["options"],
        "schema": {"mode": "flexible", "fields": ["colour: str"]},
    }
    if row_supplied:
        options[INTERPRETATION_REQUIREMENTS_KEY] = deep_thaw(previous.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY])
    context = _trained_context()

    result = execute_tool(
        "set_source",
        {"plugin": previous.sources["source"].plugin, "options": options, "on_success": "in", "on_validation_failure": "discard"},
        previous,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path),
        session_id="session",
        validate_arguments=True,
        require_data_dir_for_paths=True,
    )

    assert result.success, result.data
    assert INTERPRETATION_REQUIREMENTS_KEY not in result.updated_state.sources["source"].options
    assert interpretation_sites(result.updated_state) == ()


def test_patch_source_options_drops_source_contract_card_from_explicit_schema() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])

    result = call_declared_tool(
        "patch_source_options",
        {
            "patch": {
                "schema": {
                    "mode": "flexible",
                    "fields": ["colour: str"],
                    "guaranteed_fields": None,
                }
            }
        },
        previous,
        _trained_context(),
    )

    assert result.success, result.data
    assert INTERPRETATION_REQUIREMENTS_KEY not in result.updated_state.sources["source"].options
    assert interpretation_sites(result.updated_state) == ()


def test_planner_widening_of_acknowledged_guarantee_is_rejected() -> None:
    """John's ruling 2026-09-01 (elspeth-1dddcfee3a; supersedes the widening
    tolerance pinned earlier the same day in 915001735): even a SUPERSET over
    an acknowledged review is a planner-authored observed-mode stamp — one
    acknowledgement must not license later widening with no re-ask. The
    sanctioned paths are growing ``required_input_fields`` and re-requesting
    the review (the user acknowledges the v2 field set), or declaring an
    explicit runtime ``fields`` contract. An exact echo of the acknowledged
    stamp still passes (see the exact-round-trip test below)."""
    previous = _resolved_source_contract_state(required_fields=["colour"])
    exact = _exact_arguments(previous)
    proposal = deep_thaw(exact.data)
    proposal["source"]["options"]["schema"]["guaranteed_fields"] = ["colour", "size"]
    proposal["nodes"][0]["options"]["required_input_fields"] = ["colour", "size"]

    result = call_declared_tool("set_pipeline", proposal, previous, _trained_context())

    assert result.success is False
    assert "guaranteed_fields" in result.validation.errors[0].message
    assert "request_interpretation_review" in result.validation.errors[0].message


def test_deleting_resolved_source_contract_guarantee_reopens_review() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])

    result = call_declared_tool(
        "patch_source_options",
        {"patch": {"schema": {"mode": "observed"}}},
        previous,
        _trained_context(),
    )

    assert result.success, result.data
    source = result.updated_state.sources["source"]
    assert "guaranteed_fields" not in source.options["schema"]
    requirement = source.options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert requirement["status"] == "pending"
    assert isinstance(materialize_state_for_execution(result.updated_state), InterpretationReviewPending)


def test_exact_payload_round_trips_resolved_source_contract() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    exact = _exact_arguments(previous)

    result = call_declared_tool("set_pipeline", deep_thaw(exact.data), previous, _trained_context())

    assert result.success, result.data
    carried = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY][0]
    assert carried["status"] == "resolved"
    assert carried["event_id"] == "event-1"


def test_exact_round_trip_rejects_incoherent_stored_source_contract_evidence() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    source = previous.sources["source"]
    options = deep_thaw(source.options)
    options[INTERPRETATION_REQUIREMENTS_KEY][0]["accepted_value"] = build_source_data_contract_draft(["size"], None)
    forged = previous.with_named_source("source", replace(source, options=options))
    exact = _exact_arguments(forged)

    result = call_declared_tool("set_pipeline", deep_thaw(exact.data), forged, _trained_context())

    assert not result.success
    assert result.updated_state is forged
    assert result.validation.errors[0].error_code == "review_reconciliation_failed"


def test_exact_round_trip_refuses_unsupported_source_contract() -> None:
    current = _resolved_source_contract_state(required_fields=["colour"])
    source = current.sources["source"]
    options = deep_thaw(source.options)
    legacy_payload = {
        "contract_version": 1,
        "kind": SOURCE_DATA_CONTRACT_USER_TERM,
        "demanded_fields": ["colour"],
        "sample_header": None,
        "missing_from_sample": [],
    }
    legacy_draft = json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"))
    requirement = options[INTERPRETATION_REQUIREMENTS_KEY][0]
    requirement["draft"] = legacy_draft
    requirement["accepted_value"] = legacy_draft
    requirement["accepted_artifact_hash"] = stable_hash({"review_kind": SOURCE_DATA_CONTRACT_USER_TERM, "demanded_fields": ["colour"]})
    legacy = current.with_named_source("source", replace(source, options=options))
    exact = _exact_arguments(legacy)

    with pytest.raises(AuditIntegrityError, match="unsupported version"):
        call_declared_tool("set_pipeline", deep_thaw(exact.data), legacy, _trained_context())


def test_public_set_pipeline_cannot_forge_resolved_source_contract_artifact() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour"])
    exact = _exact_arguments(previous)
    forged = deep_thaw(exact.data)
    forged["source"]["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
        _requirement(
            requirement_id="source-data-contract-source",
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            user_term=SOURCE_DATA_CONTRACT_USER_TERM,
            status="resolved",
            accepted_value="forged",
            accepted_artifact_hash="f" * 64,
        )
    ]

    result = call_declared_tool("set_pipeline", forged, previous, _trained_context())

    assert not result.success
    assert result.updated_state is previous
    assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
    assert "resolver-owned status 'resolved'" in result.validation.errors[0].message


def test_stale_source_contract_round_trip_remains_blocked_for_review() -> None:
    previous = _resolved_source_contract_state(required_fields=["colour", "size"])
    assert current_source_data_contract_demand(previous, "source") == ("colour", "size")
    exact = _exact_arguments(previous)

    result = call_declared_tool("set_pipeline", deep_thaw(exact.data), previous, _trained_context())

    assert result.success, result.data
    pending = [site for site in interpretation_sites(result.updated_state) if site.kind is InterpretationKind.SOURCE_DATA_CONTRACT]
    assert [site.component_id for site in pending] == ["source"]
    materialized = materialize_state_for_execution(result.updated_state)
    assert isinstance(materialized, InterpretationReviewPending)


def test_prompt_shield_recommendation_is_removed_when_effective_shield_is_inserted() -> None:
    llm = _node(
        options={"prompt_template": "Summarise {{ row.text }}", "required_input_fields": ["text"], "schema": {"mode": "observed"}},
        input_name="llm_in",
    )
    artifact_hash = pipeline_decision_artifact_hash(llm, state_of(llm), user_term=PROMPT_SHIELD_USER_TERM)
    resolved = _requirement(
        requirement_id="prompt-shield:model",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=PROMPT_SHIELD_USER_TERM,
        status="resolved",
        draft="Insert a prompt shield",
        accepted_value="continue without shield",
        accepted_artifact_hash=artifact_hash,
    )
    previous = _state(nodes=(replace(llm, options={**llm.options, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    shell = _requirement(
        requirement_id="prompt-shield:model",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=PROMPT_SHIELD_USER_TERM,
        draft="Insert a prompt shield",
    )
    shield = _node(
        node_id="shield",
        plugin="aws_bedrock_prompt_shield",
        input_name="llm_in",
        output_name="shielded",
        options={
            "guardrail_identifier": "gr-123456",
            "guardrail_version": "1",
            "region": "ap-southeast-1",
            "fields": ["text"],
            "schema": {"mode": "observed"},
        },
    )
    proposed_llm = replace(
        llm,
        input="shielded",
        options={**llm.options, INTERPRETATION_REQUIREMENTS_KEY: [shell]},
    )
    proposed = _state(nodes=(shield, proposed_llm))

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert INTERPRETATION_REQUIREMENTS_KEY not in reconciled.nodes[1].options


def test_resolved_vague_term_rehydrates_only_with_same_parts_and_renders_from_them() -> None:
    resolved = _requirement(
        requirement_id="vague:tone",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="friendly",
        status="resolved",
        draft="friendly",
        accepted_value="warm",
        resolved_prompt_template_hash=stable_hash("warm"),
    )
    parts = [
        {"kind": "text", "text": "Tone: "},
        {"kind": "interpretation_ref", "requirement_id": "vague:tone"},
    ]
    previous = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": "Tone: warm",
                    PROMPT_TEMPLATE_PARTS_KEY: parts,
                    INTERPRETATION_REQUIREMENTS_KEY: [resolved],
                }
            ),
        )
    )
    shell = _requirement(
        requirement_id="vague:tone",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="friendly",
        draft="friendly",
    )
    proposed = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": "Tone: pending interpretation",
                    PROMPT_TEMPLATE_PARTS_KEY: parts,
                    INTERPRETATION_REQUIREMENTS_KEY: [shell],
                }
            ),
        )
    )

    exact = _exact_arguments(previous)
    exact_options = exact.data["nodes"][0]["options"]
    assert exact_options["prompt_template"] == "Tone: pending interpretation"
    assert "warm" not in repr(exact_options)

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    options = reconciled.nodes[0].options
    assert options["prompt_template"] == "Tone: warm"
    assert options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"


def _two_vague_term_fixtures(
    *,
    tone_hash: str,
    audience_hash: str,
    previous_prompt: str = "Tone: warm, audience: new users",
) -> tuple[CompositionState, CompositionState]:
    parts = [
        {"kind": "text", "text": "Tone: "},
        {"kind": "interpretation_ref", "requirement_id": "vague:tone"},
        {"kind": "text", "text": ", audience: "},
        {"kind": "interpretation_ref", "requirement_id": "vague:audience"},
    ]
    tone = _requirement(
        requirement_id="vague:tone",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="friendly",
        status="resolved",
        draft="friendly",
        accepted_value="warm",
        resolved_prompt_template_hash=tone_hash,
    )
    audience = _requirement(
        requirement_id="vague:audience",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="everyone",
        status="resolved",
        draft="everyone",
        accepted_value="new users",
        resolved_prompt_template_hash=audience_hash,
    )
    previous = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": previous_prompt,
                    PROMPT_TEMPLATE_PARTS_KEY: parts,
                    INTERPRETATION_REQUIREMENTS_KEY: [tone, audience],
                }
            ),
        )
    )
    shells = [
        _requirement(
            requirement_id="vague:tone",
            kind=InterpretationKind.VAGUE_TERM,
            user_term="friendly",
            draft="friendly",
        ),
        _requirement(
            requirement_id="vague:audience",
            kind=InterpretationKind.VAGUE_TERM,
            user_term="everyone",
            draft="everyone",
        ),
    ]
    proposed = _state(
        nodes=(
            _node(
                options={
                    "prompt_template": "Tone: pending interpretation, audience: pending interpretation",
                    PROMPT_TEMPLATE_PARTS_KEY: parts,
                    INTERPRETATION_REQUIREMENTS_KEY: shells,
                }
            ),
        )
    )
    return previous, proposed


def test_two_resolved_vague_terms_round_trip_regardless_of_resolution_order() -> None:
    """A prompt with two resolved vague terms must reconcile cleanly.

    Each requirement's ``resolved_prompt_template_hash`` attests its own
    accepted value, so it is invariant under the *sibling* term's later
    resolution. The old semantics (hash of the full rendered prompt at that
    requirement's resolution moment) made the first-resolved requirement's
    hash permanently stale once a second term resolved, failing every
    subsequent set_pipeline / splice_transform with hash-drift.
    """
    previous, proposed = _two_vague_term_fixtures(
        tone_hash=stable_hash("warm"),
        audience_hash=stable_hash("new users"),
    )

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    options = reconciled.nodes[0].options
    assert options["prompt_template"] == "Tone: warm, audience: new users"
    statuses = [requirement["status"] for requirement in options[INTERPRETATION_REQUIREMENTS_KEY]]
    assert statuses == ["resolved", "resolved"]


def test_vague_term_accepted_value_hash_mismatch_fails_closed() -> None:
    previous, proposed = _two_vague_term_fixtures(
        tone_hash=stable_hash("chilly"),
        audience_hash=stable_hash("new users"),
    )

    with pytest.raises(ValueError, match="hash drifted"):
        reconcile_authoritative_reviews(previous, proposed, turn_start=None)


def test_vague_term_tampered_previous_prompt_fails_closed() -> None:
    """The stored previous prompt must re-render from its own parts and
    requirements; a prompt edited out from under a resolved vague-term
    review is drift, not a benign round-trip."""
    previous, proposed = _two_vague_term_fixtures(
        tone_hash=stable_hash("warm"),
        audience_hash=stable_hash("new users"),
        previous_prompt="Tone: chilly, audience: new users",
    )

    with pytest.raises(ValueError, match="drifted"):
        reconcile_authoritative_reviews(previous, proposed, turn_start=None)


def test_invented_source_review_rehydrates_only_for_the_same_content_identity() -> None:
    content_hash = "a" * 64
    source_authoring = {
        "modality": "llm_generated",
        "content_hash": content_hash,
        "review_event_id": "event-1",
        "resolved_kind": InterpretationKind.INVENTED_SOURCE.value,
    }
    resolved = _requirement(
        requirement_id="source_review:inline_source_data",
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term="inline_source_data",
        status="resolved",
        draft="generated rows",
        accepted_value="approved",
        accepted_artifact_hash=content_hash,
    )
    previous = _state(
        nodes=(_node(plugin="passthrough"),),
        source_options={
            "blob_ref": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff",
            "path": "/data/blobs/generated.csv",
            SOURCE_AUTHORING_KEY: source_authoring,
            INTERPRETATION_REQUIREMENTS_KEY: [resolved],
        },
    )
    shell = _requirement(
        requirement_id="source_review:inline_source_data",
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term="inline_source_data",
        draft="generated rows",
    )
    proposed = _state(
        nodes=(_node(plugin="passthrough"),),
        source_options={
            "blob_ref": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff",
            "path": "/data/blobs/generated.csv",
            SOURCE_AUTHORING_KEY: {**source_authoring, "review_event_id": None, "resolved_kind": None},
            INTERPRETATION_REQUIREMENTS_KEY: [shell],
        },
    )

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    source_options = reconciled.sources["source"].options
    assert source_options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"
    assert source_options[SOURCE_AUTHORING_KEY] == source_authoring


def test_named_invented_source_review_rebinds_only_to_the_same_named_content() -> None:
    content_hash = sha256(b"generated rows").hexdigest()
    authoring = {
        "modality": "llm_generated",
        "content_hash": content_hash,
        "review_event_id": "event-1",
        "resolved_kind": InterpretationKind.INVENTED_SOURCE.value,
    }
    resolved = _requirement(
        requirement_id="source_review:inline_source_data",
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term="inline_source_data",
        status="resolved",
        draft="generated rows",
        accepted_value="approved",
        accepted_artifact_hash=content_hash,
    )
    shell = _requirement(
        requirement_id="source_review:inline_source_data",
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term="inline_source_data",
        draft="generated rows",
    )
    previous_source = SourceSpec(
        plugin="csv",
        on_success="orders_rows",
        options={
            "blob_ref": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff",
            "path": "/data/blobs/generated.csv",
            SOURCE_AUTHORING_KEY: authoring,
            INTERPRETATION_REQUIREMENTS_KEY: [resolved],
        },
        on_validation_failure="discard",
    )
    previous = CompositionState(
        sources={"orders": previous_source},
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    proposed = replace(
        previous,
        sources={
            "orders": replace(
                previous_source,
                options={
                    "blob_ref": "2e9e41eb-e34d-4918-b334-3c1e9ee0f8ff",
                    "path": "/data/blobs/generated.csv",
                    SOURCE_AUTHORING_KEY: {**authoring, "review_event_id": None, "resolved_kind": None},
                    INTERPRETATION_REQUIREMENTS_KEY: [shell],
                },
            )
        },
        version=2,
    )

    rebound = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert rebound.sources["orders"].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"
    amended = replace(
        proposed,
        sources={
            "orders": replace(
                proposed.sources["orders"],
                options={
                    **proposed.sources["orders"].options,
                    SOURCE_AUTHORING_KEY: {
                        **proposed.sources["orders"].options[SOURCE_AUTHORING_KEY],
                        "content_hash": sha256(b"changed rows").hexdigest(),
                    },
                    INTERPRETATION_REQUIREMENTS_KEY: [{**shell, "draft": "changed rows"}],
                },
            )
        },
    )
    reopened = reconcile_authoritative_reviews(previous, amended, turn_start=None)
    assert reopened.sources["orders"].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "pending"


def test_stale_accepted_hash_is_rejected_instead_of_silently_reopened() -> None:
    resolved = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft="bedrock/example.model",
        accepted_value="bedrock/example.model",
        resolved_prompt_template_hash="stale-hash",
    )
    previous = _state(
        nodes=(
            _node(
                options={
                    "model": "bedrock/example.model",
                    INTERPRETATION_REQUIREMENTS_KEY: [resolved],
                }
            ),
        )
    )
    shell = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        draft="bedrock/example.model",
    )
    proposed = _state(
        nodes=(
            _node(
                options={
                    "model": "bedrock/example.model",
                    INTERPRETATION_REQUIREMENTS_KEY: [shell],
                }
            ),
        )
    )

    with pytest.raises(InterpretationReviewIntegrityError, match="hash that does not match the accepted model") as caught:
        reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert caught.value.component_id == "model"
    assert caught.value.component_type == "transform"
    assert caught.value.kind is InterpretationKind.LLM_MODEL_CHOICE


def test_duplicate_review_identity_and_incoherent_resolved_metadata_fail_closed() -> None:
    model = "bedrock/example.model"
    resolved = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash=model_choice_artifact_hash(model),
    )
    shell = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        draft=model,
    )
    previous = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),))
    duplicate = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [shell, shell]}),))

    with pytest.raises(ValueError, match="duplicate interpretation requirement identity"):
        reconcile_authoritative_reviews(previous, duplicate, turn_start=None)

    incoherent = {**resolved, "event_id": None}
    previous_incoherent = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [incoherent]}),))
    proposed = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [shell]}),))

    with pytest.raises(InterpretationReviewIntegrityError, match="has no event_id"):
        reconcile_authoritative_reviews(previous_incoherent, proposed, turn_start=None)


def test_unknown_pipeline_decision_user_term_fails_closed() -> None:
    bad = _requirement(
        requirement_id="bad-decision",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term="unknown-decision",
        status="resolved",
        accepted_value="approved",
        accepted_artifact_hash="b" * 64,
    )
    previous = _state(
        nodes=(
            _node(
                plugin="passthrough",
                options={"schema": {"mode": "observed"}, INTERPRETATION_REQUIREMENTS_KEY: [bad]},
            ),
        )
    )
    shell = _requirement(
        requirement_id="bad-decision",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term="unknown-decision",
    )
    proposed = _state(
        nodes=(
            _node(
                plugin="passthrough",
                options={"schema": {"mode": "observed"}, INTERPRETATION_REQUIREMENTS_KEY: [shell]},
            ),
        )
    )

    # ``previous`` is stored: a decision review whose term the registry does
    # not hold refuses the session as recorded by an earlier release, typed,
    # and the message never echoes the stored term. A planner-proposed term
    # keeps its admission refusal (test_stored_unregistered_decision_review).
    with pytest.raises(UnregisteredStoredDecisionReviewError) as reconciled:
        reconcile_authoritative_reviews(previous, proposed, turn_start=None)
    assert "unknown-decision" not in str(reconciled.value)

    with pytest.raises(UnregisteredStoredDecisionReviewError) as replaced:
        call_declared_tool("set_pipeline", deep_thaw(_exact_arguments(previous).data), previous, _trained_context())
    assert (replaced.value.component_id, replaced.value.user_term) == ("model", "unknown-decision")


@pytest.mark.parametrize("status", ["pending", "resolved"])
def test_a_set_pipeline_decision_term_the_planner_proposes_over_a_clean_head_keeps_its_admission_refusal(status: str) -> None:
    # The stored head holds no decision review. A term the planner proposes
    # in a whole-pipeline replacement is a model mistake: the tool refuses it
    # as invalid requirements, never as an earlier release's session, and the
    # message never echoes the term.
    previous = _state(nodes=(_node(plugin="passthrough", options={"schema": {"mode": "observed"}}),))
    resolved = {"status": "resolved", "accepted_value": "approved", "accepted_artifact_hash": "b" * 64} if status == "resolved" else {}
    planner_row = _requirement(
        requirement_id="planner-decision",
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term="unknown-decision",
        **resolved,
    )
    proposed = _state(
        nodes=(
            _node(
                plugin="passthrough",
                options={"schema": {"mode": "observed"}, INTERPRETATION_REQUIREMENTS_KEY: [planner_row]},
            ),
        )
    )

    result = call_declared_tool("set_pipeline", deep_thaw(_exact_arguments(proposed).data), previous, _trained_context())

    assert not result.success
    assert result.updated_state is previous
    assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
    assert "unknown-decision" not in result.validation.errors[0].message


def _reconciler_stale_hash_state() -> CompositionState:
    """A committed llm node whose resolved model-choice hash no longer matches.

    Reaching ``reconcile_authoritative_reviews`` at all requires options that
    survive plugin prevalidation (``_prevalidate_transform_for_context`` runs
    first and rejects an llm node missing ``prompt_template`` / ``provider`` /
    ``required_input_fields`` long before reconciliation), so this fixture
    carries a fully valid node and corrupts only the stored review hash.
    """
    model = "bedrock/example.model"
    stale = _requirement(
        requirement_id="model_choice_review:enrich",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:enrich",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash="stale-hash",
    )
    return _state(
        nodes=(
            _node(
                node_id="enrich",
                options={
                    "provider": "bedrock",
                    "model": model,
                    "prompt_template": "Extract the industry from {{ row.company }}",
                    "response_field": "industry",
                    "required_input_fields": ["company"],
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [stale],
                },
            ),
        )
    )


def test_review_reconciliation_failure_names_the_underlying_cause() -> None:
    """A reconciliation rejection must say WHICH invariant failed.

    Session f33fa7c3 (2026-09-01) wedged because every raise inside
    ``reconcile_authoritative_reviews`` — ten distinct causes — collapsed into
    one identical "re-inspect the payload and retry" sentence at the
    ``set_pipeline`` boundary. The planner resubmitted a byte-identical
    payload twice and failed identically: a rejection that cannot name its
    own cause is unrepairable by construction, the same REPAIR_BLIND_REPEAT
    shape as the 2026-08-19 withdrawal.
    """
    previous = _reconciler_stale_hash_state()

    result = call_declared_tool("set_pipeline", deep_thaw(_exact_arguments(previous).data), previous, _trained_context())

    assert not result.success
    assert result.updated_state is previous
    assert result.updated_state.version == previous.version
    assert result.validation.errors[0].error_code == "review_reconciliation_failed"
    # The specific invariant, not just the generic retry instruction.
    assert "hash that does not match the accepted model" in result.validation.errors[0].message, result.validation.errors[0].message
    assert "transform 'enrich'" in result.validation.errors[0].message
    # ...and WHICH requirement drifted. This asserts a server-owned requirement
    # id reaching the planner, which is deliberate and redaction-safe: the id is
    # a pipeline identifier derived from kind + node id, not row content, and
    # the same boundary already returns rejected option KEYS and VALUES from
    # plugin prevalidation (the ``_prevalidate_plugin_options`` messages). Without
    # the id, a pipeline carrying several resolved reviews still leaves the
    # planner guessing which one to re-send.
    assert "model_choice_review:enrich" in result.validation.errors[0].message, result.validation.errors[0].message


def _unwired_vague_term_state() -> CompositionState:
    """The session-4c42a794 shape: pending vague_term, legacy-only placeholder.

    The prompt spells the term as a slug because the legacy placeholder grammar
    is what the planner actually wrote; the requirement keeps the human phrase.
    With a matching pending requirement staged, ``vague_term_wiring_count``
    takes the structured branch and the legacy placeholder no longer counts,
    so the requirement has no resolvable wiring at all.
    """
    return _state(
        nodes=(
            _node(
                node_id="score_lead",
                options={
                    "provider": "bedrock",
                    "model": "bedrock/example.model",
                    "prompt_template": (
                        "Rate the lead using this scoring guide: {{interpretation:lead_quality}} Company: {{ row.company }}"
                    ),
                    "response_field": "lead_score",
                    "required_input_fields": ["company"],
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        _requirement(
                            requirement_id="lead quality:score_lead",
                            kind=InterpretationKind.VAGUE_TERM,
                            user_term="lead quality",
                        )
                    ],
                },
            ),
        )
    )


def test_set_pipeline_rejects_unwired_pending_vague_term() -> None:
    """A staged vague_term with no resolvable wiring must fail closed.

    Session 4c42a794 (2026-09-01): ``set_pipeline`` committed a pending
    vague_term requirement whose only prompt wiring was a legacy
    ``{{interpretation:...}}`` placeholder — a mixed form
    ``vague_term_wiring_count`` counts as 0, because the staged requirement
    disables the legacy fallback and no ``prompt_template_parts``
    ``interpretation_ref`` exists. The review-staging tool rejects exactly
    this shape (sessions.py's ``request_interpretation_review`` guard), but
    ``set_pipeline`` is a second door into the same state and ran no wiring
    check: the committed requirement was approvable but never resolvable, the
    execution gate counted it as pending forever, and Run stayed blocked with
    no card offered.
    """
    previous = _unwired_vague_term_state()

    result = call_declared_tool("set_pipeline", deep_thaw(_exact_arguments(previous).data), previous, _trained_context())

    assert not result.success
    assert result.updated_state is previous
    assert result.validation.errors[0].error_code == "vague_term_unwired"
    # The rejection must name the node and the term so the planner can repair.
    assert "score_lead" in result.validation.errors[0].message, result.validation.errors[0].message
    assert "lead quality" in result.validation.errors[0].message, result.validation.errors[0].message
    # ...and the repair itself: wire a prompt_template_parts interpretation_ref.
    assert "prompt_template_parts" in result.validation.errors[0].message, result.validation.errors[0].message


def test_set_pipeline_accepts_wired_pending_vague_term() -> None:
    """The guard must not overfire: a parts-wired vague_term composes fine.

    This is the legitimate one-shot authoring shape (wiring count exactly 1):
    the pending requirement plus a ``prompt_template_parts``
    ``interpretation_ref`` naming its id. Placeholder spelling is irrelevant
    on this path — the ref matches on requirement id.
    """
    wired = _state(
        nodes=(
            _node(
                node_id="score_lead",
                options={
                    "provider": "bedrock",
                    "model": "bedrock/example.model",
                    "prompt_template": "Rate the lead. Company: {{ row.company }}",
                    PROMPT_TEMPLATE_PARTS_KEY: [
                        {"kind": "text", "text": "Rate the lead using "},
                        {"kind": "interpretation_ref", "requirement_id": "lead quality:score_lead"},
                        {"kind": "text", "text": ". Company: {{ row.company }}"},
                    ],
                    "response_field": "lead_score",
                    "required_input_fields": ["company"],
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        _requirement(
                            requirement_id="lead quality:score_lead",
                            kind=InterpretationKind.VAGUE_TERM,
                            user_term="lead quality",
                        )
                    ],
                },
            ),
        )
    )

    result = call_declared_tool("set_pipeline", deep_thaw(_exact_arguments(wired).data), wired, _trained_context())

    assert result.success, result.data


def _model_choice_states() -> tuple[CompositionState, CompositionState]:
    """A resolved model-choice review plus an untouched tail node, and an
    unrelated-metadata proposal that carries the review forward."""
    model = "bedrock/example.model"
    resolved = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash=model_choice_artifact_hash(model),
    )
    pending = {**resolved, "status": "pending", "event_id": None, "accepted_value": None, "resolved_prompt_template_hash": None}
    tail = _node(node_id="tail", plugin="passthrough", input_name="out", output_name="final")
    previous = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}), tail))
    proposed = replace(
        _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [pending]}), tail)),
        metadata=PipelineMetadata(name="unrelated metadata edit"),
    )
    return previous, proposed


def _digest(state: CompositionState) -> str:
    return sha256(json.dumps(deep_thaw(state.to_dict()), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_reconcile_returns_the_proposed_object_when_nothing_changes() -> None:
    """Identity, so the instance's content-hash memo survives the call.

    Negative control: the pre-fix-14 implementation rebuilt every source and
    node and returned a new object here (``is`` was False, no node shared).
    """
    from elspeth.web.composer.pipeline_proposal import composition_content_hash

    previous, _proposed = _model_choice_states()
    expected_hash = composition_content_hash(previous)

    reconciled = reconcile_authoritative_reviews(previous, previous, turn_start=None)

    assert reconciled is previous
    assert composition_content_hash(reconciled) == expected_hash
    plain = _state(nodes=(_node(plugin="passthrough"),))
    assert reconcile_authoritative_reviews(plain, plain, turn_start=None) is plain


def test_reconcile_returns_a_new_object_and_shares_only_untouched_components_when_a_node_changes() -> None:
    previous, proposed = _model_choice_states()

    reconciled = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert reconciled is not proposed
    assert reconciled.nodes[0] is not proposed.nodes[0]
    assert reconciled.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY][0]["status"] == "resolved"
    assert reconciled.nodes[1] is proposed.nodes[1]
    assert set(reconciled.sources) == set(proposed.sources)
    assert all(reconciled.sources[name] is source for name, source in proposed.sources.items())
    assert reconciled.metadata == proposed.metadata


def test_reconcile_output_matches_the_pre_fix14_implementation() -> None:
    """Pinned values recorded from HEAD ed2b92c0 for the same fixtures."""
    from elspeth.web.composer.pipeline_proposal import composition_content_hash

    previous, proposed = _model_choice_states()
    noop = reconcile_authoritative_reviews(previous, previous, turn_start=None)
    carried = reconcile_authoritative_reviews(previous, proposed, turn_start=None)

    assert composition_content_hash(noop) == "220e4842ad56d1c22347bd60d93d0df56ec7a7e493db7fd8172427b899130046"
    assert composition_content_hash(carried) == "f4ed7faeb9b85df73e16a4d484b778dc1ff8c547da0d08828c8bd7b5fe35525c"
    assert noop.to_dict() == previous.to_dict()
    assert _digest(carried) == _digest(replace(previous, metadata=proposed.metadata))


def test_reconcile_still_judges_review_evidence_when_nothing_changes() -> None:
    """The identity fast path compares the reconciled content; it never skips reconciliation."""
    model = "bedrock/example.model"
    unfit = _requirement(
        requirement_id="model_choice_review:model",
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term="llm_model_choice:model",
        status="resolved",
        draft=model,
        accepted_value=model,
        resolved_prompt_template_hash=model_choice_artifact_hash("bedrock/other.model"),
    )
    state = _state(nodes=(_node(options={"model": model, INTERPRETATION_REQUIREMENTS_KEY: [unfit]}),))

    with pytest.raises(InterpretationReviewIntegrityError, match="hash that does not match the accepted model") as caught:
        reconcile_authoritative_reviews(state, state, turn_start=None)
    assert caught.value.component_id == "model"
    assert caught.value.component_type == "transform"
    assert caught.value.kind is InterpretationKind.LLM_MODEL_CHOICE


@pytest.mark.parametrize(
    ("original", "reconciled"),
    [
        ({"a": 1}, {"a": True}),
        ({"a": 1}, {"a": 1.0}),
        ({"a": 0.0}, {"a": -0.0}),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({"a": [{"x": 1, "y": 2}]}, {"a": [{"y": 2, "x": 1}]}),
        ({"a": [1]}, {"a": [1, 1]}),
        ({"a": None}, {"a": "None"}),
    ],
    ids=["bool-vs-int", "int-vs-float", "signed-zero", "key-order", "nested-key-order", "list-length", "null-vs-text"],
)
def test_reconcile_no_change_comparison_is_exact_not_python_equality(original: dict[str, object], reconciled: dict[str, object]) -> None:
    """Each pair is ``==``-equal or survives into different persisted bytes; neither may count as unchanged."""
    from elspeth.web.interpretation_state import _kept_unless_reconciled_differently

    node = _node(plugin="passthrough", options={**original, "schema": {"mode": "observed"}})
    changed = _kept_unless_reconciled_differently(node, {**reconciled, "schema": node.options["schema"]})
    assert changed is not node
    assert deep_thaw(changed.options) == {**reconciled, "schema": {"mode": "observed"}}
    assert _kept_unless_reconciled_differently(node, dict(node.options)) is node
    assert _kept_unless_reconciled_differently(node, deep_thaw(node.options)) is node
