"""Characterization for the ``set_pipeline`` candidate/settlement boundary.

These tests deliberately exercise the current executor before the candidate
builder is extracted.  They assert public state/result behavior and durable
inline-blob effects, not private control flow.
"""

from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze, deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl, content_hash
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.audit import BufferingRecorder, dispatch_with_audit
from elspeth.web.composer.discovery_cache import serialize_tool_result
from elspeth.web.composer.pipeline_planner import _allowlisted_candidate_feedback
from elspeth.web.composer.pipeline_proposal import composition_content_hash, reviewed_anchor_hash
from elspeth.web.composer.planner_authoring_aids import planner_plugin_contract
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.reviewed_source_authority import resolve_reviewed_source_authority
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec, ValidationEntry, ValidationSummary
from elspeth.web.composer.tools import SetPipelineCandidate, ToolContext, build_set_pipeline_candidate
from elspeth.web.composer.tools import sessions as sessions_tools
from elspeth.web.composer.tools._common import (
    _RejectionOperation,
    _validate_sink_path,
    _validate_source_path,
    normalize_tool_result_validation,
)
from elspeth.web.composer.tools.sources import _options_with_source_blob_review, _resolve_source_blob
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
)
from elspeth.web.plugin_policy.models import (
    PluginAvailability,
    PluginAvailabilitySnapshot,
    PluginId,
    PluginUnavailableReason,
)
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.plugin_policy.validation import (
    PluginPolicyFinding,
    ProfileAwareValidationResult,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, chat_messages_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_fences import fenced_tool_context
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import begin_dispatch, execute_tool
from tests.helpers.web_sources import graph_source, upload_source
from tests.unit.web.composer._probe_lifecycle_helpers import DelegatingPluginManagerDouble
from tests.unit.web.composer.tool_dictionary.drafts import shield_review


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def test_set_pipeline_candidate_contract_is_frozen_and_slots_based() -> None:
    state = _empty_state()
    result = call_declared_tool(
        "set_pipeline",
        _linear_args(Path("/tmp/candidate-contract")),
        state,
        _trained_context(),
    )
    candidate = SetPipelineCandidate(result=result, prepared_inline_blob=None)

    assert candidate.acceptable is True
    with pytest.raises(TypeError):
        vars(candidate)
    with pytest.raises(FrozenInstanceError):
        candidate.prepared_inline_blob = None  # type: ignore[misc]


def test_build_set_pipeline_candidate_constructs_without_publishing(tmp_path: Path) -> None:
    state = _empty_state()

    candidate = build_set_pipeline_candidate(
        _linear_args(tmp_path),
        state,
        _trained_context(data_dir=tmp_path),
    )

    assert candidate.acceptable is True
    assert candidate.prepared_inline_blob is None
    assert candidate.result.updated_state is not state
    assert state == _empty_state()


def _output_presence_args(tmp_path: Path, container: str, options: str) -> Any:
    args = _linear_args(tmp_path)
    if options == "omitted":
        del args["outputs"][0]["options"]
    elif options == "empty":
        args["outputs"][0]["options"] = {}
    if container == "tuple":
        args["outputs"] = tuple(args["outputs"])
    elif container == "deep-freeze":
        args = deep_freeze(args)
        assert type(args["outputs"]) is tuple
        assert type(args["outputs"][0]) is MappingProxyType
    return args


@pytest.mark.parametrize("container", ["list", "tuple", "deep-freeze"])
@pytest.mark.parametrize("options", ["omitted", "empty", "populated"])
def test_output_option_presence_comes_from_admission(tmp_path: Path, container: str, options: str) -> None:
    args = _output_presence_args(tmp_path, container, options)
    state = _empty_state()

    candidate = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path))

    if options == "populated":
        assert candidate.acceptable, candidate.result.validation.errors
        assert candidate.result.updated_state.version == state.version + 1
        return
    assert not candidate.acceptable
    assert candidate.result.updated_state is state
    assert candidate.prepared_inline_blob is None
    assert candidate.prepared_prompt_blobs == ()
    error = candidate.result.validation.errors[0]
    assert (error.error_code, error.rejected_component, error.plugin_identity) == (
        "plugin_options_invalid",
        "output:main",
        ("sink", "json"),
    )
    common = (
        "Invalid options for sink 'json': schema: Field required. Use 'schema: {mode: observed}' to infer types from data, "
        "or provide explicit field definitions with mode (fixed/flexible).\npath: Field required"
    )
    if options == "omitted":
        assert error.message == (
            f"Output 'main': Missing options. Sink 'json' requires option keys: path, schema. Empty options were rejected: {common}"
        )
    else:
        assert error.message == f"Output 'main': {common}"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ("omitted", ["prevalidation", "collision"]),
        ("empty", ["credential", "path", "prevalidation"]),
        ("populated", ["credential", "path", "prevalidation", "collision"]),
    ],
)
def test_frozen_output_keeps_gate_order_for_its_admitted_presence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: str, expected: list[str]
) -> None:
    events: list[str] = []

    def observe(label: str, original: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if label != "credential" or kwargs.get("component_type") == "output":
                events.append(label)
            return original(*args, **kwargs)

        return call

    monkeypatch.setattr(sessions_tools, "_prevalidate_sink", observe("prevalidation", sessions_tools._prevalidate_sink))
    monkeypatch.setattr(
        sessions_tools,
        "validate_composer_file_sink_collision_policy",
        observe("collision", sessions_tools.validate_composer_file_sink_collision_policy),
    )
    monkeypatch.setattr(
        sessions_tools,
        "_candidate_credential_wiring_contract_failure",
        observe("credential", sessions_tools._candidate_credential_wiring_contract_failure),
    )
    monkeypatch.setattr(sessions_tools, "_validate_sink_path", observe("path", sessions_tools._validate_sink_path))
    args = _output_presence_args(tmp_path, "deep-freeze", options)
    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable is (options == "populated")
    assert events == expected


def test_omitted_on_error_refuses_transform_aggregation_and_gate(tmp_path: Path) -> None:
    transform_args = _linear_args(tmp_path)
    del transform_args["nodes"][0]["on_error"]
    candidate = build_set_pipeline_candidate(transform_args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable is False
    assert not candidate.result.updated_state.nodes
    assert candidate.result.validation.errors[0].error_code == "failure_route_required"

    aggregation_args = _aggregation_args(tmp_path)
    del aggregation_args["nodes"][0]["on_error"]
    candidate = build_set_pipeline_candidate(aggregation_args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable is False
    assert not candidate.result.updated_state.nodes
    assert candidate.result.validation.errors[0].error_code == "failure_route_required"

    gate_args = _gate_args(tmp_path)
    del gate_args["nodes"][0]["on_error"]
    candidate = build_set_pipeline_candidate(gate_args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable is False
    assert not candidate.result.updated_state.nodes
    assert candidate.result.validation.errors[0].error_code == "failure_route_required"


def test_rejected_candidate_reports_only_the_real_error_not_stale_state(tmp_path: Path) -> None:
    """elspeth-e89e6bf47a: a candidate with valid source/outputs whose llm node
    omits ``provider`` is rejected with ``plugin_options_invalid`` alone — not
    the empty pre-mutation state's ``no_source_configured`` /
    ``no_sinks_configured``, which misroute repair loops on the raw-result
    surfaces (freeform chat tool messages, composer MCP responses).
    """
    args = _linear_args(tmp_path)
    args["nodes"] = [
        {
            "id": "enrich",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        }
    ]
    args["edges"] = [
        {
            "id": "source_to_enrich",
            "from_node": "source",
            "to_node": "enrich",
            "edge_type": "on_success",
            "label": None,
        }
    ]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))
    result = candidate.result

    assert candidate.acceptable is False
    assert result.validation.errors[0].error_code == "plugin_options_invalid"
    assert [entry.component for entry in result.validation.errors] == ["rejected_mutation"]
    assert [entry.error_code for entry in result.validation.errors] == ["plugin_options_invalid"]


def test_replacement_reports_each_dangling_edge_once_without_its_unknown_endpoints(tmp_path: Path) -> None:
    args = _linear_args(tmp_path)
    args["edges"] = [
        {"id": "left", "from_node": "unknown_origin", "to_node": "unknown_target", "edge_type": "on_success"},
        {"id": "right", "from_node": "source", "to_node": "unknown_target", "edge_type": "on_success"},
    ]
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path)).result
    assert result.success is False
    assert result.updated_state is state
    assert [(entry.error_code, entry.rejected_component) for entry in result.validation.errors] == [
        ("edge_unknown_node", "edge:left"),
        ("edge_unknown_node", "edge:right"),
    ]
    for entry in result.validation.errors:
        assert "unknown_origin" not in entry.message
        assert "unknown_target" not in entry.message


def test_blob_binding_context_refusal_does_not_report_saved_graph_errors(tmp_path: Path) -> None:
    args = _linear_args(tmp_path)
    args["source"]["blob_id"] = "11111111-1111-4111-8111-111111111111"
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path)).result
    assert result.updated_state is state
    assert result.affected_nodes == ()
    assert result.prior_validation is None
    assert [(entry.error_code, entry.rejected_component) for entry in result.validation.errors] == [
        ("source_binding_context_unavailable", "source")
    ]
    assert "validation_delta" not in result.to_dict()


@pytest.mark.parametrize("surface", ["source", "named_source", "connected_source", "sink"])
def test_candidate_path_refusals_keep_server_roots_out_of_tool_history_and_planner(tmp_path: Path, surface: str) -> None:
    private_root = tmp_path / "NON-AUTHORED-SERVER-ROOT-CANARY"
    context = _trained_context(data_dir=private_root)
    args = _linear_args(private_root)
    escaped_path = "/outside-session/authored-path"
    if surface == "connected_source":
        # A genuine upload under a different data root reaches the folder check.
        engine, session_id, _ = _session_with_user_message()
        blob = asyncio.run(upload_source(engine, tmp_path, session_id))
        context = replace(context, session_engine=engine, session_id=session_id)
        args["source"].update(plugin="csv", options={"schema": {"mode": "observed"}}, blob_id=str(blob.id))
        raw_message = _validate_source_path({"path": blob.storage_path, "blob_ref": str(blob.id)}, str(private_root), session_id=session_id)
        code, subject = "source_path_policy_invalid", "source"
    elif surface in {"source", "named_source"}:
        args["source"].update(plugin="csv", options={"path": escaped_path, "schema": {"mode": "observed"}})
        raw_message = _validate_source_path(args["source"]["options"], str(private_root), session_id="test-session")
        code, subject = "source_path_policy_invalid", "source"
        if surface == "named_source":
            args["sources"] = {"primary": args.pop("source")}
            args["edges"][0]["from_node"] = "source:primary"
            subject = "source:primary"
    else:
        args["outputs"][0]["options"]["path"] = escaped_path
        raw_message = _validate_sink_path(args["outputs"][0]["options"], str(private_root), session_id="test-session")
        code, subject = "sink_path_policy_invalid", "output:main"
    assert raw_message is not None
    if surface in {"sink", "connected_source"}:
        assert str(private_root) in raw_message
    else:
        assert "set_source_from_blob" in raw_message
        assert str(private_root) not in raw_message
    assert "NON-AUTHORED-SERVER-ROOT-CANARY" not in str(args)
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, context).result
    assert result.updated_state is state
    assert result.affected_nodes == ()
    assert [(entry.error_code, entry.rejected_component) for entry in result.validation.errors] == [(code, subject)]
    ordinary_response = result.to_dict()
    ordinary_history_content = serialize_tool_result(result)
    assert "NON-AUTHORED-SERVER-ROOT-CANARY" not in str(ordinary_response)
    assert "NON-AUTHORED-SERVER-ROOT-CANARY" not in ordinary_history_content
    assert "session" in result.validation.errors[0].message
    assert "Use" in result.validation.errors[0].message
    feedback = _allowlisted_candidate_feedback(result)
    projected = feedback["validation"]["errors"][0]
    assert projected["error_code"] == code
    assert "detail" not in projected
    assert projected["suggested_fix"]
    assert "NON-AUTHORED-SERVER-ROOT-CANARY" not in str(feedback)


def test_authored_plugin_option_detail_remains_useful(tmp_path: Path) -> None:
    args = _linear_args(tmp_path)
    args["nodes"][0]["options"]["AUTHORED-OPTION-CANARY"] = "unsupported"
    context = _trained_context(data_dir=tmp_path)
    result = build_set_pipeline_candidate(args, _empty_state(), context).result
    projected = _allowlisted_candidate_feedback(
        result,
        plugin_contract_resolver=lambda kind, name: planner_plugin_contract(context.catalog.get_schema(kind, name)).to_dict(),
    )["validation"]["errors"][0]
    assert projected["error_code"] == "plugin_options_invalid"
    assert "AUTHORED-OPTION-CANARY" in projected["detail"]
    assert projected["plugin_contracts"]


@pytest.mark.parametrize(
    ("queries", "pool_size", "retry_seconds", "accepted"),
    [
        (True, 1, None, True),
        (True, 1, 30, True),
        (True, 1, 31, True),
        (True, 1, 3600, True),
        (True, 1, 3601, False),
        (True, 2, None, True),
        (True, 2, 3601, False),
        (False, 1, 31, True),
        (False, 1, 3601, False),
    ],
)
def test_candidate_uses_the_llm_retry_limit_for_every_query_mode(
    tmp_path: Path, queries: bool, pool_size: int, retry_seconds: int | None, accepted: bool
) -> None:
    args = _structured_llm_args(tmp_path)
    options = args["nodes"][0]["options"]
    options["pool_size"] = pool_size
    if not queries:
        del options["queries"]
    if retry_seconds is not None:
        options["max_capacity_retry_seconds"] = retry_seconds
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path)).result
    assert result.success is accepted, result.validation.errors
    if not accepted:
        assert result.updated_state is state
        assert result.affected_nodes == ()
        assert [(entry.error_code, entry.rejected_component) for entry in result.validation.errors] == [
            ("plugin_options_invalid", "node:classify")
        ]
        message = result.validation.errors[0].message
        assert "max_capacity_retry_seconds" in message
        assert "less than or equal to 3600" in message


def test_bound_source_refusal_keeps_the_actual_request_policy_reason(tmp_path: Path) -> None:
    engine, session_id, _message_id = _session_with_user_message()
    service = BlobServiceImpl(engine, tmp_path)
    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.CREATE) as operation_context:
        blob = asyncio.run(
            service.create_blob(
                UUID(session_id), "input.csv", b"name\nAda\n", "text/csv", session_operation_context=operation_context, origin=UserRequest()
            )
        )
    context = replace(_blocked_context(PluginId("source", "csv"), data_dir=tmp_path), session_engine=engine, session_id=session_id)
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", options={"schema": {"mode": "observed"}}, blob_id=str(blob.id))
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, context).result
    assert result.updated_state is state
    assert [(entry.error_code, entry.rejected_component, entry.plugin_identity) for entry in result.validation.errors] == [
        ("plugin_not_enabled", "source", None)
    ]
    assert "not turned on" in result.validation.errors[0].message


@pytest.mark.parametrize("operation", [_RejectionOperation.CANDIDATE, _RejectionOperation.SAVED_GRAPH])
def test_blob_resolver_policy_unavailability_does_not_probe_schema(tmp_path: Path, operation: _RejectionOperation) -> None:
    engine, session_id, _message_id = _session_with_user_message()
    service = BlobServiceImpl(engine, tmp_path)
    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.CREATE) as operation_context:
        blob = asyncio.run(
            service.create_blob(
                UUID(session_id), "input.csv", b"name\nAda\n", "text/csv", session_operation_context=operation_context, origin=UserRequest()
            )
        )
    context = _blocked_context(PluginId("source", "csv"), data_dir=tmp_path)
    snapshot = replace(
        context.plugin_snapshot,
        unavailable=(PluginAvailability(PluginId("source", "csv"), PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING),),
    )
    context = replace(
        context,
        catalog=PolicyCatalogView(create_catalog_service(), snapshot, MagicMock(spec=OperatorProfileRegistry)),
        plugin_snapshot=snapshot,
        session_engine=engine,
        session_id=session_id,
    )
    state = _empty_state()
    with patch.object(PolicyCatalogView, "get_schema", autospec=True, side_effect=AssertionError("policy must precede schema")) as schema:
        result = _resolve_source_blob(
            blob_id=str(blob.id),
            explicit_plugin="csv",
            caller_options={"schema": {"mode": "observed"}},
            rejection_operation=operation,
            on_validation_failure="discard",
            state=state,
            context=context,
            session_engine=engine,
            session_id=session_id,
        )
    schema.assert_not_called()
    assert result.updated_state is state
    assert result.affected_nodes == ()
    assert result.validation.errors[0].error_code == "plugin_unavailable"
    assert result.validation.errors[0].plugin_identity is None
    if operation is _RejectionOperation.SAVED_GRAPH:
        assert result.validation.errors[1:] == state.validate().errors
    else:
        assert len(result.validation.errors) == 1
    assert Path(blob.storage_path).read_bytes() == b"name\nAda\n"


@pytest.mark.parametrize("operation", [_RejectionOperation.CANDIDATE, _RejectionOperation.SAVED_GRAPH])
@pytest.mark.parametrize("failure_type", [ValueError, KeyError])
def test_admitted_blob_source_schema_failure_propagates_without_effects(
    tmp_path: Path, operation: _RejectionOperation, failure_type: type[Exception]
) -> None:
    engine, session_id, _message_id = _session_with_user_message()
    service = BlobServiceImpl(engine, tmp_path)
    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.CREATE) as operation_context:
        blob = asyncio.run(
            service.create_blob(
                UUID(session_id), "input.csv", b"name\nAda\n", "text/csv", session_operation_context=operation_context, origin=UserRequest()
            )
        )
    context = _trained_context(data_dir=tmp_path, session_engine=engine, session_id=session_id)
    state = _empty_state()
    before = state.to_dict()
    failure = failure_type("admitted schema owner failure")
    with (
        patch.object(PolicyCatalogView, "get_schema", autospec=True, side_effect=failure) as schema,
        pytest.raises(failure_type, match="admitted schema owner failure") as raised,
    ):
        _resolve_source_blob(
            blob_id=str(blob.id),
            explicit_plugin="csv",
            caller_options={"schema": {"mode": "observed"}},
            rejection_operation=operation,
            on_validation_failure="discard",
            state=state,
            context=context,
            session_engine=engine,
            session_id=session_id,
        )
    assert raised.value is failure
    schema.assert_called_once_with(context.catalog, "source", "csv")
    assert state.to_dict() == before
    assert Path(blob.storage_path).read_bytes() == b"name\nAda\n"


def test_postbuilder_inline_quota_refusal_has_no_candidate_effects(tmp_path: Path) -> None:
    engine, session_id, message_id = _session_with_user_message()
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", options={"schema": {"mode": "observed"}})
    args["source"]["inline_blob"] = {"filename": "data.csv", "mime_type": "text/csv", "content": "name,score\nada,42\n"}
    args["outputs"][0]["options"]["path"] = str(tmp_path / "outputs" / session_id / "result.json")
    state = _empty_state()
    context = _trained_context(
        data_dir=tmp_path,
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content="Use this CSV: name,score\nada,42\n",
        composer_model_identifier="test-model",
        composer_model_version="test-model-version",
        composer_provider="test-provider",
        composer_skill_hash="a" * 64,
        tool_arguments_hash="b" * 64,
    )
    with fenced_operation_context(engine, session_id) as operation:
        result = call_declared_tool(
            "set_pipeline",
            args,
            state,
            replace(
                context,
                max_blob_storage_per_session_bytes=1,
                session_operation_context=operation,
                session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            ),
        )
    assert result.updated_state is state
    assert result.updated_state.version == state.version
    assert result.affected_nodes == ()
    assert result.prior_validation is None
    assert [(entry.error_code, entry.rejected_component) for entry in result.validation.errors] == [("blob_quota_exceeded", "source")]
    assert "validation_delta" not in result.to_dict()


@pytest.mark.parametrize(
    ("sources", "expected_container", "expects_blob_advice", "expects_round_trip_gap"),
    [
        pytest.param(
            {
                "source": SourceSpec(
                    plugin="csv",
                    on_success="rows",
                    options={"path": "inputs/orders.csv", "schema": {"mode": "observed"}},
                    on_validation_failure="discard",
                )
            },
            "`source` configuration",
            False,
            False,
            id="singular-plugin-backed",
        ),
        pytest.param(
            {
                "orders": SourceSpec(
                    plugin="csv",
                    on_success="rows",
                    options={"path": "inputs/orders.csv", "schema": {"mode": "observed"}},
                    on_validation_failure="discard",
                )
            },
            "named `sources` map",
            False,
            False,
            id="named-plugin-backed",
        ),
        pytest.param(
            {
                "source": SourceSpec(
                    plugin="csv",
                    on_success="rows",
                    options={
                        "path": "blobs/session/orders.csv",
                        "blob_ref": "11111111-1111-4111-8111-111111111111",
                        "mode": "bind_source",
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                )
            },
            "`source` configuration",
            True,
            False,
            id="singular-blob-bound",
        ),
        pytest.param(
            {
                "orders": SourceSpec(
                    plugin="csv",
                    on_success="rows",
                    options={
                        "path": "blobs/session/orders.csv",
                        "blob_ref": "11111111-1111-4111-8111-111111111111",
                        "mode": "bind_source",
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                )
            },
            "named `sources` map",
            True,
            False,
            id="named-blob-backed",
        ),
        pytest.param(
            {"orders": SourceSpec(plugin="csv", on_success="rows", options={"mode": "bind_source"}, on_validation_failure="discard")},
            "named `sources` map",
            False,
            True,
            id="named-missing-identity-round-trip-unavailable",
        ),
        pytest.param(
            {
                "orders": SourceSpec(
                    plugin="csv",
                    on_success="order_rows",
                    options={
                        "path": "blobs/session/orders.csv",
                        "blob_ref": "11111111-1111-4111-8111-111111111111",
                        "mode": "bind_source",
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "customers": SourceSpec(
                    plugin="csv",
                    on_success="customer_rows",
                    options={"path": "inputs/customers.csv", "schema": {"mode": "observed"}},
                    on_validation_failure="discard",
                ),
            },
            "named `sources` map",
            True,
            False,
            id="multiple-sources-with-blob",
        ),
    ],
)
def test_no_source_internal_defense_uses_prior_source_shape_for_repair_guidance(
    monkeypatch: pytest.MonkeyPatch,
    sources: dict[str, SourceSpec],
    expected_container: str,
    expects_blob_advice: bool,
    expects_round_trip_gap: bool,
) -> None:
    """The handler's defensive branch stays accurate behind schema admission."""
    validated_without_source = sessions_tools.SetPipelineArgumentsModel.model_construct(
        source=None,
        sources=None,
        nodes=[],
        edges=[],
        outputs=[],
        metadata=None,
    )
    monkeypatch.setattr(
        sessions_tools.SetPipelineArgumentsModel,
        "model_validate",
        classmethod(lambda cls, value: validated_without_source),
    )
    state = CompositionState(
        sources=sources,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )

    candidate = build_set_pipeline_candidate(
        {"nodes": [], "edges": [], "outputs": []},
        state,
        _trained_context(),
    )

    error = candidate.result.validation.errors[0].message
    assert expected_container in error
    assert ("blob_id" in error) is expects_blob_advice
    assert ("inline_blob" in error) is (expects_blob_advice and set(sources) == {"source"})
    if expects_blob_advice and set(sources) != {"source"}:
        assert "sources.<name>.blob_id" in error
    if expects_round_trip_gap:
        assert error == (
            "set_pipeline requires exactly one non-null source or sources object. "
            "This tool is a full replacement; omission or null never keeps existing source configuration. "
            "The existing named `sources` map cannot be represented as lossless set_pipeline arguments: "
            "get_pipeline_state(component='set_pipeline_arguments') returns error_code `round_trip_unavailable`. "
            "Inspect the current configuration with get_pipeline_state(component='source'); do not fabricate source fields "
            "or blob identities, and do not rebind any source. If the requested change is limited to existing source options, "
            "use patch_source_options with the current source_name; use the matching narrow patch tool for node/output-only "
            "changes. For a true full rebuild, surface the `round_trip_unavailable` gap and stop instead of guessing."
        )
        assert "Re-supply the complete existing" not in error
    else:
        assert "complete existing" in error
        assert "round_trip_unavailable" not in error
        assert "get_pipeline_state(component='set_pipeline_arguments')" in error
        assert "get_pipeline_state(component='source')" not in error


def _trained_context(*, data_dir: Path | None = None, **kwargs: Any) -> ToolContext:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    if data_dir is not None and "session_id" not in kwargs:
        kwargs["session_id"] = "test-session"
    return ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
        data_dir=None if data_dir is None else str(data_dir),
        **kwargs,
    )


def _blocked_context(plugin_id: PluginId, *, data_dir: Path) -> ToolContext:
    catalog = create_catalog_service()
    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="candidate-characterization-restricted",
        principal_scope="local:candidate-characterization",
        available=unrestricted.available - {plugin_id},
        unavailable=(PluginAvailability(plugin_id, PluginUnavailableReason.NOT_AUTHORIZED),),
        selected=unrestricted.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="candidate-characterization-generation",
    )
    return ToolContext(
        catalog=PolicyCatalogView(catalog, snapshot, MagicMock(spec=OperatorProfileRegistry)),
        plugin_snapshot=snapshot,
        data_dir=str(data_dir),
        session_id="test-session",
    )


class _ProfileRejectingCatalog(PolicyCatalogView):
    """Real catalog projection with one deterministic profile finding."""

    def validate_composition_state(self, state: CompositionState) -> ProfileAwareValidationResult:
        findings = ()
        if state.nodes:
            findings = (
                PluginPolicyFinding(
                    stage="operator_profile_options",
                    component_id="profile_prevalidation",
                    component_type="transform",
                    error_code="profile_unavailable",
                    message="The requested operator profile is unavailable.",
                ),
            )
        return ProfileAwareValidationResult(
            authored_state=state,
            executable_state=state,
            policy_findings=findings,
            validation=state.validate(),
        )


def _profile_rejecting_context(*, data_dir: Path) -> ToolContext:
    full = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(full)
    catalog = _ProfileRejectingCatalog(full, snapshot, MagicMock(spec=OperatorProfileRegistry))
    return ToolContext(catalog=catalog, plugin_snapshot=snapshot, data_dir=str(data_dir), session_id="test-session")


class _FinalValidationRejectingCatalog(PolicyCatalogView):
    """Request catalog whose whole-state validation rejects one valid graph."""

    validated_states: list[CompositionState]

    def validate_composition_state(self, state: CompositionState) -> ProfileAwareValidationResult:
        self.validated_states.append(state)
        raw = state.validate()
        if raw.is_valid and state.metadata.name == "final-profile-reject":
            validation = ValidationSummary(
                is_valid=False,
                errors=(
                    ValidationEntry(
                        component="policy:final",
                        message="The request-scoped profile rejects this complete composition.",
                        severity="high",
                        error_code="profile_complete_state_rejected",
                    ),
                ),
                warnings=raw.warnings,
                suggestions=raw.suggestions,
                edge_contracts=raw.edge_contracts,
                semantic_contracts=raw.semantic_contracts,
            )
        else:
            validation = raw
        return ProfileAwareValidationResult(
            authored_state=state,
            executable_state=state,
            policy_findings=(),
            validation=validation,
        )


def _final_validation_rejecting_context(*, data_dir: Path) -> tuple[ToolContext, _FinalValidationRejectingCatalog]:
    full = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(full)
    catalog = _FinalValidationRejectingCatalog.for_trained_operator(full, snapshot)
    catalog.validated_states = []
    return (
        ToolContext(catalog=catalog, plugin_snapshot=snapshot, data_dir=str(data_dir), session_id="test-session"),
        catalog,
    )


def _file_options(path: Path) -> dict[str, Any]:
    return {
        "path": str(path),
        "schema": {"mode": "observed"},
        "mode": "write",
        "collision_policy": "auto_increment",
    }


def _linear_args(tmp_path: Path) -> dict[str, Any]:
    return {
        "source": graph_source(),
        "nodes": [
            {
                "id": "copy",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        ],
        "edges": [
            {
                "id": "source_to_copy",
                "from_node": "source",
                "to_node": "copy",
                "edge_type": "on_success",
                "label": None,
            }
        ],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": _file_options(Path("outputs/result.jsonl")) | {"format": "jsonl"},
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "linear"},
    }


@pytest.mark.parametrize("named_sources", [False, True])
def test_uploaded_observed_guarantee_rejection_has_repair_guidance(tmp_path: Path, named_sources: bool) -> None:
    from elspeth.web.composer.pipeline_planner import _allowlisted_candidate_feedback
    from elspeth.web.composer.tools.generation import build_validation_guidance

    args = _linear_args(tmp_path)
    args["source"]["options"]["schema"]["guaranteed_fields"] = ["case_study"]
    if named_sources:
        args["sources"] = {"source": args.pop("source")}
    state = _empty_state()
    result = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path)).result

    assert result.success is False
    assert result.updated_state is state
    assert result.validation.errors[0].error_code == "source_data_contract_required"
    guidance = build_validation_guidance(entry.error_code for entry in result.validation.errors)
    assert guidance is not None
    fix = guidance["codes"]["source_data_contract_required"]["suggested_fix"]
    assert "guaranteed_fields" in fix
    assert "request_interpretation_review" in fix
    assert "flexible" in fix and "fields" in fix
    feedback = _allowlisted_candidate_feedback(result)
    assert feedback["validation"]["errors"][0]["error_code"] == "source_data_contract_required"
    assert feedback["validation"]["errors"][0]["suggested_fix"] == fix


@pytest.mark.parametrize("named_sources", [False, True])
def test_full_pipeline_replacement_does_not_borrow_stored_schema_fields(tmp_path: Path, named_sources: bool) -> None:
    stored = SourceSpec(
        plugin="csv",
        on_success="rows",
        options={"path": str(tmp_path / "old.csv"), "schema": {"mode": "flexible", "fields": ["case_study: str"]}},
        on_validation_failure="discard",
    )
    state = replace(_empty_state(), source=stored)
    args = _linear_args(tmp_path)
    args["source"]["options"]["schema"] = {"mode": "observed", "guaranteed_fields": ["case_study"]}
    if named_sources:
        args["sources"] = {"source": args.pop("source")}

    result = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path)).result

    assert result.success is False
    assert result.updated_state is state
    assert result.validation.errors[0].error_code == "source_data_contract_required"


def _reviewed_source_harness(tmp_path: Path) -> tuple[Any, str, str, Any]:
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="review-owner")
    first_session = str(uuid4())
    second_session = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for session_id in (first_session, second_session):
            conn.execute(
                insert(sessions_table).values(
                    id=session_id,
                    user_id="review-owner",
                    auth_provider_type="local",
                    title="reviewed source authority",
                    created_at=now,
                    updated_at=now,
                )
            )
    service = BlobServiceImpl(engine, tmp_path)
    with fenced_operation_context(engine, first_session, operation_kind=SessionOperationKind.CREATE) as first_context:
        first_blob = asyncio.run(
            service.create_blob(
                UUID(first_session),
                "first.csv",
                _FIRST_REVIEWED_BLOB_CONTENT,
                "text/csv",
                session_operation_context=first_context,
                origin=UserRequest(),
            )
        )
    with fenced_operation_context(engine, second_session, operation_kind=SessionOperationKind.CREATE) as second_context:
        second_blob = asyncio.run(
            service.create_blob(
                UUID(second_session),
                "second.csv",
                b"name,score\nGrace,99\n",
                "text/csv",
                session_operation_context=second_context,
                origin=UserRequest(),
            )
        )
    return engine, first_session, second_session, (first_blob, second_blob)


_FIRST_REVIEWED_BLOB_CONTENT = b"name,score\nAda,42\n"


def _reviewed_source_facts(
    *,
    blob_id: str,
    source_name: str = "source",
    path: str | None = None,
    authoring_content_hash: str | None = None,
) -> dict[str, Any]:
    stable_id = str(uuid4())
    return {
        "source_order": [stable_id],
        "reviewed_sources": {
            stable_id: {
                "name": source_name,
                "plugin": "csv",
                "options": _options_with_source_blob_review(
                    {
                        "path": path if path is not None else f"blob:{blob_id}",
                        "blob_ref": blob_id,
                        "schema": {"mode": "observed"},
                        SOURCE_AUTHORING_KEY: {
                            "modality": "llm_generated",
                            # The content-identity binding verifies this pin
                            # against the live blob row, so it must be the real
                            # hash of the harness blob's bytes.
                            "content_hash": (
                                authoring_content_hash if authoring_content_hash is not None else content_hash(_FIRST_REVIEWED_BLOB_CONTENT)
                            ),
                            "review_event_id": None,
                            "resolved_kind": None,
                        },
                    },
                    mime_type="text/csv",
                    content=_FIRST_REVIEWED_BLOB_CONTENT.decode("utf-8"),
                ),
                "observed_columns": ["name", "score"],
                "sample_rows": [{"name": "Ada", "score": 42}],
                "on_validation_failure": "discard",
            }
        },
        "output_order": [],
        "reviewed_outputs": {},
    }


def _named_reviewed_pipeline(tmp_path: Path, facts: dict[str, Any]) -> dict[str, Any]:
    pipeline = _linear_args(tmp_path)
    source = pipeline.pop("source")
    reviewed = next(iter(facts["reviewed_sources"].values()))
    source.update(
        {
            "plugin": reviewed["plugin"],
            "options": deepcopy(reviewed["options"]),
            "on_validation_failure": reviewed["on_validation_failure"],
        }
    )
    pipeline["sources"] = {reviewed["name"]: source}
    return pipeline


def test_reviewed_source_authority_rejects_non_mapping_reviewed_sources() -> None:
    """Present-but-malformed reviewed_sources is corruption, not absence."""
    facts = {"reviewed_sources": "not-a-mapping"}
    with pytest.raises(AuditIntegrityError, match="reviewed_sources must be a mapping"):
        resolve_reviewed_source_authority(
            engine=None,
            session_id="session",
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
        )


def test_reviewed_source_authority_returns_none_for_absent_reviewed_sources() -> None:
    facts: dict[str, object] = {"other": "facts"}
    assert (
        resolve_reviewed_source_authority(
            engine=None,
            session_id="session",
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
        )
        is None
    )


def test_authoring_content_hash_rejects_non_mapping_authoring_metadata() -> None:
    from elspeth.web.composer.reviewed_source_authority import _authoring_content_hash
    from elspeth.web.interpretation_state import SOURCE_AUTHORING_KEY

    with pytest.raises(AuditIntegrityError, match="source authoring metadata must be a mapping"):
        _authoring_content_hash({SOURCE_AUTHORING_KEY: "bad"}, stable_id="s1")


def test_reviewed_source_authority_resolves_only_ready_owned_current_anchor(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _reviewed_source_facts(blob_id=str(blob.id))
    anchor = reviewed_anchor_hash(facts)

    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=anchor,
    )

    assert authority is not None
    assert authority.session_id == session_id
    assert authority.reviewed_anchor_hash == anchor
    assert authority.verified_blob_paths == {f"blob:{blob.id}": blob.storage_path}


@pytest.mark.parametrize(
    "failure",
    ["missing", "altered_uuid", "cross_session", "non_ready", "wrong_owner", "anchor_drift"],
)
def test_reviewed_source_authority_rejects_unverified_blob_custody(tmp_path: Path, failure: str) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    first_blob, second_blob = blobs
    selected_blob_id = str(first_blob.id)
    user_id = "review-owner"
    if failure in {"missing", "altered_uuid"}:
        selected_blob_id = str(uuid4())
    elif failure == "cross_session":
        selected_blob_id = str(second_blob.id)
    elif failure == "non_ready":
        with engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == str(first_blob.id)).values(status="pending"))
    elif failure == "wrong_owner":
        user_id = "different-user"
    facts = _reviewed_source_facts(blob_id=selected_blob_id)
    expected_anchor = reviewed_anchor_hash(facts)
    if failure == "anchor_drift":
        expected_anchor = "f" * 64

    with pytest.raises(AuditIntegrityError):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id=user_id,
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=expected_anchor,
        )


def test_reviewed_source_authority_rechecks_ready_status_at_accept_time(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _reviewed_source_facts(blob_id=str(blob.id))
    anchor = reviewed_anchor_hash(facts)
    assert (
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=anchor,
        )
        is not None
    )

    with engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.id == str(blob.id)).values(status="error"))

    with pytest.raises(AuditIntegrityError, match="not ready"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=anchor,
        )


@pytest.mark.parametrize("raw_path_kind", ("alternate", "other_session"))
def test_reviewed_source_authority_rejects_raw_path_not_bound_to_same_owned_blob(
    tmp_path: Path,
    raw_path_kind: str,
) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    first_blob, second_blob = blobs
    raw_path = "/etc/looks-reviewed.csv" if raw_path_kind == "alternate" else second_blob.storage_path
    facts = _reviewed_source_facts(blob_id=str(first_blob.id), path=raw_path)

    with pytest.raises(AuditIntegrityError, match="storage path"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
        )


def test_reviewed_source_authority_checks_owner_without_recognized_blob(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    facts = _reviewed_source_facts(blob_id=str(blobs[0].id))
    options = next(iter(facts["reviewed_sources"].values()))["options"]
    options.pop("path")
    options.pop("blob_ref")

    with pytest.raises(AuditIntegrityError, match="owned by the current user session"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="different-user",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
        )


def test_exact_reviewed_non_blob_path_remains_subject_to_candidate_path_policy(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    reviewed_path = str(tmp_path / "blobs" / session_id / "operator-reviewed.csv")
    facts = _reviewed_source_facts(blob_id=str(blobs[0].id), path=reviewed_path)
    options = next(iter(facts["reviewed_sources"].values()))["options"]
    options.pop("blob_ref")

    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )
    candidate = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert authority is not None
    assert authority.verified_blob_paths == {}
    assert not candidate.acceptable
    assert not candidate.result.updated_state.sources
    (error,) = candidate.result.validation.errors
    assert error.error_code == "source_path_policy_invalid"
    assert "set_source_from_blob" in error.message


def test_exact_owned_raw_storage_path_remains_private_executable_authority(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _reviewed_source_facts(blob_id=str(blob.id), path=blob.storage_path)
    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )

    candidate = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert authority is not None
    assert authority.verified_blob_paths == {}
    assert candidate.acceptable is True, candidate.result.to_dict()
    assert candidate.result.updated_state.sources["source"].options["path"] == blob.storage_path
    (review,) = candidate.result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert review["status"] == "pending"
    assert review["draft"] == _FIRST_REVIEWED_BLOB_CONTENT.decode("utf-8")


def test_exact_reviewed_source_authority_allows_private_blob_resolution(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _reviewed_source_facts(blob_id=str(blob.id))
    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )

    candidate = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert candidate.acceptable is True, candidate.result.to_dict()
    assert candidate.result.updated_state.sources["source"].options["path"] == blob.storage_path


def test_reviewed_source_rehydrates_trusted_options_and_runs_b_before_plugin_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    facts = _reviewed_source_facts(blob_id=str(blobs[0].id))
    reviewed = next(iter(facts["reviewed_sources"].values()))
    reviewed["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "id": "duplicate-review-id",
            "kind": "vague_term",
            "user_term": "alpha",
            "draft": "sk-sensitive-reviewed-source",
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        },
        {
            "id": "duplicate-review-id",
            "kind": "pipeline_decision",
            "user_term": "beta",
            "draft": "second draft",
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        },
    ]
    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )

    # Scoped to the SOURCE's own plugin validation: since a rejected component
    # no longer stops the node and output sections (elspeth-4fad98a453), a
    # blanket stub would fire on the unrelated transform node and prove
    # nothing about this ordering.
    real_validate_plugin_name = sessions_tools._validate_plugin_name

    def _source_plugin_validation_must_not_run(context: Any, kind: str, plugin_name: str) -> Any:
        if kind == "source":
            raise AssertionError("source plugin validation ran before canonical invariant B")
        return real_validate_plugin_name(context, kind, plugin_name)

    monkeypatch.setattr(sessions_tools, "_validate_plugin_name", _source_plugin_validation_must_not_run)
    candidate = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert candidate.acceptable is False
    assert candidate.result.validation.errors[0].error_code == "interpretation_requirements_invalid"
    assert "sk-sensitive-reviewed-source" not in candidate.result.validation.errors[0].message


@pytest.mark.parametrize("mutation", ["name", "plugin", "options", "failure_policy"])
def test_reviewed_source_authority_requires_every_candidate_field_to_match(tmp_path: Path, mutation: str) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _reviewed_source_facts(blob_id=str(blob.id))
    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )
    pipeline = _named_reviewed_pipeline(tmp_path, facts)
    source = pipeline["sources"].pop("source")
    source_name = "source"
    if mutation == "name":
        source_name = "other"
    elif mutation == "plugin":
        source["plugin"] = "json"
    elif mutation == "options":
        source["options"][SOURCE_AUTHORING_KEY]["content_hash"] = "b" * 64
    else:
        source["on_validation_failure"] = "fail"
    pipeline["sources"][source_name] = source

    candidate = build_set_pipeline_candidate(
        pipeline,
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert candidate.acceptable is False


def test_generic_cross_session_and_filesystem_callers_cannot_reuse_reviewed_authority(tmp_path: Path) -> None:
    engine, session_id, other_session, blobs = _reviewed_source_harness(tmp_path)
    first_blob, second_blob = blobs
    facts = _reviewed_source_facts(blob_id=str(first_blob.id))
    pipeline = _named_reviewed_pipeline(tmp_path, facts)

    generic = build_set_pipeline_candidate(
        pipeline,
        _empty_state(),
        _trained_context(data_dir=tmp_path, session_engine=engine, session_id=session_id, user_id="review-owner"),
    )
    assert generic.acceptable is False

    other_facts = _reviewed_source_facts(
        blob_id=str(second_blob.id),
        authoring_content_hash=content_hash(b"name,score\nGrace,99\n"),
    )
    other_authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=other_session,
        user_id="review-owner",
        reviewed_facts=other_facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(other_facts),
    )
    cross_session = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, other_facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=other_authority,
        ),
    )
    assert cross_session.acceptable is False

    filesystem_facts = _reviewed_source_facts(blob_id=str(first_blob.id), path="/etc/looks-reviewed.csv")
    with pytest.raises(AuditIntegrityError, match="storage path"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=filesystem_facts,
            expected_reviewed_anchor_hash=reviewed_anchor_hash(filesystem_facts),
        )


def test_reviewed_source_facts_for_another_source_cannot_authorize_candidate(tmp_path: Path) -> None:
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    other_facts = _reviewed_source_facts(blob_id=str(blob.id), source_name="other")
    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=other_facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(other_facts),
    )
    candidate_facts = deepcopy(other_facts)
    candidate_source = next(iter(candidate_facts["reviewed_sources"].values()))
    candidate_source["name"] = "source"

    candidate = build_set_pipeline_candidate(
        _named_reviewed_pipeline(tmp_path, candidate_facts),
        _empty_state(),
        _trained_context(
            data_dir=tmp_path,
            session_engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_source_authority=authority,
        ),
    )

    assert candidate.acceptable is False


def _short_form_shield_review() -> dict[str, Any]:
    """The exact short form the composer skill instructs the planner to author.

    ``interpretation_state.raw_html_cleanup_review_contract_error`` and the
    ``generation.py`` repair hints both tell the model to stage a
    ``pipeline_decision`` entry naming only ``user_term`` and ``draft`` — no
    server-owned ``id`` / ``status``. ``_coerce_requirement`` nonetheless
    mandates ``id`` and ``status`` and the always-on prompt-shield walk in
    ``CompositionState.validate`` reaches it through an unguarded path, so this
    shape used to raise ``KeyError('id')`` out of the candidate builder.
    """
    return {
        "kind": "pipeline_decision",
        "user_term": "prompt_injection_shield_recommendation",
        "draft": "Recommend inserting a prompt-injection shield before this LLM.",
    }


def test_authored_short_form_llm_review_is_canonicalized_not_a_keyerror(tmp_path: Path) -> None:
    """A skill-shaped short-form node review must not crash candidate construction.

    The planner authors a web_scrape -> llm -> field_mapper pipeline and
    stages a ``prompt_injection_shield_recommendation`` review on the LLM node as
    ``{kind, user_term, draft}``. The candidate builder validated that node
    through ``CompositionState.validate`` -> ``prompt_shield_recommendation_warning_groups``
    -> ``_coerce_requirement``, which raised ``KeyError('id')`` and escaped as a
    raw 500 ("The operation failed.").
    """
    args = _structured_llm_args(tmp_path)
    args["nodes"][0]["options"]["interpretation_requirements"] = [_short_form_shield_review()]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is True, candidate.result.to_dict()
    node_requirements = deep_thaw(candidate.result.updated_state.nodes[0].options["interpretation_requirements"])
    shield = next(item for item in node_requirements if item["user_term"] == "prompt_injection_shield_recommendation")
    # Server-owned identity/status are synthesised, canonicalising the short form.
    assert shield["id"] == "prompt_injection_shield_recommendation:classify"
    assert shield["status"] == "pending"
    assert shield["draft"] == "Recommend inserting a prompt-injection shield before this LLM."
    # The canonicalised state must itself re-validate without raising (the
    # success path re-runs CompositionState.validate on the stored NodeSpec).
    assert candidate.result.updated_state.validate() is not None


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"kind": "pipeline_decision", "draft": "Add a shield."}, id="missing-user_term"),
        pytest.param({"kind": "pipeline_decision", "user_term": "", "draft": "Add a shield."}, id="empty-user_term"),
        pytest.param({"kind": "pipeline_decision", "user_term": 3, "draft": "Add a shield."}, id="non-string-user_term"),
        pytest.param({"kind": "pipeline_decision", "term": "shield", "draft": "Add a shield."}, id="misnamed-user_term-key"),
        pytest.param("not-a-mapping", id="non-mapping-row"),
    ],
)
def test_uncanonicalizable_node_review_row_is_a_repairable_rejection(tmp_path: Path, row: Any) -> None:
    """A review row the canonicalizer cannot complete must reject, not crash.

    A planner may author rows the
    ``canonicalize_authored_node_review_requirements`` boundary cannot
    complete — a row without a usable ``user_term`` gets no synthesized ``id``,
    and ``CompositionState.validate``'s always-on prompt-shield walk then
    raised ``KeyError('id')`` out of ``build_set_pipeline_candidate``
    (surfacing as planner_code=CANDIDATE_CONSTRUCTION_ERROR, a terminal
    planner death). The contract — "a row missing user_term/kind
    surfaces as a recoverable validation failure, never a crash" — must
    actually hold: the builder rejects with a closed, explainable error_code
    the planner repair loop can act on.
    """
    args = _structured_llm_args(tmp_path)
    args["nodes"][0]["options"]["interpretation_requirements"] = [row]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.error_code == "interpretation_requirements_invalid"
    # The rejection names the offending node so the planner edits the right row.
    assert "classify" in lead.message


def test_candidate_uses_final_request_scoped_profile_validation(tmp_path: Path) -> None:
    args = _linear_args(tmp_path)
    args["source"]["on_success"] = "main"
    args["nodes"] = []
    args["edges"] = []
    args["metadata"] = {"name": "final-profile-reject"}
    state = _empty_state()
    context, catalog = _final_validation_rejecting_context(data_dir=tmp_path)

    candidate = build_set_pipeline_candidate(args, state, context)

    assert candidate.result.success is True
    assert candidate.result.updated_state.validate().is_valid is True
    assert (candidate.acceptable, len(catalog.validated_states)) == (False, 2)
    assert set(catalog.validated_states[0].sources) == {"source"}
    assert catalog.validated_states[1] is candidate.result.updated_state
    assert candidate.result.validation.errors[0].error_code == "profile_complete_state_rejected"

    normalized_again = normalize_tool_result_validation(candidate.result, catalog)

    assert normalized_again is candidate.result
    assert len(catalog.validated_states) == 2
    assert "_validation_snapshot_hash" not in candidate.result.to_dict()
    assert "_validation_snapshot_hash" not in repr(candidate.result)

    catalog.validated_states.clear()
    public_result = execute_tool(
        "set_pipeline",
        args,
        state,
        catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path),
        session_id="test-session",
    )

    assert public_result.updated_state == candidate.result.updated_state
    assert public_result.validation == candidate.result.validation
    assert public_result.validation.is_valid is False
    assert len(catalog.validated_states) == 3
    assert catalog.validated_states[0] is state
    assert set(catalog.validated_states[1].sources) == {"source"}
    assert catalog.validated_states[2] is public_result.updated_state


@pytest.mark.parametrize("rejected", [False, True], ids=("success", "rejection"))
def test_public_set_pipeline_validates_current_and_candidate_exactly_once(
    tmp_path: Path,
    *,
    rejected: bool,
) -> None:
    args = _linear_args(tmp_path)
    args["source"]["on_success"] = "main"
    args["nodes"] = []
    args["edges"] = []
    if rejected:
        del args["source"]
        args["sources"] = {}
    state = _empty_state()
    context, catalog = _final_validation_rejecting_context(data_dir=tmp_path)

    result = execute_tool(
        "set_pipeline",
        args,
        state,
        catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path),
        session_id="test-session",
    )

    assert result.success is not rejected
    assert len(catalog.validated_states) == (1 if rejected else 3)
    assert catalog.validated_states[0] is state
    if rejected:
        # The withheld rejection envelope is never re-derived from the
        # unchanged state (elspeth-e89e6bf47a), so only the entry-time
        # current-state validation runs.
        assert [entry.component for entry in result.validation.errors] == ["rejected_mutation"]
    else:
        assert set(catalog.validated_states[1].sources) == {"source"}
        assert catalog.validated_states[2] is result.updated_state


def test_normalizer_skips_revalidation_for_a_withheld_rejection_across_snapshots(tmp_path: Path) -> None:
    """A snapshot change must not reattach the withheld stale-state errors.

    elspeth-e89e6bf47a: the set_pipeline rejection envelope deliberately
    withholds the unchanged state's validate() entries, so the normalizer
    honors ``_state_validation_withheld`` instead of re-deriving validation
    from the untouched ``updated_state`` under the new snapshot.
    """
    args = _linear_args(tmp_path)
    del args["source"]
    args["sources"] = {}
    state = _empty_state()
    context, _catalog = _final_validation_rejecting_context(data_dir=tmp_path)
    candidate = build_set_pipeline_candidate(args, state, context)
    rejection = candidate.result.validation.errors[0]

    full = create_catalog_service()
    original = context.plugin_snapshot
    other_snapshot = PluginAvailabilitySnapshot.create(
        policy_hash="different-request-policy",
        principal_scope=original.principal_scope,
        available=original.available,
        unavailable=original.unavailable,
        selected=original.selected,
        usable_profile_aliases=original.usable_profile_aliases,
        selected_profile_aliases=original.selected_profile_aliases,
        control_modes=original.control_modes,
        binding_generation_fingerprint=original.binding_generation_fingerprint,
        authority=original.authority,
    )
    other_catalog = _FinalValidationRejectingCatalog.for_trained_operator(full, other_snapshot)
    other_catalog.validated_states = []

    revalidated = normalize_tool_result_validation(candidate.result, other_catalog)

    assert other_snapshot.snapshot_hash != original.snapshot_hash
    assert revalidated is not candidate.result
    assert revalidated == candidate.result
    assert revalidated.updated_state is candidate.result.updated_state
    assert other_catalog.validated_states == []
    assert tuple(entry for entry in revalidated.validation.errors if entry.component == "rejected_mutation") == (rejection,)
    assert [entry.component for entry in revalidated.validation.errors] == ["rejected_mutation"]
    assert revalidated._validation_snapshot_hash == other_snapshot.snapshot_hash


def _named_multi_source_queue_args(tmp_path: Path) -> dict[str, Any]:
    return {
        "sources": {
            "orders": graph_source("inbound", key="orders.csv"),
            "refunds": graph_source("inbound", key="refunds.csv"),
        },
        "nodes": [
            {
                "id": "inbound",
                "node_type": "queue",
                "input": "inbound",
                "options": {"description": "Orders and refunds interleave here"},
            },
            {
                "id": "consume_inbound",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "inbound",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": _file_options(Path("outputs/queued.jsonl")) | {"format": "jsonl"},
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "named-multi-source-queue"},
    }


def _fork_coalesce_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    args["source"]["on_success"] = "rows"
    args["nodes"] = [
        {
            # ``fork`` is a reserved edge label; the runtime rejects it as a
            # gate NAME (``GateSettings.validate_name``) and Stage 1 now
            # mirrors that (elspeth-2ed41f0a4a).
            "id": "fork_gate",
            "node_type": "gate",
            "on_error": "discard",
            "input": "rows",
            "condition": "'all'",
            "routes": {"all": "fork"},
            "fork_to": ["original", "copy"],
        },
        {
            "id": "original_path",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "original",
            "on_success": "original_out",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        },
        {
            "id": "copy_path",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "copy",
            "on_success": "copy_out",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        },
        {
            "id": "merge",
            "node_type": "coalesce",
            "input": "branches",
            "branches": {"original": "original_out", "copy": "copy_out"},
            "policy": "require_all",
            "merge": "nested",
            "on_success": "main",
            "on_error": "discard",
            "options": {},
        },
    ]
    args["edges"] = []
    args["metadata"] = {"name": "fork-coalesce"}
    return args


def _gate_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    args["nodes"] = [
        {
            "id": "threshold",
            "node_type": "gate",
            "on_error": "discard",
            "input": "rows",
            "condition": "row['score'] >= 0.5",
            "routes": {"true": "high", "false": "low"},
        }
    ]
    args["edges"] = []
    args["outputs"] = [
        {
            "sink_name": name,
            "plugin": "json",
            "options": _file_options(Path("outputs") / f"{name}.jsonl") | {"format": "jsonl"},
            "on_write_failure": "discard",
        }
        for name in ("high", "low")
    ]
    args["metadata"] = {"name": "gate"}
    return args


@pytest.mark.parametrize(
    ("trigger", "expected_hash"),
    [
        ({"count": 5}, "e3fbf412a5ccf909dc5925b40093cc2fe0740324ac6ab373994583a265fd47ec"),
        ({"count": 5, "condition": None}, "e8e3091e7b9b4ad62154a11814ba4225d84e6ab68d062a5e98037ae54827180c"),
        ({"count": 5, "timeout_seconds": None, "condition": None}, "79cf975c597ceda47535835d36f4c239a123ae44f698934650813dcc4085d3de"),
        ({}, "8bd089ce68b70d614f482c4957ce5290b18e3ce53f447478debc27b708a12cff"),
    ],
)
def test_full_and_incremental_writes_preserve_authored_trigger(trigger, expected_hash) -> None:
    root = Path("/workspace")
    context = _trained_context(data_dir=root)
    args = _aggregation_args(root)
    node = args["nodes"][0]
    node["trigger"] = trigger
    placement = sessions_tools._batch_aware_placement_error
    with patch.object(sessions_tools, "_batch_aware_placement_error", wraps=placement) as check:
        full = call_declared_tool("set_pipeline", args, _empty_state(), context)
    check.assert_called_once_with("stats", "aggregation", "batch_stats", None, trigger)
    assert full.success
    incremental = call_declared_tool("upsert_node", node, replace(full.updated_state, nodes=()), context)
    assert incremental.success
    for state in (incremental.updated_state, full.updated_state):
        assert state.to_dict()["nodes"][0]["trigger"] == trigger
        assert composition_content_hash(state) == expected_hash


def _aggregation_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    args["nodes"] = [
        {
            "id": "stats",
            "node_type": "aggregation",
            "plugin": "batch_stats",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "value_field": "score"},
        }
    ]
    args["edges"] = []
    args["metadata"] = {"name": "aggregation"}
    return args


def _structured_llm_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    # The llm node's prompt_template reads ``row.text``, so its
    # required_input_fields names ``text`` and the source must guarantee it.
    # Same shape as ``_secret_bearing_structured_fork_coalesce_args``.
    args["source"]["options"]["schema"] = {
        "mode": "flexible",
        "fields": ["text: str"],
        "guaranteed_fields": ["text"],
    }
    args["nodes"] = [
        {
            "id": "classify",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "provider": "azure",
                "deployment_name": "candidate-test",
                "endpoint": "https://candidate-test.openai.azure.com",
                "api_key": {"secret_ref": "AZURE_OPENAI_API_KEY"},
                "system_prompt": "You classify text by colour. Reply in the requested structure only.",
                "prompt_template": "Classify {{ row.text }}",
                "required_input_fields": ["text"],
                "pool_size": 2,
                "queries": [
                    {
                        "name": "colour",
                        "input_fields": {"text": "text"},
                        "template": "Classify {{ row.text }}",
                        "response_format": "structured",
                        "output_fields": [
                            {"suffix": "label", "type": "string"},
                            {"suffix": "score", "type": "number"},
                        ],
                    }
                ],
                "schema": {"mode": "observed"},
            },
        }
    ]
    args["edges"] = []
    args["metadata"] = {"name": "structured-llm"}
    return args


def _secret_bearing_structured_fork_coalesce_args(tmp_path: Path) -> dict[str, Any]:
    """A complete fork whose enriched branch consumes structured LLM fields."""
    args = _fork_coalesce_args(tmp_path)
    args["source"]["options"]["schema"] = {
        "mode": "flexible",
        "fields": ["text: str"],
        "guaranteed_fields": ["text"],
    }
    args["nodes"][2] = {
        "id": "classify",
        "node_type": "transform",
        "plugin": "llm",
        "input": "copy",
        "on_success": "classified",
        "on_error": "discard",
        "options": {
            "provider": "azure",
            "deployment_name": "candidate-test",
            "endpoint": "https://candidate-test.openai.azure.com",
            "api_key": {"secret_ref": "AZURE_OPENAI_API_KEY"},
            "system_prompt": "You classify text by colour. Reply in the requested structure only.",
            "prompt_template": "Classify {{ row.text }}",
            "required_input_fields": ["text"],
            "pool_size": 2,
            "queries": [
                {
                    "name": "colour",
                    "input_fields": {"text": "text"},
                    "template": "Classify {{ row.text }}",
                    "response_format": "structured",
                    "output_fields": [
                        {"suffix": "label", "type": "string"},
                        {"suffix": "score", "type": "number"},
                    ],
                }
            ],
            "schema": {
                "mode": "flexible",
                "fields": ["text: str"],
                "guaranteed_fields": ["text"],
            },
        },
    }
    args["nodes"].insert(
        3,
        {
            "id": "select_classification",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "classified",
            "on_success": "copy_out",
            "on_error": "discard",
            "options": {
                "schema": {
                    "mode": "flexible",
                    "fields": ["colour_label: str", "colour_score: float"],
                    "required_fields": ["colour_label", "colour_score"],
                },
                "mapping": {
                    "colour_label": "colour_label",
                    "colour_score": "colour_score",
                },
                "select_only": True,
            },
        },
    )
    args["metadata"] = {"name": "secret-bearing-structured-fork-coalesce"}
    return args


def _multi_output_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    args["outputs"] = [
        {
            "sink_name": "main",
            "plugin": "json",
            "options": _file_options(Path("outputs/main.jsonl")) | {"format": "jsonl"},
            "on_write_failure": "discard",
        },
        {
            "sink_name": "quarantine",
            "plugin": "csv",
            "options": _file_options(Path("outputs/quarantine.csv")),
            "on_write_failure": "discard",
        },
    ]
    args["source"]["on_validation_failure"] = "quarantine"
    args["metadata"] = {"name": "multi-output"}
    return args


# The graph-only specimens use CSV objects in S3. Restoring just the old
# source plugin and options reproduced each previous hash.
_EXPECTED_STATE_HASHES = {
    "linear": "b64ad3bbd2bed8bd99ab2b8efda74e2cd6b9a5b99f82718353e2ea2af15a86a3",
    "named_multi_source_queue": "f0ab6e1bea0b6e9759c4e4a1ebe859075c3d2be00c07eba675b638e046bea63a",
    # Structural coalesces carry no plugin options; the gate is named
    # fork_gate because the bare token "fork" is reserved.
    "fork_coalesce": "5bd9d3fe4a2258c90af4b975bd2549c1f113692ae2c588e7534331b71b059d0b",
    "gate": "f38e9a088ea722b88c7bbd576656ecc6c1236df8bba640acb14856bc3d800ff9",
    "aggregation": "3cef9f4524bff7ba6a3ecc940720d7bfdcd1b6247bdacf03332397f872d8e90c",
    # Re-pinned 2026-09-14: the multi-query llm node's staged prompt review now
    # drafts the rendered prompt SURFACE (per-query templates, system prompt,
    # node-level in-use status) instead of the node-level prompt_template alone
    # (session 94f6f00c). Control: swapping that one draft back to the
    # prompt_template text reproduces the previous pin exactly.
    # Re-pinned 2026-09-21: the fixture's llm node gained a system_prompt
    # (Stage-1 llm_system_prompt_missing makes both prompt roles mandatory),
    # which changes the node options and the staged review draft with them.
    # Control: the same fixture without the system_prompt, on the tree without
    # the rule, reproduces the previous pin 55dd9ee6… exactly.
    # The pending card shows the query input binding, typed answer fields and provider enforcement.
    "structured_llm": "29fe2b78c8633b5ce60777b146cb0904cea0a9ea08d76c980b2027268b0c03df",
    "multi_output": "7e229637215d9ce4412dd9145dd7d2f8b3737257e8fe51f1e467b9e76d521128",
}

_EXPECTED_WARNINGS = {
    # `named_multi_source_queue` deliberately has NO entry. It used to pin a
    # W3 "node 'inbound' has no outgoing edges" warning against the queue
    # node — a false positive this file had locked in as expected. `inbound`
    # is a queue whose id IS its connection name, and `consume_inbound`
    # reads it (`input: "inbound"`); the composition was always fully wired.
    # W3 now derives the answer from published_success_connection rather than
    # testing `on_success is not None` by hand, so the accusation is gone.
    #
    # The server stages a card, so Validate does not repeat the warning.
    "structured_llm": (),
}

# S1 (elspeth-0aace271b4 I5): on_error="discard" no longer counts as error
# routing, so every discard-only fixture (which is what set_pipeline's
# default-fill produces) now carries the advisory retention nudge. Cases with
# a gate (`fork_coalesce`, `gate`) stay quiet via the has_gate arm.
_S1_RETENTION_SUGGESTION = {
    "component": "pipeline",
    "message": "Consider adding error routing to a retention output — failed rows are currently discarded rather than kept for review.",
    "severity": "low",
}
_EXPECTED_SUGGESTIONS = {
    "linear": (_S1_RETENTION_SUGGESTION,),
    "named_multi_source_queue": (_S1_RETENTION_SUGGESTION,),
    "aggregation": (_S1_RETENTION_SUGGESTION,),
    "structured_llm": (_S1_RETENTION_SUGGESTION,),
    "multi_output": (_S1_RETENTION_SUGGESTION,),
}


def _portable_state_content(value: Any, *, data_dir: Path) -> Any:
    if isinstance(value, dict):
        return {key: _portable_state_content(item, data_dir=data_dir) for key, item in value.items()}
    if isinstance(value, list):
        return [_portable_state_content(item, data_dir=data_dir) for item in value]
    if isinstance(value, str):
        return value.replace(str(data_dir), "<DATA_DIR>")
    return value


@pytest.mark.parametrize(
    ("case", "factory", "expected_sources", "expected_node_kinds", "expected_outputs"),
    [
        ("linear", _linear_args, {"source"}, {"transform"}, {"main"}),
        (
            "named_multi_source_queue",
            _named_multi_source_queue_args,
            {"orders", "refunds"},
            {"queue", "transform"},
            {"main"},
        ),
        ("fork_coalesce", _fork_coalesce_args, {"source"}, {"gate", "transform", "coalesce"}, {"main"}),
        ("gate", _gate_args, {"source"}, {"gate"}, {"high", "low"}),
        ("aggregation", _aggregation_args, {"source"}, {"aggregation"}, {"main"}),
        ("structured_llm", _structured_llm_args, {"source"}, {"transform"}, {"main"}),
        ("multi_output", _multi_output_args, {"source"}, {"transform"}, {"main", "quarantine"}),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_current_executor_normalizes_supported_pipeline_shapes(
    tmp_path: Path,
    case: str,
    factory: Any,
    expected_sources: set[str],
    expected_node_kinds: set[str],
    expected_outputs: set[str],
) -> None:
    state = _empty_state()
    args = factory(tmp_path)

    result = call_declared_tool("set_pipeline", args, state, _trained_context(data_dir=tmp_path))

    assert result.success is True, (case, result.to_dict())
    assert result.updated_state.version == state.version + 1
    assert set(result.updated_state.sources) == expected_sources
    assert {node.node_type for node in result.updated_state.nodes} == expected_node_kinds
    assert {output.name for output in result.updated_state.outputs} == expected_outputs
    expected_affected_sources = {"source" if source_name == "source" else f"source:{source_name}" for source_name in expected_sources}
    assert set(result.affected_nodes) == expected_affected_sources | {node.id for node in result.updated_state.nodes} | expected_outputs
    assert result.validation.is_valid is True
    assert result.validation.errors == ()
    assert tuple(item.to_dict() for item in result.validation.warnings) == _EXPECTED_WARNINGS.get(case, ())
    assert tuple(item.to_dict() for item in result.validation.suggestions) == _EXPECTED_SUGGESTIONS.get(case, ())
    assert result.validation.semantic_contracts == ()
    assert result.to_dict()["validation"]["is_valid"] is True
    assert result.to_dict()["validation"]["graph_repair_suggestions"] == []
    normalized = result.updated_state.to_dict()
    assert normalized["metadata"]["name"] == args["metadata"]["name"]
    assert set(normalized["sources"]) == expected_sources
    assert {node["id"] for node in normalized["nodes"]} == {node["id"] for node in args["nodes"]}
    assert normalized["edges"] == args["edges"]
    assert {output["name"] for output in normalized["outputs"]} == expected_outputs
    assert stable_hash(_portable_state_content(normalized, data_dir=tmp_path)) == _EXPECTED_STATE_HASHES[case]
    assert result.data is None


@pytest.mark.parametrize(
    "factory",
    [
        _linear_args,
        _named_multi_source_queue_args,
        _fork_coalesce_args,
        _gate_args,
        _aggregation_args,
        _structured_llm_args,
        _multi_output_args,
    ],
)
def test_candidate_matches_executor_for_custody_safe_arguments(tmp_path: Path, factory: Any) -> None:
    state = _empty_state()
    args = factory(tmp_path)
    context = _trained_context(data_dir=tmp_path)

    candidate = build_set_pipeline_candidate(args, state, context)
    executor_result = call_declared_tool("set_pipeline", args, state, context)

    assert candidate.acceptable is True
    assert candidate.prepared_inline_blob is None
    assert candidate.result == executor_result


def _semantic_failure_cases(tmp_path: Path) -> list[tuple[str, dict[str, Any], ToolContext, str, str | None]]:
    unknown = _linear_args(tmp_path)
    unknown["nodes"][0]["plugin"] = "not_installed"

    blocked = _linear_args(tmp_path)
    engine, session_id, _ = _session_with_user_message()
    upload = asyncio.run(upload_source(engine, tmp_path, session_id))
    blocked["source"].update(plugin="csv", blob_id=str(upload.id), options={"schema": {"mode": "observed"}})
    restricted = _blocked_context(PluginId("transform", "passthrough"), data_dir=tmp_path)

    invalid_profile = _linear_args(tmp_path)

    invalid_options = _linear_args(tmp_path)
    invalid_options["nodes"][0]["options"] = {}

    escaping_path = _linear_args(tmp_path)
    escaping_path["outputs"][0]["options"]["path"] = "/etc/candidate-escape.json"

    invalid_gate = _gate_args(tmp_path)
    invalid_gate["nodes"][0]["condition"] = "row["

    manual_blob_ref = _linear_args(tmp_path)
    manual_blob_ref["source"]["options"]["blob_ref"] = str(uuid4())

    literal_credential = _structured_llm_args(tmp_path)
    literal_credential["nodes"][0]["options"]["api_key"] = "literal-secret-must-not-leak"

    stale_review = _structured_llm_args(tmp_path)
    stale_review["nodes"][0]["options"][INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "id": "prompt_template_review:classify",
            "kind": "llm_prompt_template",
            "user_term": "llm_prompt_template:classify",
            "status": "resolved",
            "draft": "Old prompt",
            "event_id": "stale-event",
            "accepted_value": "Old prompt",
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": stable_hash("Old prompt"),
        }
    ]

    credential_error = (
        "Credential field(s) contain literal value(s): classify:api_key. Literal credential values were not stored. "
        "Set `<field>: {secret_ref: NAME}` directly in the node's options when calling set_pipeline / upsert_node. "
        "(The marker is handled without resolving its value during option validation and resolved at execution time.) "
        "This rejection left pipeline "
        "state unchanged: repair by re-issuing only the rejected call with the marker substituted for the literal value "
        "— do not rebuild the pipeline from scratch. For a component already in state, patching just that component "
        "(patch_source_options / patch_node_options / patch_output_options) with the marker is the minimal correction. "
        "Alternatively, after the node already exists in state, call list_secret_refs -> validate_secret_ref -> "
        "wire_secret_ref to attach the marker post-hoc."
    )
    return [
        (
            "unknown_plugin",
            unknown,
            _trained_context(data_dir=tmp_path),
            "Node 'copy': transform plugin selection is unavailable (plugin_not_installed): "
            "no plugin with this name is installed in this deployment",
            "plugin_not_installed",
        ),
        (
            "blocked_plugin",
            blocked,
            replace(restricted, session_engine=engine, session_id=session_id),
            "Node 'copy': transform plugin selection is unavailable (plugin_not_enabled): "
            "the plugin is installed but not turned on in this deployment's plugin policy; an operator must enable it",
            "plugin_not_enabled",
        ),
        (
            "profile_validation",
            invalid_profile,
            _profile_rejecting_context(data_dir=tmp_path),
            "Node 'copy': Invalid options for transform 'passthrough': profile_unavailable — "
            "The requested operator profile is unavailable.",
            "profile_unavailable",
        ),
        (
            "invalid_options",
            invalid_options,
            _trained_context(data_dir=tmp_path),
            "Node 'copy': Invalid options for transform 'passthrough': schema: Field required. Use 'schema: {mode: "
            "observed}' to infer types from data, or provide explicit field definitions with mode (fixed/flexible).",
            "plugin_options_invalid",
        ),
        (
            "escaping_path",
            escaping_path,
            _trained_context(data_dir=tmp_path),
            "Output 'main': Output path options (path, file or persist_directory) must use this session's permitted destinations. "
            "Use an authorized session-local output path.",
            "sink_path_policy_invalid",
        ),
        (
            "invalid_gate",
            invalid_gate,
            _trained_context(data_dir=tmp_path),
            "Node 'threshold': Invalid gate condition syntax: Invalid syntax: '[' was never closed",
            "gate_condition_invalid",
        ),
        (
            "manual_blob_ref",
            manual_blob_ref,
            _trained_context(data_dir=tmp_path),
            "Source 'source': Use set_source_from_blob, source.blob_id, or source.inline_blob to bind a blob to the source. set_pipeline "
            "must not be called with 'blob_ref' in source.options because it cannot enforce that 'path' equals the "
            "blob's canonical storage_path.",
            "plugin_options_invalid",
        ),
        (
            "credential_policy",
            literal_credential,
            _trained_context(data_dir=tmp_path),
            credential_error,
            "credential_literal_forbidden",
        ),
        (
            "resolver_owned_interpretation_review",
            stale_review,
            _trained_context(data_dir=tmp_path),
            "Node 'classify': set_pipeline options.interpretation_requirements[0] includes resolver-owned status "
            "'resolved'. Composer tool input may stage pending review requirements only. Omit resolver-owned fields "
            "and retry set_pipeline with exactly kind, user_term, and draft, with optional display_title "
            "(a non-empty string of at most 200 characters). Author only vague_term and registered "
            "pipeline_decision rows; never author invented_source, llm_prompt_template, llm_model_choice or "
            "source_data_contract rows. Remove any such row; the server owns it and adds it when applicable. Where "
            "request_interpretation_review is offered, call it as the review ownership rules direct; on a proposal-only "
            "surface the rows you author ride in the proposal and there is no review call.",
            "interpretation_requirements_invalid",
        ),
    ]


@pytest.mark.parametrize("case_index", range(9))
def test_current_executor_semantic_failures_are_atomic(tmp_path: Path, case_index: int) -> None:
    case, args, context, expected_error, expected_error_code = _semantic_failure_cases(tmp_path)[case_index]
    state = _empty_state()
    before = state.to_dict()

    result = call_declared_tool("set_pipeline", args, state, context)

    assert result.success is False, (case, result.to_dict())
    assert result.updated_state is state
    assert result.updated_state.to_dict() == before
    assert result.affected_nodes == ()
    assert result.validation.is_valid is False
    assert result.validation.errors[0].component == "rejected_mutation"
    assert result.validation.errors[0].message == expected_error
    assert result.validation.errors[0].error_code == expected_error_code
    assert result.to_dict()["version"] == state.version
    assert "literal-secret-must-not-leak" not in repr(result.to_dict())


def test_resolver_owned_refusal_keeps_the_author_and_review_repairs(tmp_path: Path) -> None:
    _case, args, context, _expected_error, _expected_error_code = _semantic_failure_cases(tmp_path)[8]

    result = call_declared_tool("set_pipeline", args, _empty_state(), context)

    message = result.validation.errors[0].message
    assert "Author only vague_term and registered pipeline_decision rows" in message
    assert "Remove any such row; the server owns it and adds it when applicable" in message
    assert "request_interpretation_review is offered" in message
    assert "on a proposal-only surface the rows you author ride in the proposal" in message


@pytest.mark.parametrize("case_index", range(9))
def test_candidate_matches_executor_semantic_failures_without_side_effects(tmp_path: Path, case_index: int) -> None:
    case, args, context, _expected_error, _expected_error_code = _semantic_failure_cases(tmp_path)[case_index]
    state = _empty_state()
    before = state.to_dict()

    candidate = build_set_pipeline_candidate(args, state, context)
    executor_result = call_declared_tool("set_pipeline", args, state, context)

    assert candidate.acceptable is False, case
    assert candidate.prepared_inline_blob is None
    assert candidate.result == executor_result
    assert state.to_dict() == before


def test_set_pipeline_requires_source_validation_choice(tmp_path: Path) -> None:
    """Full replacement never supplies a missing source policy."""
    args = _linear_args(tmp_path)
    del args["source"]["on_validation_failure"]

    with pytest.raises(ToolArgumentError):
        call_declared_tool("set_pipeline", args, _empty_state(), _trained_context(data_dir=tmp_path))


def test_current_executor_can_return_success_with_invalid_graph_candidate(tmp_path: Path) -> None:
    """The handler reports constructed state separately from acceptability.

    A missing output leaves a structurally constructed draft whose validation
    is invalid.  The extracted candidate boundary must retain both facts so
    explicit approval can refuse publication without rewriting the result.
    """
    args = _linear_args(tmp_path)
    args["outputs"] = []
    state = _empty_state()

    result = call_declared_tool("set_pipeline", args, state, _trained_context(data_dir=tmp_path))

    assert result.success is True
    assert result.updated_state.version == state.version + 1
    assert result.validation.is_valid is False
    assert result.validation.errors

    candidate = build_set_pipeline_candidate(args, state, _trained_context(data_dir=tmp_path))
    assert candidate.result == result
    assert candidate.result.success is True
    assert candidate.acceptable is False


def test_current_executor_reopens_stale_authoritative_review(tmp_path: Path) -> None:
    """Changed reviewed content must not inherit a stale approval event."""
    original_args = _structured_llm_args(tmp_path)
    first = call_declared_tool("set_pipeline", original_args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert first.success and first.validation.is_valid
    original_node = first.updated_state.nodes[0]
    original_options = deep_thaw(original_node.options)
    requirements = original_options[INTERPRETATION_REQUIREMENTS_KEY]
    prompt_requirement = next(item for item in requirements if item["kind"] == "llm_prompt_template")
    # The node is multi-query, so the operator approved the rendered prompt
    # surface and the review is anchored to that surface's hash.
    accepted_surface = prompt_review_draft_from_options(original_options)
    surface_anchor = prompt_review_anchor_hash_from_options(original_options)
    assert accepted_surface is not None and surface_anchor is not None
    resolved = {
        **prompt_requirement,
        "status": "resolved",
        "event_id": "authoritative-prompt-review",
        "accepted_value": accepted_surface,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": surface_anchor,
    }
    previous = replace(
        first.updated_state,
        nodes=(replace(original_node, options={**original_options, INTERPRETATION_REQUIREMENTS_KEY: [resolved]}),),
    )
    changed_args = _structured_llm_args(tmp_path)
    changed_args["nodes"][0]["options"]["prompt_template"] = "Reclassify {{ row.text }}"

    result = call_declared_tool("set_pipeline", changed_args, previous, _trained_context(data_dir=tmp_path))

    assert result.success and result.validation.is_valid
    reconciled = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]
    current = next(item for item in reconciled if item["kind"] == "llm_prompt_template")
    # This node is multi-query (its one query carries its own template), so the
    # review drafts the rendered prompt SURFACE, not the node-level text. The
    # approval above carried the surface anchor, and the changed prompt moves
    # that anchor, so the review is reopened rather than inherited.
    assert current["draft"] == prompt_review_draft_from_options(result.updated_state.nodes[0].options)
    assert "Query 'colour':" in current["draft"]
    assert "Node-level prompt_template: not used" in current["draft"]
    assert current["status"] == "pending"
    assert current["event_id"] is None
    assert current["accepted_value"] is None
    assert current["resolved_prompt_template_hash"] is None


def test_secret_bearing_structured_llm_probe_preserves_contract_and_authored_marker(tmp_path: Path) -> None:
    """Resolver-free probes must expose LLM fields without rewriting secret wiring."""
    args = _secret_bearing_structured_fork_coalesce_args(tmp_path)
    original_marker = deepcopy(args["nodes"][2]["options"]["api_key"])

    result = call_declared_tool("set_pipeline", args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert result.success is True, result.to_dict()
    assert result.validation.is_valid, result.validation.errors
    assert not any("computed contract probe" in warning.message.lower() for warning in result.validation.warnings)
    mapper_contract = next(contract for contract in result.validation.edge_contracts if contract.to_id == "select_classification")
    assert {"colour_label", "colour_score"} <= set(mapper_contract.producer_guarantees)
    assert {"colour_label", "colour_score"} <= set(mapper_contract.consumer_requires)
    assert mapper_contract.satisfied is True
    assert args["nodes"][2]["options"]["api_key"] == original_marker == {"secret_ref": "AZURE_OPENAI_API_KEY"}
    assert deep_thaw(result.updated_state.nodes[2].options["api_key"]) == original_marker


def test_structured_llm_probe_failure_abstains_and_blocks_downstream_field_mapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unconstructed LLM output fields never become field-mapper authority."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.templates import TemplateError

    args = _secret_bearing_structured_fork_coalesce_args(tmp_path)
    context = _trained_context(data_dir=tmp_path)
    original_manager = get_shared_plugin_manager()
    secret_canary = "RAW-PROBE-ERROR-SECRET-CANARY"

    class _FailingLlmProbeManager(DelegatingPluginManagerDouble):
        """Breaks exactly the ``llm`` transform probe; every other call is real."""

        def create_transform(self, transform_type: str, config: dict[str, Any]) -> Any:
            if transform_type == "llm":
                raise TemplateError(secret_canary)
            return super().create_transform(transform_type, config)

    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.manager.get_shared_plugin_manager",
        lambda: _FailingLlmProbeManager(original_manager),
    )

    result = call_declared_tool("set_pipeline", args, _empty_state(), context)

    assert result.success is True
    assert not result.validation.is_valid
    warning = next(
        warning
        for warning in result.validation.warnings
        if warning.component == "node:classify" and "computed contract probe" in warning.message.lower()
    )
    assert "TemplateError" in warning.message
    assert secret_canary not in repr(result.to_dict())
    mapper_contract = next(contract for contract in result.validation.edge_contracts if contract.to_id == "select_classification")
    assert "colour_label" not in mapper_contract.producer_guarantees
    assert "colour_score" not in mapper_contract.producer_guarantees
    assert {"colour_label", "colour_score"} <= set(mapper_contract.consumer_requires)
    assert {"colour_label", "colour_score"} <= set(mapper_contract.missing_fields)
    assert mapper_contract.satisfied is False


def _session_with_user_message() -> tuple[Any, str, str]:
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="candidate-user")
    session_id = str(uuid4())
    message_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="candidate-user",
                auth_provider_type="local",
                title="candidate characterization",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            insert(chat_messages_table).values(
                id=message_id,
                session_id=session_id,
                role="user",
                content="Use this CSV: name,score\nada,42\n",
                raw_content=None,
                tool_calls=None,
                tool_call_id=None,
                sequence_no=1,
                writer_principal="route_user_message",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )
    return engine, session_id, message_id


def test_inline_blob_canonical_b_failure_precedes_blob_persistence(tmp_path: Path) -> None:
    engine, session_id, message_id = _session_with_user_message()
    content = "name,score\nada,42\n"
    args = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "schema": {"mode": "observed"},
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "kind": "vague_term",
                        "user_term": "inline_source_data",
                        "draft": "sk-sensitive-inline-review",
                    }
                ],
            },
            "inline_blob": {
                "filename": "ada.csv",
                "mime_type": "text/csv",
                "content": content,
            },
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    state = _empty_state()
    context = _trained_context(
        data_dir=tmp_path,
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content="Generate a CSV source.",
        composer_model_identifier="test-model",
        composer_model_version="test-model-v1",
        composer_provider="test-provider",
        composer_skill_hash="a" * 64,
        tool_arguments_hash="b" * 64,
    )

    result = call_declared_tool("set_pipeline", args, state, context)

    with engine.begin() as conn:
        blob_rows = conn.execute(select(func.count()).select_from(blobs_table)).scalar_one()
    blob_files = tuple(path for path in (tmp_path / "blobs").rglob("*") if path.is_file())
    assert result.success is False
    assert result.updated_state is state
    assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
    assert "vague_term is owned by a node" in result.validation.errors[0].message
    assert "Move this row to its owning node" in result.validation.errors[0].message
    assert "sk-sensitive-inline-review" not in result.validation.errors[0].message
    assert blob_rows == 0
    assert blob_files == ()


def test_later_path_refusal_does_not_persist_a_prepared_inline_source(tmp_path: Path) -> None:
    """A good inline source must not write bytes before all paths are admitted."""
    engine, session_id, message_id = _session_with_user_message()
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", options={"schema": {"mode": "observed"}})
    args["source"]["inline_blob"] = {"filename": "data.csv", "mime_type": "text/csv", "content": "name,score\nada,42\n"}
    args["outputs"][0]["options"]["path"] = str(tmp_path / "outside-session.jsonl")
    expected = ("sink_path_policy_invalid", "output:main")
    context = _trained_context(
        data_dir=tmp_path,
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content="Use this CSV: name,score\nada,42\n",
        composer_model_identifier="test-model",
        composer_model_version="test-model-version",
        composer_provider="test-provider",
        composer_skill_hash="a" * 64,
        tool_arguments_hash="b" * 64,
    )
    state = _empty_state()
    result = call_declared_tool("set_pipeline", args, state, context)
    assert result.success is False
    assert result.updated_state is state
    assert result.affected_nodes == ()
    assert (result.validation.errors[0].error_code, result.validation.errors[0].rejected_component) == expected
    with engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 0
    assert tuple(path for path in (tmp_path / "blobs").rglob("*") if path.is_file()) == ()


def test_inline_blob_replacement_preserves_trusted_existing_source_requirement_id(tmp_path: Path) -> None:
    engine, session_id, message_id = _session_with_user_message()
    content = "name,score\nada,42\n"
    trusted_id = "trusted-inline-source-id"
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={
                "path": "/tmp/existing.csv",
                "schema": {"mode": "observed"},
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": trusted_id,
                        "kind": "invented_source",
                        "user_term": "inline_source_data",
                        "draft": content,
                        "status": "pending",
                        "event_id": None,
                        "accepted_value": None,
                        "accepted_artifact_hash": None,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    args = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "schema": {"mode": "observed"},
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "kind": "invented_source",
                        "user_term": "inline_source_data",
                        "draft": content,
                    }
                ],
            },
            "inline_blob": {
                "filename": "ada.csv",
                "mime_type": "text/csv",
                "content": content,
            },
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    context = _trained_context(
        data_dir=tmp_path,
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content="Generate a CSV source.",
        composer_model_identifier="test-model",
        composer_model_version="test-model-v1",
        composer_provider="test-provider",
        composer_skill_hash="a" * 64,
        tool_arguments_hash="b" * 64,
    )

    with fenced_operation_context(engine, session_id) as operation:
        result = call_declared_tool(
            "set_pipeline",
            args,
            state,
            replace(context, session_operation_context=operation, session_operation_authority=SQLiteLocalSessionOperationAuthority(engine)),
        )

    assert result.success, result.to_dict()
    requirements = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert requirements[0]["id"] == trusted_id


@pytest.mark.parametrize("release_before_create", [False, True])
def test_explicit_tool_context_keeps_real_authority_loss_observable(tmp_path: Path, release_before_create: bool) -> None:
    """A scoped producer succeeds only while its actual database fence is live."""

    engine, session_id, message_id = _session_with_user_message()
    policy_context = _trained_context()
    arguments = {"filename": "ada.csv", "mime_type": "text/csv", "content": "name,score\nada,42\n"}
    with fenced_tool_context(
        catalog=policy_context.catalog,
        plugin_snapshot=policy_context.plugin_snapshot,
        session_engine=engine,
        session_id=session_id,
        data_dir=str(tmp_path),
        user_message_id=message_id,
        user_message_content="Use this CSV: name,score\nada,42\n",
    ) as context:
        assert context.session_operation_context is not None
        assert context.session_operation_authority is not None
        if release_before_create:
            context.session_operation_authority.release(context.session_operation_context)
            with pytest.raises(SessionOperationFenceLost):
                call_declared_tool("create_blob", arguments, _empty_state(), context)
        else:
            result = call_declared_tool("create_blob", arguments, _empty_state(), context)
            assert result.success is True
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == (0 if release_before_create else 1)
    files = tuple(path for path in (tmp_path / "blobs").rglob("*") if path.is_file())
    assert len(files) == (0 if release_before_create else 1)


@pytest.mark.asyncio
async def test_current_executor_inline_blob_effects_are_single_settlement(tmp_path: Path) -> None:
    engine, session_id, message_id = _session_with_user_message()
    content = "name,score\nada,42\n"
    args = {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {"schema": {"mode": "observed"}},
            "inline_blob": {
                "filename": "ada.csv",
                "mime_type": "text/csv",
                "content": content,
            },
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "inline"},
    }
    state = _empty_state()
    before_state = deepcopy(state.to_dict())
    before_files = tuple((tmp_path / "blobs").rglob("*")) if (tmp_path / "blobs").exists() else ()
    with engine.begin() as conn:
        before_blob_rows = conn.execute(select(func.count()).select_from(blobs_table)).scalar_one()
        before_chat_rows = conn.execute(select(func.count()).select_from(chat_messages_table)).scalar_one()
        before_quota = conn.execute(select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0))).scalar_one()

    context = _trained_context(
        data_dir=tmp_path,
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content=f"Use this CSV: {content}",
    )
    recorder = BufferingRecorder()

    candidate = build_set_pipeline_candidate(args, state, context)

    with engine.begin() as conn:
        candidate_blob_rows = conn.execute(select(func.count()).select_from(blobs_table)).scalar_one()
        candidate_chat_rows = conn.execute(select(func.count()).select_from(chat_messages_table)).scalar_one()
        candidate_quota = conn.execute(select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0))).scalar_one()
    candidate_files = tuple(path for path in (tmp_path / "blobs").rglob("*") if path.is_file())

    assert candidate.acceptable is False  # This intentionally incomplete graph still needs outputs.
    assert candidate.result.success is True
    assert candidate.prepared_inline_blob is not None
    assert candidate.result.data is None
    assert state.to_dict() == before_state
    assert candidate_blob_rows == before_blob_rows == 0
    assert candidate_chat_rows == before_chat_rows == 1
    assert candidate_quota == before_quota == 0
    assert candidate_files == before_files == ()
    assert recorder.invocations == ()

    audit = begin_dispatch(
        "candidate-inline-call",
        "set_pipeline",
        args,
        version_before=state.version,
        actor="candidate-characterization",
    )

    async def _dispatch() -> Any:
        with fenced_operation_context(engine, session_id) as operation:
            return call_declared_tool(
                "set_pipeline",
                args,
                state,
                replace(
                    context, session_operation_context=operation, session_operation_authority=SQLiteLocalSessionOperationAuthority(engine)
                ),
            )

    outcome = await dispatch_with_audit(
        recorder=recorder,
        audit=audit,
        do_dispatch=_dispatch,
        version_after_provider=lambda value: value.updated_state.version,
        arg_error_payload_factory=lambda exc: {"error": exc.args[0]},
    )
    result = outcome.result

    with engine.begin() as conn:
        rows = conn.execute(select(blobs_table).where(blobs_table.c.session_id == session_id)).mappings().all()
        after_chat_rows = conn.execute(select(func.count()).select_from(chat_messages_table)).scalar_one()
        after_quota = conn.execute(select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0))).scalar_one()
    after_files = tuple(path for path in (tmp_path / "blobs").rglob("*") if path.is_file())

    assert result.success is True, result.to_dict()
    assert state.to_dict() == before_state
    assert result.updated_state.version == state.version + 1
    assert before_blob_rows == 0
    assert len(rows) == 1
    assert rows[0]["size_bytes"] == len(content.encode("utf-8"))
    assert rows[0]["session_id"] == session_id
    assert rows[0]["filename"] == "ada.csv"
    assert rows[0]["mime_type"] == "text/csv"
    assert rows[0]["content_hash"] == content_hash(content.encode("utf-8"))
    assert rows[0]["storage_path"] == str(after_files[0])
    assert rows[0]["created_by"] == "assistant"
    assert rows[0]["source_description"] is None
    assert rows[0]["status"] == "ready"
    assert rows[0]["creation_modality"] == CreationModality.VERBATIM.value
    assert rows[0]["created_from_message_id"] == message_id
    assert rows[0]["creating_model_identifier"] is None
    assert rows[0]["creating_model_version"] is None
    assert rows[0]["creating_provider"] is None
    assert rows[0]["creating_composer_skill_hash"] is None
    assert rows[0]["creating_arguments_hash"] is None
    assert before_files == ()
    assert len(after_files) == 1
    assert after_files[0].read_text(encoding="utf-8") == content
    assert before_quota == 0
    assert after_quota == len(content.encode("utf-8"))
    assert after_chat_rows == before_chat_rows == 1
    assert len(recorder.invocations) == 1
    assert recorder.invocations[0].tool_name == "set_pipeline"
    assert recorder.invocations[0].status.value == "success"
    expected_inline_payload = {
        "blob_id": rows[0]["id"],
        "filename": "ada.csv",
        "mime_type": "text/csv",
        "size_bytes": len(content.encode("utf-8")),
        "content_hash": content_hash(content.encode("utf-8")),
        # Self-authorship marker (elspeth-47eba5cced): the blob's bytes came
        # from this call's own inline_blob argument.
        "originated_in": "this_tool_call",
    }
    assert deep_thaw(result.data) == {"inline_blob": expected_inline_payload}
    staged = candidate.result.updated_state.sources["source"].options
    (review,) = staged[INTERPRETATION_REQUIREMENTS_KEY]
    assert (review["kind"], review["status"], review["user_term"], review["draft"]) == (
        "invented_source",
        "pending",
        "inline_source_data",
        content,
    )
    assert staged[SOURCE_AUTHORING_KEY]["modality"] == CreationModality.DISAMBIGUATED.value
    assert staged[SOURCE_AUTHORING_KEY]["content_hash"] == rows[0]["content_hash"]
    assert result.updated_state.to_dict()["sources"]["source"] == {
        "plugin": "csv",
        "on_success": "rows",
        "options": {
            # VERBATIM inline content (echoed in the user message) never
            # auto-declares guaranteed_fields — the stamp is scoped to
            # LLM-authored blobs (John's ruling 2026-08-27, elspeth-da68332faf).
            "schema": {"mode": "observed"},
            "path": rows[0]["storage_path"],
            "blob_ref": rows[0]["id"],
            SOURCE_AUTHORING_KEY: deep_thaw(staged[SOURCE_AUTHORING_KEY]),
            INTERPRETATION_REQUIREMENTS_KEY: deep_thaw(staged[INTERPRETATION_REQUIREMENTS_KEY]),
        },
        "on_validation_failure": "discard",
    }


def _operator_profile_view(tmp_path: Path) -> tuple[ToolContext, str]:
    """Production-path policy wiring with one OpenRouter LLM operator profile.

    Mirrors the live deployment posture (ELSPETH_WEB__LLM_PROFILES + a
    server-scoped credential): profile lowering injects ``api_key`` as the
    scoped secret marker ``{"secret_ref", "secret_scope"}``, which the
    trained-operator fixtures never exercise.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.availability import build_plugin_snapshot
    from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)

    class _ServerKeyInventory:
        def has_server_ref(self, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return name == "OPENROUTER_API_KEY"

        def server_generation(self, name: str) -> str | None:
            return "gen-1" if name == "OPENROUTER_API_KEY" else None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=create_catalog_service(),
        profiles=profiles,
        principal_scope="local:profile-test",
        secret_inventory=_ServerKeyInventory(),
        generation_key=b"profile-test-key",
    )
    view = PolicyCatalogView(create_catalog_service(), snapshot, profiles)
    engine, session_id, _ = _session_with_user_message()
    blob = asyncio.run(upload_source(engine, tmp_path, session_id, b"color_name,hex,a\nblue,0000ff,1\n"))
    context = ToolContext(catalog=view, plugin_snapshot=snapshot, data_dir=str(tmp_path), session_id=session_id, session_engine=engine)
    return context, str(blob.id)


def _ab_multi_query_args(blob_id: str) -> dict[str, Any]:
    """The canonical web A/B shape: ONE llm node, two queries, reconciled row."""
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "blob_id": blob_id,
            "options": {"schema": {"mode": "flexible", "fields": ["color_name: str", "hex: str"]}},
            "on_validation_failure": "discard",
        },
        "nodes": [
            {
                "id": "ab_assess",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "assessed",
                "on_error": "discard",
                "options": {
                    "profile": "sonnet",
                    "schema": {"mode": "observed"},
                    "required_input_fields": ["color_name", "hex"],
                    "system_prompt": "You assess colours for designers. Reply with JSON only.",
                    "prompt_template": "Assess the colour {{ row.input_1 }} ({{ row.input_2 }}).",
                    "queries": {
                        "tone": {
                            "input_fields": {"input_1": "color_name", "input_2": "hex"},
                            "template": 'Emotional tone of {{ row.input_1 }} ({{ row.input_2 }})? JSON: {"value": "<phrase>"}',
                            "output_fields": [{"suffix": "value", "type": "string"}],
                        },
                        "usage": {
                            "input_fields": {"input_1": "color_name", "input_2": "hex"},
                            "template": 'One design usage for {{ row.input_1 }} ({{ row.input_2 }})? JSON: {"value": "<context>"}',
                            "output_fields": [{"suffix": "value", "type": "string"}],
                        },
                    },
                },
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "assessed",
                "plugin": "json",
                "options": {
                    "path": "outputs/colour_ab.json",
                    "schema": {"mode": "observed"},
                    "format": "json",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
    }


def test_profile_lowered_llm_multi_query_candidate_is_acceptable(tmp_path: Path) -> None:
    """The scoped credential marker from profile lowering must not fail validation.

    Live regression (sessions da1def83 + 5551ba84): every A/B proposal — three
    sonnet-5 terminals and the opus escape-hatch one-shot — was rejected with
    "api_key: Input should be a valid string" because prevalidation stripped
    only the one-key {"secret_ref"} marker and not the two-key scoped marker
    profile lowering injects. The models repaired blind against a server-side
    unrepairable rejection until REPAIR_EXHAUSTED.
    """
    (tmp_path / "outputs").mkdir(exist_ok=True)
    context, blob_id = _operator_profile_view(tmp_path)
    state = _empty_state()

    candidate = build_set_pipeline_candidate(_ab_multi_query_args(blob_id), state, context)

    rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
    assert candidate.acceptable is True, f"canonical A/B shape rejected: {rejection}"
    assert candidate.result.success is True


def test_bare_relative_sink_path_canonicalizes_to_outputs_pool(tmp_path: Path) -> None:
    """A bare relative sink path — the natural authoring form ("write it to
    colours.json") — must canonicalize to outputs/<path> exactly as the
    sink form does (elspeth-859e2702dd L3), instead of parking an unrepairable
    S2 rejection: live sessions a5a5f599 (3 sonnet repairs + the opus hatch,
    all rejected on the identical bare filename)."""
    context, blob_id = _operator_profile_view(tmp_path)
    args = _ab_multi_query_args(blob_id)
    args["outputs"][0]["options"]["path"] = "colour_ab.json"
    (tmp_path / "outputs").mkdir(exist_ok=True)
    state = _empty_state()

    candidate = build_set_pipeline_candidate(args, state, context)

    rejection = None if candidate.acceptable else candidate.result.validation.errors[0].message
    assert candidate.acceptable is True, f"bare relative sink path rejected: {rejection}"
    committed = candidate.result.updated_state.outputs[0].options["path"]
    assert committed == "outputs/colour_ab.json"


def test_parent_traversal_sink_path_still_rejected(tmp_path: Path) -> None:
    context, blob_id = _operator_profile_view(tmp_path)
    args = _ab_multi_query_args(blob_id)
    args["outputs"][0]["options"]["path"] = "../escape.json"
    (tmp_path / "outputs").mkdir(exist_ok=True)

    candidate = build_set_pipeline_candidate(args, _empty_state(), context)

    assert candidate.acceptable is False
    assert ".." in (candidate.result.validation.errors[0].message or "")


@pytest.mark.parametrize("path", [".", "./"])
def test_current_directory_sink_path_returns_validation_failure(tmp_path: Path, path: str) -> None:
    context, blob_id = _operator_profile_view(tmp_path)
    args = _ab_multi_query_args(blob_id)
    args["outputs"][0]["options"]["path"] = path
    (tmp_path / "outputs").mkdir(exist_ok=True)

    candidate = build_set_pipeline_candidate(args, _empty_state(), context)

    assert candidate.acceptable is False
    assert candidate.result.success is False
    assert candidate.result.validation.errors[0].error_code == "plugin_options_invalid"
    assert "current directory" in (candidate.result.validation.errors[0].message or "")


def _scrape_cleanup_args(tmp_path: Path) -> dict[str, Any]:
    """web_scrape -> field_mapper(select_only) chain that DROPS the raw fields
    without staging the drop_raw_html_fields review requirement."""
    args = _linear_args(tmp_path)
    args["source"]["on_success"] = "url_rows"
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["url: str"]}
    args["nodes"] = [
        {
            "id": "scrape_page",
            "node_type": "transform",
            "plugin": "web_scrape",
            "input": "url_rows",
            "on_success": "scraped_rows",
            "on_error": "discard",
            "options": {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "noreply@example.gov.au",
                    "scraping_reason": "candidate rejection code characterization",
                },
            },
        },
        {
            "id": "cleanup_fields",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "scraped_rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "schema": {"mode": "observed"},
                "select_only": True,
                "mapping": {"url": "url"},
            },
        },
    ]
    args["edges"] = []
    args["metadata"] = {"name": "scrape-cleanup"}
    return args


def test_review_contract_rejection_carries_closed_code(tmp_path: Path) -> None:
    # Tutorial op 1152d7e3 (2026-07-22): the raw-HTML cleanup review contract
    # rejected node-bearing candidates CODELESSLY — the planner saw only the
    # 'validation_error' placeholder (plus empty-seed red herrings) and
    # converged by dropping every node. The site must carry a closed code so
    # the redacted feedback resolves to actionable guidance.
    candidate = build_set_pipeline_candidate(
        _scrape_cleanup_args(tmp_path),
        _empty_state(),
        _trained_context(data_dir=tmp_path),
    )

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.component == "rejected_mutation"
    assert lead.error_code == "interpretation_review_contract_unsatisfied"


def test_term_matched_rephrased_cleanup_draft_is_accepted(tmp_path: Path) -> None:
    args = _scrape_cleanup_args(tmp_path)
    args["nodes"][1]["options"]["interpretation_requirements"] = [
        {
            "kind": "pipeline_decision",
            "user_term": "drop_raw_html_fields",
            "draft": "Drop the scraped HTML content and fingerprint columns before the sink.",
        }
    ]

    candidate = build_set_pipeline_candidate(
        args,
        _empty_state(),
        _trained_context(data_dir=tmp_path),
    )

    assert candidate.acceptable is True
    assert candidate.result.success is True
    requirements = candidate.result.updated_state.nodes[1].options["interpretation_requirements"]
    assert requirements[0]["user_term"] == "drop_raw_html_fields"
    assert requirements[0]["status"] == "pending"
    assert requirements[0]["draft"] == args["nodes"][1]["options"]["interpretation_requirements"][0]["draft"]


def test_file_sink_write_policy_rejection_carries_closed_code(tmp_path: Path) -> None:
    # Same characterization for the file-sink write-policy family
    # (collision_policy / mode presence and consistency): previously codeless,
    # producing the identical bare-placeholder rejection signature.
    args = _linear_args(tmp_path)
    del args["outputs"][0]["options"]["mode"]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.component == "rejected_mutation"
    assert lead.error_code == "file_sink_write_policy_invalid"


def test_guidance_exact_row_flips_review_contract_rejection_to_accept(tmp_path: Path) -> None:
    # Round-trip pin for the repair the guidance dictates (tutorial op
    # 18b4cee7): adding EXACTLY the short-form row the catalogue guidance
    # quotes — registered user_term + canonical draft constant — must flip
    # the coded rejection to acceptance. Proves the minimal delta is both
    # expressible through the full re-emit repair path and recognized by
    # the contract's marker matching.
    from elspeth.web.interpretation_state import (
        RAW_HTML_CLEANUP_REVIEW_DRAFT,
        RAW_HTML_CLEANUP_USER_TERM,
    )

    args = _scrape_cleanup_args(tmp_path)
    for node in args["nodes"]:
        if node["plugin"] == "field_mapper":
            node["options"]["interpretation_requirements"] = [
                {
                    "kind": "pipeline_decision",
                    "user_term": RAW_HTML_CLEANUP_USER_TERM,
                    "draft": RAW_HTML_CLEANUP_REVIEW_DRAFT,
                }
            ]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is True


def test_singular_source_prevalidation_carries_plugin_options_invalid(tmp_path: Path) -> None:
    # Parity: the sources-map branch codes option-shape prevalidation as
    # plugin_options_invalid; the singular-source branch emitted the SAME
    # message codeless (pack-suite run 1, t1-linear n2: bare 'validation_error'
    # in the planner view for "Invalid options for source 'csv': path: Field
    # required"). Same check, same code, both branches.
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", options={"schema": {"mode": "observed"}})

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.component == "rejected_mutation"
    assert lead.error_code == "plugin_options_invalid"


def test_unknown_llm_provider_is_a_coded_rejection_not_an_escape(tmp_path: Path) -> None:
    # Pack pressure-suite run 2 (grader escape): provider 'anthropic' raised a
    # RAW ValueError from llm get_config_model THROUGH the profile adapter in
    # _prevalidate_transform_for_context — before the guarded prevalidation
    # core whose own idiom catches exactly this ("Config model selection
    # raised (e.g. unknown LLM provider) — surface it"). Tier-3 input must
    # never escape the candidate boundary: planner path degraded it to the
    # unrepairable CANDIDATE_CONSTRUCTION_ERROR; non-planner tool paths 500'd.
    args = _linear_args(tmp_path)
    args["nodes"] = [
        {
            "id": "summarise",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "provider": "anthropic",
                "model": "claude-x",
                "prompt_template": "hi {{ row.a }}",
                "schema": {"mode": "observed"},
            },
        }
    ]
    args["edges"] = []

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.component == "rejected_mutation"
    assert lead.error_code == "plugin_options_invalid"
    assert "Unknown LLM provider" in lead.message


def test_private_profile_option_rejection_names_the_real_cause(tmp_path: Path) -> None:
    # Pack pressure-suite run 3 (P2): a profile-bound llm node carrying an
    # operator-private option (max_capacity_retry_seconds) was rejected as
    # "operator profile is no longer available" — the generic ValueError
    # collapse in plugin_policy/validation swallowed private_profile_option
    # into the availability message. The profile IS available; the author
    # included an option the operator layer owns. The finding must say so,
    # or no planner can repair it.
    context, blob_id = _operator_profile_view(tmp_path)
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", blob_id=blob_id, options={"schema": {"mode": "observed"}})
    args["nodes"] = [
        {
            "id": "summarise",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "profile": "sonnet",
                "prompt_template": "hi {{ row.a }}",
                "required_input_fields": ["a"],
                "response_field": "r",
                "schema": {"mode": "observed"},
                "max_capacity_retry_seconds": 30,
            },
        }
    ]
    args["edges"] = []
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["a: str"]}

    candidate = build_set_pipeline_candidate(args, _empty_state(), context)

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.error_code == "plugin_options_invalid"
    assert "max_capacity_retry_seconds" in lead.message  # the offending option, named
    assert "operator profile supplies" in lead.message
    assert "no longer available" not in lead.message


def test_query_template_interpretation_token_is_rejected_at_the_compose_gate(tmp_path: Path) -> None:
    # Pack pressure-suite run 4 (P4, f494da2a8 parity family): the compose
    # gate Jinja-compiles options.prompt_template but never compiled
    # queries.*.template — candidates carrying {{interpretation:...}} tokens
    # in per-query templates passed compose and crash ENGINE BUILD after
    # operator review resolution (the resolver rewrites only the node-level
    # template; no delivery mechanism exists for per-query slots).
    context, blob_id = _operator_profile_view(tmp_path)
    args = _linear_args(tmp_path)
    args["source"].update(plugin="csv", blob_id=blob_id, options={"schema": {"mode": "observed"}})
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["a: str"]}
    args["nodes"] = [
        {
            "id": "assess",
            "node_type": "transform",
            "plugin": "llm",
            "input": "rows",
            "on_success": "main",
            "on_error": "discard",
            "options": {
                "profile": "sonnet",
                "prompt_template": "Assess {{ row.a }}.",
                "required_input_fields": ["a"],
                "response_field": "assessment",
                "schema": {"mode": "observed"},
                "queries": {
                    "cool": {
                        "input_fields": {"field_a": "a"},
                        "template": "Rate {{interpretation:cool}} for {{ field_a }}",
                    }
                },
            },
        }
    ]
    args["edges"] = []

    candidate = build_set_pipeline_candidate(args, _empty_state(), context)

    assert candidate.acceptable is False
    lead = candidate.result.validation.errors[0]
    assert lead.component == "rejected_mutation"
    assert lead.error_code == "plugin_options_invalid"
    assert "interpretation" in lead.message


def _live_blob_hash(engine: Any, blob_id: str) -> str:
    with engine.begin() as conn:
        stored = conn.execute(select(blobs_table.c.content_hash).where(blobs_table.c.id == blob_id)).scalar_one()
    assert isinstance(stored, str)
    return stored


def _content_bound_reviewed_facts(engine: Any, blob_id: str) -> dict[str, Any]:
    """Reviewed facts whose content identity anchors match the live blob."""
    live_hash = _live_blob_hash(engine, blob_id)
    facts = _reviewed_source_facts(blob_id=blob_id)
    reviewed = next(iter(facts["reviewed_sources"].values()))
    reviewed["content_hash_prefix"] = live_hash[:8]
    reviewed["options"][SOURCE_AUTHORING_KEY]["content_hash"] = live_hash
    return facts


def _mutate_blob_content_in_place(engine: Any, blob_record: Any, new_content: bytes) -> None:
    """Model update_blob's effect: same id/path, new bytes and content_hash."""
    Path(blob_record.storage_path).write_bytes(new_content)
    with engine.begin() as conn:
        conn.execute(
            update(blobs_table)
            .where(blobs_table.c.id == str(blob_record.id))
            .values(content_hash=content_hash(new_content), size_bytes=len(new_content))
        )


def test_reviewed_source_authority_accepts_unchanged_reviewed_content(tmp_path: Path) -> None:
    """Control: content identity anchors matching the live blob resolve."""
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _content_bound_reviewed_facts(engine, str(blob.id))

    authority = resolve_reviewed_source_authority(
        engine=engine,
        session_id=session_id,
        user_id="review-owner",
        reviewed_facts=facts,
        expected_reviewed_anchor_hash=reviewed_anchor_hash(facts),
    )

    assert authority is not None
    assert authority.verified_blob_paths == {f"blob:{blob.id}": blob.storage_path}


def test_reviewed_source_authority_rejects_content_changed_after_review(tmp_path: Path) -> None:
    """review -> update_blob -> settle must fail: authority binds content identity.

    The blob keeps its id, path, session, and ready status after an in-place
    update — every pre-fix custody check still passes — but the reviewed
    ``content_hash_prefix`` no longer matches the live row, so stale reviewed
    facts must not auto-authorize the new bytes (elspeth-b3feba9a7c).
    """
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _content_bound_reviewed_facts(engine, str(blob.id))
    anchor = reviewed_anchor_hash(facts)

    _mutate_blob_content_in_place(engine, blob, b"name,score\nMallory,0\n")

    with pytest.raises(AuditIntegrityError, match="re-review"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=anchor,
        )


def test_reviewed_source_authority_rejects_stale_authoring_content_hash(tmp_path: Path) -> None:
    """The source_authoring full-hash pin must also match the live blob row."""
    engine, session_id, _other_session, blobs = _reviewed_source_harness(tmp_path)
    blob = blobs[0]
    facts = _content_bound_reviewed_facts(engine, str(blob.id))
    reviewed = next(iter(facts["reviewed_sources"].values()))
    # Keep the prefix consistent with the (stale) authoring pin so THIS test
    # isolates the full-hash check rather than the prefix check.
    stale_hash = "b" * 64
    reviewed["options"][SOURCE_AUTHORING_KEY]["content_hash"] = stale_hash
    reviewed["content_hash_prefix"] = stale_hash[:8]
    anchor = reviewed_anchor_hash(facts)

    with pytest.raises(AuditIntegrityError, match="re-review"):
        resolve_reviewed_source_authority(
            engine=engine,
            session_id=session_id,
            user_id="review-owner",
            reviewed_facts=facts,
            expected_reviewed_anchor_hash=anchor,
        )


def _multi_defect_args(tmp_path: Path) -> dict[str, Any]:
    """A candidate whose source, transform node, and sink are each misconfigured.

    Three independent option-shape defects — the shape that used to cost three
    repair turns because validation returned at the first one
    (elspeth-4fad98a453).
    """
    args = _linear_args(tmp_path)
    args["source"]["options"]["bogus_source_option"] = True
    args["nodes"][0]["options"]["bogus_node_option"] = True
    args["outputs"][0]["options"]["bogus_sink_option"] = True
    return args


def test_every_defective_component_is_reported_in_one_rejection(tmp_path: Path) -> None:
    candidate = build_set_pipeline_candidate(
        _multi_defect_args(tmp_path),
        _empty_state(),
        _trained_context(data_dir=tmp_path),
    )

    assert candidate.acceptable is False
    messages = [entry.message for entry in candidate.result.validation.errors]
    assert len(messages) == 3, messages
    assert any(message.startswith("Source 'source':") or "Invalid options for source" in message for message in messages)
    assert any(message.startswith("Node 'copy':") for message in messages)
    assert any(message.startswith("Output 'main':") for message in messages)
    assert all(entry.error_code == "plugin_options_invalid" for entry in candidate.result.validation.errors)


def test_multi_component_rejection_keeps_the_first_failure_first(tmp_path: Path) -> None:
    """Ordering is stable: the component that failed first still leads."""
    candidate = build_set_pipeline_candidate(
        _multi_defect_args(tmp_path),
        _empty_state(),
        _trained_context(data_dir=tmp_path),
    )

    messages = [entry.message for entry in candidate.result.validation.errors]
    assert "bogus_source_option" in messages[0] or "Invalid options for source" in messages[0]
    assert messages[1].startswith("Node 'copy':")
    assert messages[2].startswith("Output 'main':")


def test_one_defective_component_is_reported_exactly_once(tmp_path: Path) -> None:
    """Component granularity: a failed component runs none of its later checks."""
    args = _linear_args(tmp_path)
    args["nodes"][0]["options"]["bogus_node_option"] = True
    args["nodes"][0]["options"]["provider_config"] = {"persist_directory": "/etc"}

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    entries = candidate.result.validation.errors
    assert len(entries) == 1, [entry.message for entry in entries]
    assert entries[0].message.startswith("Node 'copy':")
    # Exactly one rejection means the envelope is byte-identical to the
    # pre-collection single-rejection shape: no withheld counter rides along.
    assert candidate.result.data is None


def test_component_rejections_are_bounded_and_report_what_they_withheld(tmp_path: Path) -> None:
    # Only the ELEVEN outputs are defective: the source and the transform are
    # left valid (the node is repointed at a sink that exists). Nodes are
    # validated before outputs, so a node defect would lead the entry list and
    # the per-index assertion below would fail — the eight entries being
    # outputs 1..8 is by construction, not by ordering luck.
    args = _linear_args(tmp_path)
    args["nodes"][0]["on_success"] = "main1"
    args["outputs"] = [
        {
            "sink_name": f"main{index}",
            "plugin": "json",
            "options": _file_options(Path(f"outputs/result{index}.jsonl")) | {"format": "jsonl", "bogus_sink_option": True},
            "on_write_failure": "discard",
        }
        for index in range(1, 12)
    ]

    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))

    entries = candidate.result.validation.errors
    assert len(entries) == 8
    assert [entry.message.split(":", 1)[0] for entry in entries] == [f"Output 'main{index}'" for index in range(1, 9)]
    # Truncation is reported, never silent: eleven components failed, eight
    # are listed, and the remaining three are counted.
    assert candidate.result.data["components_withheld"] == 3


# The validation-component ref each semantic-failure case's rejection is
# about, keyed by case name. Every case's message may or may not carry a
# ``Node 'x': `` prefix — ``manual_blob_ref`` and ``credential_policy`` do
# not — and the subject must arrive structurally either way.
_REJECTED_COMPONENT_BY_CASE: dict[str, str] = {
    "unknown_plugin": "node:copy",
    "blocked_plugin": "node:copy",
    "profile_validation": "node:copy",
    "invalid_options": "node:copy",
    "escaping_path": "output:main",
    "invalid_gate": "node:threshold",
    "manual_blob_ref": "source",
    "credential_policy": "node:classify",
    "resolver_owned_interpretation_review": "node:classify",
}


@pytest.mark.parametrize("case_index", range(9))
def test_component_rejection_carries_its_subject_structurally(tmp_path: Path, case_index: int) -> None:
    """A ``rejected_mutation`` entry names WHICH component was rejected in ``rejected_component``.

    ``component`` stays the literal ``rejected_mutation`` discriminator; the
    subject used to live only in the message prefix, which the planner parsed
    back with a regex and the model had to match by prose on a
    multi-component rejection (elspeth-e405ad7cd2, F10). The set_pipeline
    component loop stamps it from its loop variable, so it is present whether
    or not the producer prefixed the message — two of these cases do not.
    """
    case, args, context, _expected_error, _expected_error_code = _semantic_failure_cases(tmp_path)[case_index]

    result = call_declared_tool("set_pipeline", args, _empty_state(), context)

    entry = result.validation.errors[0]
    assert entry.component == "rejected_mutation"
    assert entry.rejected_component == _REJECTED_COMPONENT_BY_CASE[case], (case, entry)
    wire = result.to_dict()["validation"]["errors"][0]
    assert wire["rejected_component"] == _REJECTED_COMPONENT_BY_CASE[case]


def test_two_component_rejection_names_each_subject_structurally(tmp_path: Path) -> None:
    """One merged rejection envelope, one ``rejected_component`` per defective component.

    Wire sample 12 on elspeth-e405ad7cd2: both entries carried
    ``component: "rejected_mutation"`` and only the message text (one
    prefixed, one not) said which component each was about, while
    ``data.error`` carried only the first. The model repairs by
    ``rejected_component`` now, never by prose.
    """
    args = _linear_args(tmp_path)
    args["nodes"][0]["options"] = {}
    args["outputs"][0]["options"]["path"] = "/etc/candidate-escape.json"

    result = call_declared_tool("set_pipeline", args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert result.success is False
    rejections = [entry for entry in result.validation.errors if entry.component == "rejected_mutation"]
    assert [entry.rejected_component for entry in rejections] == ["node:copy", "output:main"]
    wire = [entry for entry in result.to_dict()["validation"]["errors"] if entry["component"] == "rejected_mutation"]
    assert [entry["rejected_component"] for entry in wire] == ["node:copy", "output:main"]


def test_rejection_outside_a_component_loop_is_not_stamped(tmp_path: Path) -> None:
    """A rejection with no component subject carries no ``rejected_component``.

    Fail-closed contract: consumers treat absence as "unattributable" rather
    than parsing the message, so the stamp must never be invented for a
    whole-candidate rejection.
    """
    args = _linear_args(tmp_path)
    args["sources"] = {}
    args.pop("source", None)

    result = call_declared_tool("set_pipeline", args, _empty_state(), _trained_context(data_dir=tmp_path))

    assert result.success is False
    entry = result.validation.errors[0]
    assert entry.component == "rejected_mutation"
    assert entry.rejected_component is None
    assert "rejected_component" not in result.to_dict()["validation"]["errors"][0]


def _assert_required_choice_subjects(builder: ast.FunctionDef) -> None:
    """Prove the component helper forwards its own typed argument and callers own it."""
    helpers = [node for node in builder.body if isinstance(node, ast.FunctionDef) and node.name == "_required_choice"]
    assert len(helpers) == 1
    helper = helpers[0]
    required = {arg.arg: (arg, default) for arg, default in zip(helper.args.kwonlyargs, helper.args.kw_defaults, strict=True)}
    parameter, default = required["component"]
    assert isinstance(parameter.annotation, ast.Name) and parameter.annotation.id == "str"
    assert default is None
    assert not any(isinstance(node, ast.Name) and node.id == "component" and isinstance(node.ctx, ast.Store) for node in ast.walk(helper))
    assert not any(isinstance(node, (ast.Nonlocal, ast.Global)) and "component" in node.names for node in ast.walk(helper))
    rejections = [
        node
        for node in ast.walk(helper)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_failure_result"
    ]
    assert len(rejections) == 1
    forwarded = next(kw.value for kw in rejections[0].keywords if kw.arg == "rejected_component")
    assert isinstance(forwarded, ast.Name) and forwarded.id == "component"

    def expression(text: str) -> str:
        return ast.dump(ast.parse(text, mode="eval").body)

    owners = {
        expression("validated.source.on_validation_failure"): ("on_validation_failure", "'source'", None, None),
        expression("source_model.on_validation_failure"): (
            "on_validation_failure",
            "_source_component_id(name)",
            "(name, source_model)",
            "(validated.sources or {}).items()",
        ),
        expression("node.on_error"): ("on_error", "f'node:{node.id}'", "(index, node)", "enumerate(validated.nodes)"),
        expression("output.on_write_failure"): (
            "on_write_failure",
            "f'output:{output.sink_name}'",
            "(index, output)",
            "enumerate(validated.outputs)",
        ),
    }
    parents = {child: parent for parent in ast.walk(builder) for child in ast.iter_child_nodes(parent)}
    for reference in ast.walk(builder):
        if isinstance(reference, ast.Name) and reference.id == "_required_choice":
            assert isinstance(reference.ctx, ast.Load)
            parent = parents[reference]
            assert isinstance(parent, ast.Call) and parent.func is reference
    calls = [
        node
        for node in ast.walk(builder)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_required_choice"
    ]
    assert len(calls) == len(owners)
    observed: set[str] = set()
    for call in calls:
        assert len(call.args) == 1
        intent = call.args[0]
        assert isinstance(intent, ast.IfExp) and isinstance(intent.body, ast.Call) and len(intent.body.args) == 1
        provided = intent.body.args[0]
        assert isinstance(provided, ast.Attribute)
        value = ast.dump(provided)
        assert value in owners and value not in observed
        observed.add(value)
        field, subject, target, iterable = owners[value]
        keywords = {kw.arg: kw.value for kw in call.keywords}
        assert len(call.keywords) == 2 and keywords.keys() == {"field", "component"}
        assert ast.dump(keywords["field"]) == expression(repr(field))
        assert ast.dump(keywords["component"]) == expression(subject)
        assert ast.dump(intent) == expression(
            f"supplied_failure_route({ast.unparse(provided)}) "
            f"if {field!r} in {ast.unparse(provided.value)}.model_fields_set else OmittedFailureRoute()"
        )
        if target is not None:
            assert iterable is not None
            ancestor = parents[call]
            while not isinstance(ancestor, ast.For):
                ancestor = parents[ancestor]
            assert ast.unparse(ancestor.target) == ast.unparse(ast.parse(target, mode="eval").body)
            assert ast.dump(ancestor.iter) == expression(iterable)
            owned_names = {node.id for node in ast.walk(ancestor.target) if isinstance(node, ast.Name)}
            assert not any(
                isinstance(node, ast.Name) and node.id in owned_names and isinstance(node.ctx, ast.Store)
                for statement in ancestor.body
                for node in ast.walk(statement)
            )


@pytest.mark.parametrize(
    "mutation",
    ["missing", "none", "wrong", "stale", "captured", "optional_parameter", "wrong_presence", "wrong_value", "borrowed_previous"],
)
def test_required_choice_subject_proof_rejects_misattribution(mutation: str) -> None:
    tree = ast.parse(Path(sessions_tools.__file__).read_text(encoding="utf-8"))
    builder = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_build_set_pipeline_candidate")
    _assert_required_choice_subjects(builder)
    helper = next(node for node in builder.body if isinstance(node, ast.FunctionDef) and node.name == "_required_choice")
    call = next(
        node
        for node in ast.walk(builder)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_required_choice"
    )
    subject = next(kw for kw in call.keywords if kw.arg == "component")
    if mutation == "missing":
        call.keywords.remove(subject)
    elif mutation == "none":
        subject.value = ast.Constant(value=None)
    elif mutation == "wrong":
        subject.value = ast.Constant(value="node:unrelated")
    elif mutation == "stale":
        subject.value = ast.Name(id="previous_component", ctx=ast.Load())
    elif mutation == "captured":
        rejection = next(
            node
            for node in ast.walk(helper)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_failure_result"
        )
        next(kw for kw in rejection.keywords if kw.arg == "rejected_component").value = ast.Name(id="outer_component", ctx=ast.Load())
    elif mutation == "optional_parameter":
        index = next(i for i, arg in enumerate(helper.args.kwonlyargs) if arg.arg == "component")
        helper.args.kw_defaults[index] = ast.Constant(value=None)
    else:
        intent = call.args[0]
        assert isinstance(intent, ast.IfExp) and isinstance(intent.body, ast.Call)
        if mutation == "wrong_presence":
            intent.test = ast.parse("'on_validation_failure' in source_model.model_fields_set", mode="eval").body
        elif mutation == "wrong_value":
            intent.body.args[0] = ast.parse("source_model.on_validation_failure", mode="eval").body
        else:
            assert mutation == "borrowed_previous"
            intent.orelse = ast.parse("OmittedFailureRoute(previous=saved_source.on_validation_failure)", mode="eval").body
    with pytest.raises((AssertionError, KeyError)):
        _assert_required_choice_subjects(builder)


def _builder_rejection_calls() -> list[tuple[str, ast.Call, bool]]:
    """Every rejection-constructor call in ``build_set_pipeline_candidate``.

    Returns ``(callee, call, inside_component_body)`` where the third value is
    True when the call sits lexically inside a ``for`` loop body or inside the
    ``_legacy_source_rejection`` helper, or the nominal reconciliation-error
    handler whose guarded component identity names the rejected node.
    """
    tree = ast.parse(Path(sessions_tools.__file__).read_text(encoding="utf-8"))
    builder = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_build_set_pipeline_candidate")
    _assert_required_choice_subjects(builder)
    calls: list[tuple[str, ast.Call, bool]] = []

    def visit(node: ast.AST, in_component: bool) -> None:
        for child in ast.iter_child_nodes(node):
            child_in_component = in_component
            if isinstance(child, (ast.For, ast.AsyncFor)):
                child_in_component = True
            if isinstance(child, ast.FunctionDef) and child.name in {"_legacy_source_rejection", "_required_choice"}:
                child_in_component = True
            if (
                isinstance(child, ast.ExceptHandler)
                and isinstance(child.type, ast.Name)
                and child.type.id == "UnknownInterpretationRequirementError"
            ):
                child_in_component = True
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id in {"_failure_result", "_plugin_policy_failure"}
            ):
                calls.append((child.func.id, child, in_component))
            visit(child, child_in_component)

    visit(builder, False)
    return calls


def test_every_component_rejection_names_its_subject_and_no_other_rejection_does() -> None:
    """The structural tripwire behind ``rejected_component`` (elspeth-e405ad7cd2, F10 round 2).

    The subject is carried EXPLICITLY at every rejection constructor call —
    the keyword is required, so mypy refuses a call that omits it — but a
    required keyword can be satisfied with ``None``. This pins the rule the
    keyword exists for: a rejection built inside a per-component loop body
    (or the legacy single-source helper) names its subject with a non-None
    expression, and a rejection built anywhere else says ``None`` out loud.
    The closure this replaced left a fifth per-node loop unattributed and
    stamped a stale subject when a reset was dropped; neither can recur
    without this test naming the exact call.
    """
    calls = _builder_rejection_calls()
    assert len(calls) >= 40, f"expected the builder's rejection sites, found {len(calls)}"
    # The one rejection inside a component body with nothing to name: a blank
    # ``sources`` key. Its subject IS the missing name, so ``None`` is the
    # honest value; listed by message so a second such site cannot hide here.
    subjectless_in_body = {"set_pipeline sources keys must be non-empty source names."}
    wrong: list[str] = []
    for callee, call, in_component in calls:
        keyword = next((kw for kw in call.keywords if kw.arg == "rejected_component"), None)
        assert keyword is not None, f"{callee} at line {call.lineno} passes no rejected_component="
        says_none = isinstance(keyword.value, ast.Constant) and keyword.value.value is None
        message = call.args[1] if len(call.args) > 1 else None
        if in_component and says_none and isinstance(message, ast.Constant) and message.value in subjectless_in_body:
            continue
        if in_component and says_none:
            wrong.append(f"line {call.lineno}: {callee} inside a component body says rejected_component=None")
        if not in_component and not says_none:
            wrong.append(f"line {call.lineno}: {callee} outside any component body names a subject")
    assert not wrong, "\n".join(wrong)


# --- Fix 15: one candidate build validates each graph representation once ---
#
# ``_mutation_result`` used to compute a provisional ``new_state.validate()``
# that ``normalize_tool_result_validation`` unconditionally discarded and
# replaced with the request-scoped profile authority's walk over the SAME
# reconciled object. The builder now asks that authority once. The remaining
# whole-graph walks are the pre-reconcile mutation-blocking invariant check and
# the authoritative walk; per-component probes (one per source and transform)
# are unchanged.


def _record_state_walks(monkeypatch: pytest.MonkeyPatch) -> list[CompositionState]:
    walked: list[CompositionState] = []
    original = CompositionState.validate

    def _recording_validate(self: CompositionState) -> ValidationSummary:
        walked.append(self)
        return original(self)

    monkeypatch.setattr(CompositionState, "validate", _recording_validate)
    return walked


def _full_graph_walks(walked: list[CompositionState], final: CompositionState) -> list[CompositionState]:
    """Walks over a whole candidate graph, as opposed to one-component probes."""
    shape = (frozenset(final.sources), tuple(node.id for node in final.nodes), tuple(output.name for output in final.outputs))
    return [
        state
        for state in walked
        if (frozenset(state.sources), tuple(node.id for node in state.nodes), tuple(output.name for output in state.outputs)) == shape
    ]


_FIX15_CANDIDATE_FACTORIES = [
    pytest.param(_linear_args, id="linear"),
    pytest.param(_named_multi_source_queue_args, id="named_multi_source_queue"),
    pytest.param(_fork_coalesce_args, id="fork_coalesce"),
    pytest.param(_gate_args, id="gate"),
    pytest.param(_aggregation_args, id="aggregation"),
    pytest.param(_structured_llm_args, id="structured_llm"),
    pytest.param(_multi_output_args, id="multi_output"),
]


@pytest.mark.parametrize("factory", _FIX15_CANDIDATE_FACTORIES)
def test_candidate_build_walks_the_reconciled_state_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory: Any,
) -> None:
    """Two whole-graph walks per build, and never twice after reconciliation.

    The invariant walk precedes the risk card. Builds with no reviews to
    add keep the same object for the authoritative walk.
    """
    args = factory(tmp_path)
    context = _trained_context(data_dir=tmp_path)
    walked = _record_state_walks(monkeypatch)

    candidate = build_set_pipeline_candidate(args, _empty_state(), context)

    assert candidate.acceptable is True
    final = candidate.result.updated_state
    full = _full_graph_walks(walked, final)
    assert len(full) == 2, [id(state) for state in full]
    if factory is _structured_llm_args:
        before = full[0].to_dict()
        reviews = before["nodes"][0]["options"]["interpretation_requirements"]
        assert [(row["kind"], row["status"]) for row in reviews] == [("llm_prompt_template", "pending")]
        reviews.append(shield_review("classify", available=True))
        assert final.to_dict() == before
    else:
        assert full[0] is final
    assert full[1] is final
    probes = len(walked) - len(full)
    # One probe per source and per plugin-bearing node (transform, aggregation).
    assert probes == len(final.sources) + sum(1 for node in final.nodes if node.plugin is not None)


@pytest.mark.parametrize("factory", _FIX15_CANDIDATE_FACTORIES)
def test_candidate_validation_equals_a_fresh_authoritative_normalization(tmp_path: Path, factory: Any) -> None:
    """The single walk produces exactly what normalizing a provisional envelope did."""
    context = _trained_context(data_dir=tmp_path)

    candidate = build_set_pipeline_candidate(factory(tmp_path), _empty_state(), context)

    assert candidate.result._validation_snapshot_hash == context.catalog.snapshot.snapshot_hash
    provisional = replace(candidate.result, validation=candidate.result.updated_state.validate(), _validation_snapshot_hash=None)
    renormalized = normalize_tool_result_validation(provisional, context.catalog)
    assert renormalized is not provisional
    assert renormalized == candidate.result
    assert renormalized.validation == candidate.result.validation
    assert renormalized.to_dict() == candidate.result.to_dict()


def test_profile_lowering_still_validates_the_lowered_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: when lowering changes the graph, the lowered graph is walked.

    The authority's walk must run on the executable (lowered) representation,
    a different object with different content from the authored state the
    candidate carries; dropping the provisional walk must not drop this one.
    """
    (tmp_path / "outputs").mkdir(exist_ok=True)
    context, blob_id = _operator_profile_view(tmp_path)
    walked = _record_state_walks(monkeypatch)

    candidate = build_set_pipeline_candidate(_ab_multi_query_args(blob_id), _empty_state(), context)

    assert candidate.acceptable is True
    final = candidate.result.updated_state
    full = _full_graph_walks(walked, final)
    assert len(full) == 2, [id(state) for state in full]
    lowered = full[1]
    assert lowered is not final
    assert lowered != final
    assert full[0] is not lowered
    monkeypatch.undo()
    assert context.catalog.validate_authored_state(final).executable_state == lowered
    assert candidate.result.validation == context.catalog.validate_composition_state(final).validation
