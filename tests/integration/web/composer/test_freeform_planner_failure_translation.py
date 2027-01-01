"""Freeform planner failures are translated into safe HTTP outcomes.

These tests exercise ``PipelinePlannerError`` on the empty-pipeline path
through the real FastAPI stack and assert a deliberate safe status, a
``failed`` progress snapshot, a durable redacted disposition audit row, and no
raw provider content leak.

The planner's own LLM-call audit evidence (``attach_llm_calls`` +
``_plan_and_stage_empty_pipeline``) is already durable and is deliberately NOT
re-persisted here — these tests assert it survives alongside the new
disposition record, but the disposition record is a separate row.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, create_autospec
from uuid import UUID, uuid4

import httpx
import litellm
import pytest
import structlog
from litellm.exceptions import APIError as LiteLLMAPIError
from pydantic import SecretStr
from sqlalchemy import func, select

from elspeth.contracts.composer_messages import ComposerMessage, ToolResultMessage, lower_for_provider
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.contracts.composer_progress import CONTEXT_BUDGET_PROVIDER_REFUSAL_DETAIL, ComposerProgressReason
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer import hint_projection, pipeline_planner
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, diagnostic_evidence_identity
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.pipeline_planner import _HATCH_TRANSCRIPT_HEADER, _RESPONSE_REREQUEST_BUDGET
from elspeth.web.composer.progress import ComposerProgressRegistry
from elspeth.web.composer.redaction import redact_source_storage_path
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.visible_tool_event import VisibleToolEvent
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationContext, SessionOperationFenceLost
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    chat_messages_table,
    composer_async_operations_table,
    composition_proposals_table,
    composition_states_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.routes import create_session_router
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.fixtures.identities import ensure_test_identity, wire_test_pipeline_user_authority
from tests.helpers.advisor_review import parse_advisor_publication_review
from tests.helpers.composer_operations import install_composer_async_worker, settle_sync
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.web_sources import upload_source
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.composer.test_operation_outcome_persistence import _web_dispatch
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

# Distinctive token planted in every scripted provider payload / error so the
# leak assertions distinguish deliberately withheld prose from public output
# and value-free audit metadata.
_PROVIDER_LEAK_SENTINEL = "PROVIDER-LEAK-SENTINEL-9f13c7"
_WITHHELD_PROSE = f"I cannot help. {_PROVIDER_LEAK_SENTINEL}"

_EMPTY_INTENT = "Build a CSV to JSONL pipeline."
_PARITY_FIXTURE_DIR = Path(__file__).resolve().parents[4] / "evals" / "composer-parity" / "fixtures"
_COMPLETE_MULTI_CLAUSE_REQUESTS = (
    pytest.param(
        "Build a pipeline that reads customers.csv and writes results.jsonl.",
        id="ordinary-source-and-sink-clauses",
    ),
    pytest.param(
        "Build a pipeline that reads customers.csv and splits rows by country. Do not do that with a generic transform.",
        id="scoped-anaphoric-constraint",
    ),
    pytest.param(
        "Build a pipeline that reads customers.csv and writes results.jsonl. Do not add a generic transform.",
        id="scoped-negative-action-constraint",
    ),
    *(
        pytest.param(json.loads(path.read_text(encoding="utf-8"))["intent"], id=f"parity-{path.stem}")
        for path in sorted(_PARITY_FIXTURE_DIR.glob("*.json"))
    ),
)


@dataclass
class _Function:
    name: str
    arguments: str


@dataclass
class _ToolCall:
    id: str
    function: _Function


@dataclass
class _Message:
    content: str | None
    tool_calls: list[_ToolCall] = field(default_factory=list)


@dataclass
class _Choice:
    message: _Message


@dataclass
class _Response:
    choices: list[_Choice]
    usage: Mapping[str, object]
    model: str = "provider/planner-v1"
    id: str = "planner-request-1"


def _malformed_completion() -> Any:
    """An empty-reply overrun whose escape-hatch turn is also unusable.

    Empty no-tool-call replies exhaust the shared response budget and engage the escape
    hatch; the advisor then answers with malformed tool-call arguments, so the
    hatch is spent and the overrun's terminal MALFORMED_RESPONSE disposition
    stands. The malformed arguments carry the leak sentinel.
    """

    def _empty_reply() -> _Response:
        return _Response(
            choices=[_Choice(message=_Message(content="", tool_calls=[]))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    def _malformed_arguments() -> _Response:
        return _Response(
            choices=[
                _Choice(
                    message=_Message(
                        content=None,
                        tool_calls=[
                            _ToolCall(
                                id="call-1",
                                function=_Function(
                                    name="emit_pipeline_proposal",
                                    arguments=f"not strict json {_PROVIDER_LEAK_SENTINEL}",
                                ),
                            )
                        ],
                    )
                )
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    responses = [*(_empty_reply() for _ in range(_RESPONSE_REREQUEST_BUDGET + 1)), _malformed_arguments()]

    async def completion(**_kwargs: Any) -> _Response:
        return responses.pop(0)

    return completion


def _conversational_completion() -> Any:
    """Offline SDK reply; real ComposerServiceImpl still owns the turn and audit."""

    async def completion(**_kwargs: Any) -> _Response:
        return _Response(
            choices=[_Choice(message=_Message(content="No pipeline changes were requested."))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    return completion


def _malformed_cost_completion() -> Any:
    async def completion(**_kwargs: Any) -> _Response:
        return _Response(
            choices=[_Choice(message=_Message(content=_PROVIDER_LEAK_SENTINEL))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": "bad"},
        )

    return completion


def _timeout_completion() -> Any:
    """A provider timeout — trips the planner wall-clock TIMEOUT code."""

    async def completion(**_kwargs: Any) -> _Response:
        raise TimeoutError(_PROVIDER_LEAK_SENTINEL)

    return completion


def _provider_error_completion() -> Any:
    """A declared LiteLLM provider failure — trips the PROVIDER_ERROR code."""

    async def completion(**_kwargs: Any) -> _Response:
        raise LiteLLMAPIError(
            status_code=503,
            message=f"provider unavailable {_PROVIDER_LEAK_SENTINEL}",
            llm_provider="test-provider",
            model="test/planner",
        )

    return completion


def _build_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completion: Any,
    *,
    pending_llm_review: bool = False,
    composer_model: str = "test/planner",
    context_max_prompt_tokens: int = 200_000,
    planner_max_request_bytes: int = 960 * 1024,
    expose_provider_errors: bool = False,
    configure_endpoint: bool = False,
) -> tuple[SyncASGITestClient, Any, SessionServiceImpl]:
    """Wire a minimal real FastAPI app whose composer is a real ComposerServiceImpl.

    The provider double drives the real freeform routes through
    ``ComposerServiceImpl.compose`` →
    ``_plan_and_stage_empty_pipeline`` → ``plan_pipeline`` path so the scripted
    completion drives a genuine ``PipelinePlannerError``.
    """
    from fastapi import FastAPI

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.sqlite3'}")
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    sessions = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.freeform.planner.failure"),
    )

    settings = WebSettings(
        data_dir=tmp_path,
        composer_model=composer_model,
        composer_endpoint_base_url="https://example.test/v1" if configure_endpoint else None,
        composer_endpoint_api_key=SecretStr(uuid4().hex) if configure_endpoint else None,
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        llm_profiles={
            "offline-review": {
                "provider": "bedrock",
                "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                "region_name": "us-east-1",
            }
        }
        if pending_llm_review
        else {},
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=context_max_prompt_tokens,
        composer_planner_max_request_bytes=planner_max_request_bytes,
        composer_expose_provider_errors=expose_provider_errors,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )

    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider=composer_model.split("/", 1)[0], model=composer_model, reason=None),
    )
    if completion is not None:
        monkeypatch.setattr("litellm.acompletion", completion)

    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )

    app = FastAPI()
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=engine)

    async def mock_user() -> UserIdentity:
        return UserIdentity(user_id="alice", username="alice")

    app.dependency_overrides[get_current_user] = mock_user
    app.state.session_service = sessions
    app.state.sessions_telemetry = build_sessions_telemetry()
    app.state.session_engine = engine
    app.state.scoped_secret_resolver = None
    app.state.settings = settings
    app.state.composer_service = composer
    app.state.interpretation_surfacing = composer._interpretation_surfacing
    app.state.rate_limiter = ComposerRateLimiter(limit=100)
    app.state.catalog_service = create_catalog_service()
    runtime_policy = RuntimeWebPluginConfig.from_settings(settings)
    app.state.web_plugin_policy = compile_web_plugin_policy(
        registry=get_shared_plugin_manager(),
        settings=runtime_policy,
    )
    app.state.operator_profile_registry = OperatorProfileRegistry(
        policy=app.state.web_plugin_policy,
        settings=runtime_policy,
    )

    class _EmptyInventory:
        def has_server_ref(self, name: str) -> bool:
            return False

        def has_user_ref(self, principal: str, name: str) -> bool:
            return False

        def has_ref(self, principal: str, name: str) -> bool:
            return False

        def server_generation(self, name: str) -> str | None:
            return None

        def user_generation(self, principal: str, name: str) -> str | None:
            return None

    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(
        build_plugin_snapshot(
            policy=app.state.web_plugin_policy,
            catalog=app.state.catalog_service,
            profiles=app.state.operator_profile_registry,
            principal_scope="local:alice",
            secret_inventory=_EmptyInventory(),
            generation_key=b"freeform-planner-failure-policy-key",
        )
    )
    if pending_llm_review:
        # The real Web profile root is required for a profile-authored LLM
        # candidate; the legacy unrestricted root has no profile registry.
        composer = ComposerServiceImpl(
            app.state.catalog_service,
            settings,
            sessions_service=sessions,
            session_engine=engine,
            plugin_snapshot_factory=app.state.plugin_snapshot_factory.for_user_id,
            operator_profile_registry=app.state.operator_profile_registry,
        )
        app.state.composer_service = composer
        app.state.interpretation_surfacing = composer._interpretation_surfacing
    app.state.composer_progress_registry = ComposerProgressRegistry()
    app.include_router(create_session_router())
    install_composer_async_worker(app)

    # A truly unhandled route exception must surface as a 500 response (not be
    # re-raised into the test) so the pre-fix regression asserts on the wrong
    # STATUS rather than crashing — the point of the deterministic safe-response
    # criterion. Post-fix the route raises HTTPException, which FastAPI turns
    # into the expected safe status either way.
    client = SyncASGITestClient(app, raise_server_exceptions=False)
    return client, engine, sessions


def _disposition_rows(engine: Any) -> list[Any]:
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls, chat_messages_table.c.content)).all()
    return [
        row for row in rows if row.role == "audit" and row.tool_calls and row.tool_calls[0].get("_kind") == "planner_failure_disposition"
    ]


def _llm_audit_rows(engine: Any) -> list[Any]:
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    return [row for row in rows if row.role == "audit" and row.tool_calls and row.tool_calls[0].get("_kind") == "llm_call_audit"]


def _assert_no_sentinel_leak(
    engine: Any,
    response_text: str,
    *,
    expected_withheld_replies: int,
    expected_provider_failures: int = 0,
    expected_failure_class: str = "APIError",
    stored_rows: list[dict[str, Any]] | None = None,
) -> None:
    assert _PROVIDER_LEAK_SENTINEL not in response_text
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table)).mappings().all()
        operation = conn.execute(select(composer_async_operations_table)).mappings().one() if expected_provider_failures else None
    # Derive correlation from the physical-call records and persisted fence,
    # independently of the private envelopes being checked below.
    failure_status, failure_text = {
        "APIError": ("api_error", f"litellm.APIError: provider unavailable {_PROVIDER_LEAK_SENTINEL}"),
        "TimeoutError": ("timeout", _PROVIDER_LEAK_SENTINEL),
    }[expected_failure_class]
    failed_calls = [
        row
        for row in rows
        if row["role"] == "audit"
        and row["tool_calls"]
        and row["tool_calls"][0].get("_kind") == "llm_call_audit"
        and row["tool_calls"][0]["call"]["status"] == failure_status
    ]
    call_ids = {row["tool_calls"][0]["call"]["call_id"] for row in failed_calls}
    assert len(failed_calls) == len(call_ids) == expected_provider_failures
    if operation is not None:
        assert operation["status"] == "failed"
        assert all(row["session_id"] == operation["session_id"] and row["writer_principal"] == "compose_loop" for row in failed_calls)
    withheld_count = 0
    private_call_ids: set[str] = set()
    private_request_call_ids: set[str] = set()
    calls_by_id = {row["tool_calls"][0]["call"]["call_id"]: row["tool_calls"][0]["call"] for row in failed_calls}
    for row in stored_rows if stored_rows is not None else rows:
        fields = deepcopy(dict(row))
        calls = fields["tool_calls"]
        if calls and calls[0].get("_kind") == "composer_withheld_reply":
            assert fields["role"] == "audit"
            assert fields["content"] == _WITHHELD_PROSE
            assert calls == [
                {
                    "_kind": "composer_withheld_reply",
                    "schema": "composer.withheld-reply.v1",
                    "origin": "planner_prose_unadmitted",
                    "content_hash": hashlib.sha256(_WITHHELD_PROSE.encode()).hexdigest(),
                }
            ]
            withheld_count += 1
            # Only this precisely verified content is intentionally retained.
            # Check every other field without SQLAlchemy Row repr truncation.
            del fields["content"]
        if expected_provider_failures and calls and calls[0].get("_kind") == "composer_diagnostic_evidence":
            assert len(calls) == 1
            assert fields["role"] == "audit"
            assert fields["writer_principal"] == "compose_loop"
            if calls[0]["evidence"]["status"] == "operation_failure":
                assert operation is not None
                assert fields["content"] == "Private credential-filtered operation failure facts"
                assert fields["session_id"] == operation["session_id"]
                evidence = ComposerDiagnosticEvidence.from_envelope(
                    calls[0], expected_session_id=operation["session_id"], expected_operation_id=operation["session_operation_id"]
                )
                correlation = "operation:" + operation["operation_id"]
                assert evidence.tool_name == "composer_failure" and evidence.tool_call_id == correlation
                assert evidence.evidence_id == diagnostic_evidence_identity("operation-failure", correlation)
                assert evidence.operation_epoch == operation["session_operation_epoch"]
                assert evidence.arguments.content is not None and evidence.result.content is not None
                assert json.loads(evidence.arguments.content) == {
                    "durable_operation_id": operation["operation_id"],
                    "request_id": operation["request_id"],
                    "diagnostic_id": json.loads(operation["result_json"])["diagnostic_id"],
                    "failure_code": operation["failure_code"],
                    "correlation_kind": "internal_operation",
                }
                facts = json.loads(evidence.result.content)
                assert facts["record_type"] == "failure_facts"
                assert len(evidence.result.content.encode("utf-8")) <= 8192
                assert any(
                    node["class"] == expected_failure_class and {"disposition": "retained", "text": failure_text} in node["arguments"]
                    for node in facts["nodes"]
                )
                del calls[0]["evidence"]["result"]["content"]
                assert _PROVIDER_LEAK_SENTINEL not in json.dumps(fields, default=str)
                continue
            assert fields["content"] == "Private credential-filtered diagnostic facts"
            assert all(fields[key] is None for key in ("raw_content", "tool_call_id", "composition_state_id", "parent_assistant_id"))
            assert operation is not None
            assert fields["session_id"] == operation["session_id"]
            evidence = ComposerDiagnosticEvidence.from_envelope(
                calls[0], expected_session_id=operation["session_id"], expected_operation_id=operation["session_operation_id"]
            )
            assert evidence.operation_epoch == operation["session_operation_epoch"]
            if evidence.status == "provider_request":
                assert evidence.tool_name == "composer_provider_context"
                assert evidence.evidence_id == diagnostic_evidence_identity("provider-request", evidence.tool_call_id)
                assert evidence.tool_call_id in call_ids
                assert evidence.tool_call_id not in private_request_call_ids
                private_request_call_ids.add(evidence.tool_call_id)
                assert evidence.authority_arguments is None
                assert evidence.arguments.disposition == "retained"
                assert evidence.arguments.reasons == ()
                assert evidence.arguments.content is not None
                request = json.loads(evidence.arguments.content)
                assert set(request) == {"schema_version", "capture_boundary", "messages", "tools"}
                assert request["schema_version"] == "composer.provider-context.v1"
                assert request["capture_boundary"] == "prepared_litellm_messages_and_tools"
                call = calls_by_id[evidence.tool_call_id]
                assert stable_hash(request["messages"]) == call["messages_hash"]
                assert stable_hash(request["tools"]) == call["tools_spec_hash"]
                assert evidence.result.disposition == "not_returned"
                assert evidence.result.content is None
                assert evidence.result.reasons == ()
                assert evidence.wire_arguments.disposition == "unavailable"
                assert evidence.wire_arguments.content is None
                assert evidence.wire_arguments.reasons == ("not_recorded",)
                # Request bytes receive no sentinel exemption. The provider
                # exception is not appended to messages by the retry loop.
            else:
                assert evidence.tool_name == "composer_failure"
                assert evidence.status == "provider_failure"
                assert evidence.evidence_id == diagnostic_evidence_identity("provider-failure", evidence.tool_call_id)
                assert evidence.tool_call_id in call_ids
                assert evidence.tool_call_id not in private_call_ids
                private_call_ids.add(evidence.tool_call_id)
                assert evidence.authority_arguments is None
                for payload in (evidence.arguments, evidence.wire_arguments):
                    assert payload.disposition == "unavailable"
                    assert payload.content is None
                    assert payload.reasons == ("not_recorded",)
                assert evidence.result.disposition == "retained"
                assert evidence.result.reasons == ()
                assert evidence.result.content is not None
                assert json.loads(evidence.result.content) == {
                    "record_type": "failure_facts",
                    "termination": "complete",
                    "termination_reasons": [],
                    "omitted_edges": 0,
                    "trimmed_arguments": 0,
                    "edges": [],
                    "nodes": [
                        {
                            "id": 0,
                            "relation": "exception",
                            "class": expected_failure_class,
                            "suppressed_context": False,
                            "arguments": [{"disposition": "retained", "text": failure_text}],
                            "omitted_arguments": 0,
                        }
                    ],
                }
                # Retain the nonsensitive exception facts only in this exact private
                # receipt. Hashes and every sibling/metadata field remain scanned.
                del calls[0]["evidence"]["result"]["content"]
        assert _PROVIDER_LEAK_SENTINEL not in json.dumps(fields, default=str)
    assert withheld_count == expected_withheld_replies
    assert private_call_ids == call_ids
    assert private_request_call_ids == call_ids


def _assert_withheld_prose_is_not_visible_or_replayed(client: SyncASGITestClient, sessions: SessionServiceImpl, session_id: str) -> None:
    from elspeth.web.sessions.routes._helpers import _composer_chat_history

    visible = client.get(f"/api/sessions/{session_id}/messages")
    assert visible.status_code == 200, visible.text
    assert _PROVIDER_LEAK_SENTINEL not in visible.text
    all_views = client.get(
        f"/api/sessions/{session_id}/messages?include_tool_rows=true&include_raw_content=true&include_llm_audit=true&include_rejection_reasons=true"
    )
    assert all_views.status_code == 200, all_views.text
    assert _PROVIDER_LEAK_SENTINEL not in all_views.text
    stored = asyncio.run(sessions.get_messages(UUID(session_id)))
    assert _PROVIDER_LEAK_SENTINEL not in json.dumps(lower_for_provider(_composer_chat_history(stored)).messages)


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _registered_recipe_request(*, envelope_insertion: str) -> str:
    preamble = (
        "Please create a pipeline that processes the following customer rows. "
        "Each row should be processed two ways in parallel and combined into "
        "a single merged output row at outputs/merged.jsonl: path A keeps the "
        "original row unchanged, path B truncates the description field to 30 "
        "characters with suffix '...'. Combine both branches under separate "
        "keys `path_a` and `path_b` in each merged output row -- one input row "
        "produces one output row containing both branches side-by-side."
    )
    return (
        f"{preamble} {envelope_insertion} Customer rows (CSV):\n"
        "name,description\n"
        "alice,this is a moderately long description\n"
        "bob,short note"
    )


@pytest.mark.parametrize(
    "message",
    [
        "Do not build or run a pipeline",
        "Do anything but build the pipeline.",
        "Build no pipeline.",
        "Stop. Build nothing.",
        "Can you explain? Build nothing.",
        "Tell me: build or run?",
        "Do not: build a pipeline.",
        "Never: run the pipeline.",
        "Explain this pseudocode: BUILD pipeline",
        "Here is an example:\n build a pipeline",
        "If needed, build the pipeline.",
        "Tell me: then build the pipeline.",
        "Do not. Build the pipeline.",
        "Can you explain? Build the pipeline.",
        "Run the unit tests.",
        "Execute this shell command.",
        "Process my refund.",
        "Route my support ticket.",
        "Save this document.",
        "Wire the payment.",
        "Split the bill.",
        "Build the documentation.",
        "Build documentation for the pipeline.",
        "Build: no pipeline.",
        "Build the pipeline; without changing anything.",
        "Build or run the pipeline?",
        "Build the pipeline or run it.",
        "Build the pipeline if needed.",
        "Save this file.",
        "Process this data.",
        "Create a CSV.",
        "Do not then build the pipeline.",
        "Don't then build the pipeline.",
        "Never then run the pipeline.",
        "Do anything but then build the pipeline.",
        "Build neither a pipeline nor a workflow.",
        "Create neither a pipeline nor a workflow.",
        "Build none of the pipeline.",
        "Create zero pipeline.",
        "Build anything but a pipeline.",
        "Build anything except a pipeline.",
        "Build anything other than a pipeline.",
        "Build anything besides a pipeline.",
        "Build anything rather than a pipeline.",
        "Build the pipeline. Actually, do not.",
        "Build the pipeline. Actually, don't.",
        "Build! Never mind.",
        "Build the pipeline. Cancel that.",
        "Build the pipeline. Scratch that.",
        "Build the pipeline. Forget it.",
        "Build the pipeline. \"Actually, don't.",
        "Set this up for the meeting.",
        "Set it up for payroll.",
        "Set this up?",
        "Save this document about the pipeline.",
        "Execute this shell script for the pipeline.",
        "Route this bug report to the pipeline team.",
        "Process this request using pipeline terminology.",
        "Build the pipeline?",
        "Run the pipeline?",
        "Build the pipeline. Undo that.",
        "Build the pipeline. Revert that.",
        "Build the pipeline. Abort.",
        "Build the pipeline. Belay that.",
        "Build the pipeline. Hold off.",
        "Build the pipeline. Ignore that.",
        "Build the pipeline. Withdraw that request.",
        "Build the pipeline. I take that back.",
        "Build the pipeline. I changed my mind.",
        "Build the pipeline. On second thought, leave it.",
        "Build the pipeline. Actually, skip it.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Please do not do that.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Please don\u2019t do that.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Please do not proceed.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. I do not want that.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Stop.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Cancel it.",
        "Read the CSV documentation and explain how transforms work.",
        "Read customers.csv and explain how transforms work.",
        "Read customers.csv and explain the password policy.",
        "Read customers.csv and explain: write is a pipeline operation.",
        "Read customers.csv and summarize the data, then write a summary in this chat.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. It should not be built.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. I do not want you to build it.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Cancel the request.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Cancel my request.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Forget the build.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Disregard that request.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. I no longer want it.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. This is only an example, not a request.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Instead, explain what it would do.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Do not make any changes.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Don't change anything.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Do not process that request.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Do not save anything.",
        "Build a pipeline that reads customers.csv and writes results.jsonl. Do not update it.",
        "Avoid then build the pipeline.",
        "Refrain, then build the pipeline.",
        "Document then build the pipeline.",
        "Say then build the pipeline.",
        "Mention then build the pipeline.",
        _registered_recipe_request(envelope_insertion="Actually, cancel that."),
        _registered_recipe_request(envelope_insertion="Do not build this pipeline."),
        _registered_recipe_request(envelope_insertion="I changed my mind."),
        _registered_recipe_request(envelope_insertion="Undo that request."),
        'Please "do not" build the pipeline.',
        "Please 'do not' build the pipeline.",
        "Please \u201cdo not\u201d build the pipeline.",
        "Please \u2018do not\u2019 build the pipeline.",
        '"Never" build the pipeline.',
        'Build "no" pipeline.',
        'Can you "not" build the pipeline?',
    ],
)
def test_provider_can_answer_without_graph_mutation_for_any_request_wording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    """The planner chooses conversation; request wording never bypasses it."""

    # Every request gets one planner call and its real END review when the
    # provider chooses a conversational answer without authoring a graph.
    expected_primary_calls = 1
    completion = AsyncMock(spec=litellm.acompletion, side_effect=_conversational_completion())
    requests = []
    primary_requests = []
    advisor_requests = []

    async def physical_completion(**kwargs):
        request = deepcopy({"model": kwargs["model"], "messages": kwargs["messages"], "tools": kwargs.get("tools")})
        requests.append(request)
        if kwargs["model"] != "test/planner":
            assert kwargs["model"] == composer._settings.composer_advisor_model
            advisor_requests.append(request)
            assert len(advisor_requests) == 1, "An unbudgeted additional END transition must not occur"
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            assert review["current_request"] == message
            assert review["candidate_reply"] == "No pipeline changes were requested."
            assert review["saved_effects"]["saved_revision_count"] == 0
            assert review["saved_effects"]["net_changed"] is False
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "The reply reports no pipeline changes and makes no completion claim.",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            )
        primary_requests.append(request)
        assert len(primary_requests) <= expected_primary_calls, "An unbudgeted primary transition must not occur"
        return await completion(**kwargs)

    physical_sdk = AsyncMock(spec=litellm.acompletion, side_effect=physical_completion)
    client, engine, sessions = _build_app(tmp_path, monkeypatch, physical_sdk)
    session_id = client.post("/api/sessions", json={"title": "negated build"}).json()["id"]
    composer = client.app.state.composer_service
    ordinary_loop = AsyncMock(
        spec=composer._compose_loop,
        wraps=composer._compose_loop,
    )
    monkeypatch.setattr(composer, "_compose_loop", ordinary_loop)

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": message, "operation_id": str(uuid4()), "state_id": None},
    )

    assert settled.final.status_code == 200, settled.final.text
    result = settled.result()
    assert result["message"]["content"] == "No pipeline changes were requested."
    assert result["state"] is None and result["proposals"] == []
    ordinary_loop.assert_not_awaited()
    completion.assert_awaited_once()
    assert len(primary_requests) == expected_primary_calls
    assert len(advisor_requests) == 1
    assert physical_sdk.await_count == len(requests) == expected_primary_calls + 1
    assert requests == [*primary_requests, *advisor_requests]
    assert advisor_requests[0]["tools"] is None
    assert requests[0]["messages"][-1]["role"] == "user"
    planner_request = json.loads(requests[0]["messages"][-1]["content"])
    assert planner_request["intent"] == message
    assert planner_request["current_state"]["sources"] == {}
    assert planner_request["current_state"]["nodes"] == []
    assert planner_request["current_state"]["edges"] == []
    assert planner_request["current_state"]["outputs"] == []
    tool_names = {tool["function"]["name"] for tool in primary_requests[0]["tools"]}
    assert "emit_pipeline_proposal" in tool_names
    assert "set_pipeline" not in tool_names
    assert planner_request["retained_operation_history"] == {
        "availability": "available",
        "has_more": False,
        "outcomes": [],
        "scope": "Bounded retained failures for this authenticated session and actor; not complete lifetime history.",
        "interpretation": (
            "Saved revision counts describe operation-local persistence, not requested edits or request satisfaction. "
            "Unknown attribution is not zero progress. No retained failure does not establish prior success. "
            "These outcomes do not describe the current session head or this request's effects."
        ),
    }
    audit_rows = _llm_audit_rows(engine)
    assert len(audit_rows) == expected_primary_calls + 1
    actual_calls = [row.tool_calls[0]["call"] for row in audit_rows]
    assert len({call["call_id"] for call in actual_calls}) == expected_primary_calls + 1
    assert {call["messages_hash"] for call in actual_calls} == {stable_hash(request["messages"]) for request in requests}
    for request in requests:
        matching = [call for call in actual_calls if call["messages_hash"] == stable_hash(request["messages"])]
        assert len(matching) == 1
        assert matching[0]["tools_spec_hash"] == (stable_hash(request["tools"]) if request["tools"] is not None else None)
        assert matching[0]["model_requested"] == request["model"]
        assert matching[0]["status"] == "success"
    assert asyncio.run(sessions.list_composition_proposals(UUID(session_id))) == []
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_proposals_table)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0


@pytest.mark.parametrize(
    "message",
    [
        *_COMPLETE_MULTI_CLAUSE_REQUESTS,
        pytest.param('Build a pipeline that reads "input.csv" and writes rows to "output.csv".', id="quoted-paths"),
        pytest.param("Construct a workflow that reads input.csv and writes rows to output.csv.", id="paraphrase"),
        pytest.param("Please turn the uploaded CSV into a JSON file.", id="conversion"),
        pytest.param("Build a pipeline that reads input.csv and writes output.csv. Can you do that?", id="question"),
        pytest.param("Explain the pipeline.", id="explanation"),
        pytest.param('Explain why the string "source:csv" appears in the docs.', id="quoted-plugin"),
        pytest.param("Do not build a pipeline.", id="negation"),
    ],
)
def test_complete_multi_clause_request_enters_empty_pipeline_planner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    client, engine, _sessions = _build_app(tmp_path, monkeypatch, _timeout_completion())
    session_id = client.post("/api/sessions", json={"title": "multi-clause build"}).json()["id"]
    composer = client.app.state.composer_service
    ordinary_loop = AsyncMock(
        spec=composer._compose_loop,
        wraps=composer._compose_loop,
    )
    monkeypatch.setattr(composer, "_compose_loop", ordinary_loop)

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": message, "operation_id": str(uuid4()), "state_id": None},
    )

    status, body = settled.error()
    assert status == 504, settled.final.text
    ordinary_loop.assert_not_awaited()
    assert body["detail"]["failure_code"] == "provider_timeout"
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_proposals_table)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 0


@pytest.mark.parametrize(
    (
        "completion_factory",
        "expected_status",
        "expected_failure_code",
        "expected_planner_code",
        "expected_llm_audit_rows",
        "expected_withheld_replies",
    ),
    [
        # An empty (no-tool-call) reply is re-requested on the shared response
        # budget, the overrun engages the escape hatch, and the advisor's
        # malformed reply spends it — so every nudged attempt AND the hatch
        # call land as durable audit evidence alongside the terminal
        # MALFORMED_RESPONSE.
        (_malformed_completion, 502, "invalid_provider_response", "malformed_response", _RESPONSE_REREQUEST_BUDGET + 2, 0),
        (_timeout_completion, 504, "provider_timeout", "timeout", 1, 0),
        # LiteLLM API errors are the declared retryable provider failure, so
        # every configured physical attempt must be present in the audit.
        (_provider_error_completion, 503, "provider_unavailable", "provider_error", 3, 0),
        (_malformed_cost_completion, 503, "cost_unavailable", "cost_unavailable", 1, 0),
    ],
    ids=["malformed", "timeout", "provider_error", "cost_unavailable"],
)
def test_send_message_freeform_planner_failure_is_translated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completion_factory: Any,
    expected_status: int,
    expected_failure_code: str,
    expected_planner_code: str,
    expected_llm_audit_rows: int,
    expected_withheld_replies: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion_factory())
    session_id = client.post("/api/sessions", json={"title": "freeform planner failure"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )

    # (a) deliberate safe response, not an unhandled 500.
    status, body = settled.error()
    assert status == expected_status, settled.final.text
    assert body["detail"]["error_type"] == "composer_planner_failure"
    assert body["detail"]["failure_code"] == expected_failure_code
    # The raw planner code reaches the CLIENT, not just the durable audit row below.
    # `failure_code` buckets eleven codes into `invalid_provider_response`, so without
    # this a caller cannot tell a product terminal (the planner reached a verdict) from
    # a substrate fault (the process died) — they are the same 502 (elspeth-ad5628ecda).
    assert body["detail"]["planner_code"] == expected_planner_code

    # (b) a "failed" progress event is emitted.
    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress["phase"] == "failed"
    assert progress["reason"] is not None
    if expected_failure_code == "cost_unavailable":
        assert progress["reason"] == "service_setup_failed"
        assert "pricing" in progress["likely_next"]
        assert "administrator" in body["detail"]["detail"]

    # (c) exactly one durable closed failure-disposition record.
    disposition_rows = _disposition_rows(engine)
    assert len(disposition_rows) == 1
    assert disposition_rows[0].tool_calls[0]["failure_code"] == expected_failure_code
    assert disposition_rows[0].tool_calls[0]["surface"] == "freeform"
    # The raw planner code is forensically durable — the closed failure_code
    # buckets many codes and is useless for root-causing a live 5xx.
    assert disposition_rows[0].tool_calls[0]["planner_code"] == expected_planner_code

    # The already-durable planner LLM-call audit evidence still lands (and is
    # NOT re-persisted as a duplicate) alongside the disposition record.
    assert len(_llm_audit_rows(engine)) == expected_llm_audit_rows

    # (d) refused prose and nonsensitive failure facts retain dedicated private custody.
    expected_provider_failures = expected_llm_audit_rows if expected_planner_code in {"provider_error", "timeout"} else 0
    expected_failure_class = "TimeoutError" if expected_planner_code == "timeout" else "APIError"
    _assert_no_sentinel_leak(
        engine,
        settled.final.text,
        expected_withheld_replies=expected_withheld_replies,
        expected_provider_failures=expected_provider_failures,
        expected_failure_class=expected_failure_class,
    )
    _assert_withheld_prose_is_not_visible_or_replayed(client, sessions, session_id)
    captured = capsys.readouterr()
    assert _PROVIDER_LEAK_SENTINEL not in captured.out + captured.err + caplog.text

    if expected_provider_failures:
        with engine.connect() as conn:
            stored_rows = [dict(row) for row in conn.execute(select(chat_messages_table)).mappings()]
        # Each receipt family independently rejects corrupted metadata,
        # bindings, payloads, omissions and duplication.
        for receipt_status in ("provider_failure", "provider_request"):
            private_index = next(
                i
                for i, row in enumerate(stored_rows)
                if row["tool_calls"]
                and row["tool_calls"][0].get("_kind") == "composer_diagnostic_evidence"
                and row["tool_calls"][0]["evidence"]["status"] == receipt_status
            )
            for mutation in (
                "summary",
                "raw_content",
                "writer",
                "mixed",
                "hash",
                "operation",
                "epoch",
                "arguments",
                "missing",
                "duplicate",
            ):
                damaged = deepcopy(stored_rows)
                row = damaged[private_index]
                envelope = row["tool_calls"][0]
                if mutation == "summary":
                    row["content"] += _PROVIDER_LEAK_SENTINEL
                elif mutation == "raw_content":
                    row["raw_content"] = _PROVIDER_LEAK_SENTINEL
                elif mutation == "writer":
                    row["writer_principal"] = "route_user_message"
                elif mutation == "mixed":
                    row["tool_calls"].append({"_kind": "audit"})
                elif mutation == "hash":
                    envelope["evidence_sha256"] = "0" * 64
                elif mutation in {"operation", "epoch", "arguments"}:
                    # Recompute the envelope hash so the binding/payload assertion,
                    # rather than only the integrity hash, must reject the record.
                    if mutation == "operation":
                        envelope["operation_id"] = envelope["evidence"]["operation_id"] = str(uuid4())
                    elif mutation == "epoch":
                        envelope["operation_epoch"] += 1
                        envelope["evidence"]["operation_epoch"] = envelope["operation_epoch"]
                    else:
                        envelope["evidence"]["arguments"] = deepcopy(envelope["evidence"]["result"])
                    envelope["evidence_sha256"] = hashlib.sha256(canonical_json(envelope["evidence"]).encode()).hexdigest()
                elif mutation == "missing":
                    damaged.pop(private_index)
                else:
                    damaged.append(deepcopy(row))
                with pytest.raises((AssertionError, AuditIntegrityError)):
                    _assert_no_sentinel_leak(
                        engine,
                        settled.final.text,
                        expected_withheld_replies=expected_withheld_replies,
                        expected_provider_failures=expected_provider_failures,
                        expected_failure_class=expected_failure_class,
                        stored_rows=damaged,
                    )

    # Negative control: a marker leaked to an ordinary row must still fail,
    # even when the same database contains valid withheld-reply records.
    asyncio.run(
        sessions.add_message(
            UUID(session_id),
            "user",
            _PROVIDER_LEAK_SENTINEL,
            writer_principal="route_user_message",
        )
    )
    with pytest.raises(AssertionError):
        _assert_no_sentinel_leak(
            engine,
            settled.final.text,
            expected_withheld_replies=expected_withheld_replies,
            expected_provider_failures=expected_provider_failures,
            expected_failure_class=expected_failure_class,
        )


def test_hatch_integrity_failure_is_publicly_static_and_session_can_continue_and_revert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = "sample hatch integrity detail 719"
    fail_completion = _malformed_completion()
    continue_completion = _conversational_completion()
    following_turn = False

    async def completion(**kwargs: Any) -> _Response:
        if not following_turn:
            return await fail_completion(**kwargs)
        if "response_format" in kwargs:
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            )
        return await continue_completion(**kwargs)

    hatch_projection = Mock(spec=hint_projection.project_hatch_transcript, side_effect=AuditIntegrityError(canary))
    client, _engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    session = client.post("/api/sessions", json={"title": "Planner integrity recovery"})
    assert session.status_code == 201, session.text
    session_id = session.json()["id"]

    async def seed_versions() -> tuple[str, str]:
        version_ids = []
        for name in ("Earlier checkpoint", "Current checkpoint"):
            record = await sessions.save_composition_state(
                UUID(session_id),
                CompositionStateData(metadata_={"name": name, "description": ""}),
                provenance="session_seed",
            )
            version_ids.append(str(record.id))
        earlier_id, current_id = version_ids
        return earlier_id, current_id

    earlier_id, current_id = asyncio.run(seed_versions())
    session_path = f"/api/sessions/{session_id}"
    with monkeypatch.context() as hatch_patch:
        hatch_patch.setattr(hint_projection, "project_hatch_transcript", hatch_projection)
        failed = settle_sync(
            client,
            client.app,
            path=f"{session_path}/messages",
            body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": current_id},
        )

    hatch_projection.assert_called_once()
    status, body = failed.error()
    assert failed.final.json()["status"] == "failed"
    assert status == 500
    assert body["error_type"] == "audit_integrity_error"
    assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
    assert canary not in failed.final.text

    following_turn = True
    following = settle_sync(
        client,
        client.app,
        path=f"{session_path}/messages",
        body={"content": "What is in this pipeline?", "operation_id": str(uuid4()), "state_id": current_id},
    )
    assert following.final.json()["status"] == "completed", following.final.text
    assert following.result()["message"]["content"] == "No pipeline changes were requested."

    reverted = client.post(f"{session_path}/state/revert", json={"operation_id": str(uuid4()), "state_id": earlier_id})
    assert reverted.status_code == 200, reverted.text
    restored = reverted.json()
    assert restored["version"] == 3
    assert restored["derived_from_state_id"] == earlier_id
    assert restored["metadata"]["name"] == "Earlier checkpoint"


def test_hatch_session_fence_loss_reaches_worker_as_lease_lapsed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fit_request = pipeline_planner._fit_planner_context_budget
    hatch_attempts = 0

    def fit_with_fence_loss(**kwargs: Any) -> Any:
        nonlocal hatch_attempts
        if kwargs["surface"] == "hatch":
            hatch_attempts += 1
            raise SessionOperationFenceLost(FenceLossReason.TOKEN_MISMATCH)
        return fit_request(**kwargs)

    monkeypatch.setattr(pipeline_planner, "_fit_planner_context_budget", fit_with_fence_loss)
    client, _engine, _sessions = _build_app(tmp_path, monkeypatch, _malformed_completion())
    created = client.post("/api/sessions", json={"title": "Planner session lease"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4())},
    )

    assert hatch_attempts == 1
    assert settled.final.json()["status"] == "failed"
    status, body = settled.error()
    assert status == 503, settled.final.text
    assert body["detail"]["error_type"] == "operation_failed"
    assert body["detail"]["detail"] == (
        "This request stopped because the server was too busy to keep its hold on the session. Reload to see what was saved, then resubmit."
    )


@pytest.mark.parametrize("stored_shape", ["missing-variant", "current", "invalid-variant"])
def test_compose_turn_refuses_damaged_tool_history_and_projects_current_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_shape: str,
) -> None:
    fail_completion = _malformed_completion()
    ordinary_completion = _conversational_completion()
    requests: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> _Response:
        assert stored_shape != "missing-variant", "Incomplete history must fail before provider dispatch"
        if "response_format" in kwargs:
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            )
        requests.append(deepcopy(kwargs))
        if len(requests) <= _RESPONSE_REREQUEST_BUDGET + 1:
            return await fail_completion(**kwargs)
        return await ordinary_completion(**kwargs)

    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    created = client.post("/api/sessions", json={"title": "Stored discovery evidence"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    path = f"/api/sessions/{session_id}/messages"

    async def seed() -> tuple[str, str, str, list[dict[str, object]]]:
        result, invocation = await _web_dispatch("get_plugin_schema")
        content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
        selected = serialize_admitted_discovery_result(admit_discovery_result("get_plugin_schema", result))
        with fenced_operation_context(engine, session_id) as context:
            visible = VisibleToolEvent.capture(
                context=context,
                request_id=None,
                tool_call_id=invocation.tool_call_id,
                tool_name=invocation.tool_name,
                received_arguments=invocation.arguments_canonical,
                effective_arguments=invocation.arguments_canonical,
                selected_result=selected,
                result_variant=ToolResultVariant.COMPLETED,
                display_arguments=envelope["invocation"]["arguments_canonical"],
                display_result=content,
            )
            payload = json.loads(visible.payload_json)
            selected_result = payload["selected_result"]
            assert type(selected_result) is str
            envelopes = [envelope, visible.to_envelope()]
            row = await sessions.add_message(
                session_id,
                "audit",
                content,
                tool_calls=envelopes,
                writer_principal="compose_loop",
                session_operation_context=context,
            )
        if stored_shape == "missing-variant":
            del envelope["invocation"]["result_variant"], envelope["invocation"]["display_result_variant"]
            with engine.begin() as conn:
                conn.execute(chat_messages_table.update().where(chat_messages_table.c.id == str(row.id)).values(tool_calls=envelopes))
        elif stored_shape == "invalid-variant":
            invalid = visible.to_envelope()
            payload = json.loads(visible.payload_json)
            payload["result_variant"] = "unknown"
            serialized = json.dumps(payload, ensure_ascii=False)
            invalid.update(payload_json=serialized, payload_hash=hashlib.sha256(serialized.encode()).hexdigest())
            with engine.begin() as conn:
                conn.execute(
                    chat_messages_table.update().where(chat_messages_table.c.id == str(row.id)).values(tool_calls=[envelope, invalid])
                )
        return str(row.id), selected_result, content, envelopes

    event_id, selected, display, envelopes = asyncio.run(seed())
    settled = settle_sync(client, client.app, path=path, body={"content": _EMPTY_INTENT, "operation_id": str(uuid4())})
    if stored_shape == "missing-variant":
        assert settled.final.json()["status"] == "failed", settled.final.text
        status, body = settled.error()
        assert status == 500 and body["error_type"] == "audit_integrity_error"
        assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
        assert requests == []
        return
    if stored_shape == "invalid-variant":
        status, body = settled.error()
        assert status == 500 and body["error_type"] == "audit_integrity_error"
        assert not any(
            message["role"] == "user" and message["content"].startswith(_HATCH_TRANSCRIPT_HEADER)
            for request in requests
            for message in request["messages"]
        )
        return

    assert settled.final.json()["status"] == "completed", settled.final.text
    assert settled.result()["message"]["content"] == "No pipeline changes were requested."
    assert len(requests) == _RESPONSE_REREQUEST_BUDGET + 2
    hatch_request = requests[-1]
    (hatch_message,) = (
        message["content"]
        for message in hatch_request["messages"]
        if message["role"] == "user" and message["content"].startswith(_HATCH_TRANSCRIPT_HEADER)
    )
    packet = json.loads(hatch_message.removeprefix(_HATCH_TRANSCRIPT_HEADER))
    (event,) = (event for event in packet["events"] if event["event_id"] == event_id)
    assert event["tool_name"] == "get_plugin_schema"
    (invocation,) = event["legacy_invocations"]
    assert json.loads(invocation["arguments_canonical"]) == {"plugin_type": "source", "name": "csv"}
    assert invocation["result_hash"] == hashlib.sha256(display.encode()).hexdigest()

    def csv_hints(result: str) -> list[Any]:
        card = json.loads(result)["data"]
        assert card["name"] == "csv"
        return card["composer_hints"]

    offered = {tool["function"]["name"] for tool in hatch_request["tools"]}
    assert "get_plugin_schema" in offered
    selected_hints = csv_hints(selected)
    excluded_hints = [hint for hint in selected_hints if not set(hint["requires_tools"]) <= offered]
    assert excluded_hints
    assert all(json.dumps(hint["text"], ensure_ascii=False)[1:-1] not in hatch_message for hint in excluded_hints)
    with engine.connect() as conn:
        stored = conn.execute(
            select(chat_messages_table.c.content, chat_messages_table.c.tool_calls).where(chat_messages_table.c.id == event_id)
        ).one()
    assert stored.content == display
    assert stored.tool_calls == envelopes

    assert event["history_availability"] == "ordinary_visible_event_secret_redacted"
    assert csv_hints(event["content"]) == [hint["text"] for hint in selected_hints if set(hint["requires_tools"]) <= offered]
    assert invocation["result_canonical"] == display
    canonical = json.loads(invocation["result_canonical"])
    assert canonical["success"] is True
    assert "_unknown_response" in canonical
    assert "data" not in canonical


@pytest.mark.parametrize("reader", ["hatch-transcript", "hatch-request-build", "advisor", "loop-request-build"])
def test_stored_incomplete_planner_schema_fails_the_turn_with_integrity_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    from elspeth.contracts.composer_result_origin import ToolResultOrigin
    from elspeth.contracts.prompt_guard import PromptGuardContentPart
    from elspeth.web.composer import service as composer_service
    from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
    from tests.unit.web.composer.test_discovery_only_hint_projection import _incomplete_planner_card

    requests: list[dict[str, Any]] = []
    empty = _malformed_completion()
    conversational = _conversational_completion()

    async def completion(**kwargs: Any) -> _Response:
        requests.append(deepcopy(kwargs))
        return cast(_Response, await (conversational if reader == "advisor" else empty)(**kwargs))

    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    created = client.post("/api/sessions", json={"title": "Stored planner schema"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])

    async def seed() -> None:
        result, invocation = await _web_dispatch("get_plugin_schema")
        content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
        selected = json.loads(serialize_admitted_discovery_result(admit_discovery_result("get_plugin_schema", result)))
        assert selected["success"] is True
        selected["data"] = _incomplete_planner_card()
        with fenced_operation_context(engine, session_id) as context:
            event = VisibleToolEvent.capture(
                context=context,
                request_id=None,
                tool_call_id=invocation.tool_call_id,
                tool_name=invocation.tool_name,
                received_arguments=envelope["invocation"]["arguments_canonical"],
                effective_arguments=envelope["invocation"]["arguments_canonical"],
                selected_result=json.dumps(selected),
                result_variant=ToolResultVariant.PLANNER_SCHEMA,
                display_arguments=envelope["invocation"]["arguments_canonical"],
                display_result=content,
                display_result_variant=ToolResultVariant.COMPLETED,
            )
            await sessions.add_message(
                session_id,
                "audit",
                content,
                tool_calls=[envelope, event.to_envelope()],
                writer_principal="compose_loop",
                session_operation_context=context,
            )

    asyncio.run(seed())
    rebuilt_tool_rows: list[ToolResultMessage] = []

    def rebuild_stored_tool_row(transcript: AdvisorVisibleTranscript) -> ToolResultMessage:
        (event,) = [
            event
            for event in json.loads(transcript.provider_json)["events"]
            if event["source"] == "persisted_session" and event.get("selected_variant") == "planner_schema"
        ]
        (invocation,) = event["legacy_invocations"]
        return ToolResultMessage(
            invocation["tool_call_id"],
            event["content"],
            (PromptGuardContentPart(event["content"]),),
            ToolResultOrigin("get_plugin_schema", ToolResultVariant.PLANNER_SCHEMA),
        )

    if reader == "hatch-request-build":
        # The real hatch transcript renders first. Carry its stored selected
        # result as an attributed tool row for the later request-build reader,
        # so the test exercises the exception handler around await call_model.
        project_messages = hint_projection.project_request_messages

        def retain_stored_as_message(transcript: AdvisorVisibleTranscript, _offered: frozenset[str]) -> AdvisorVisibleTranscript:
            rebuilt_tool_rows.append(rebuild_stored_tool_row(transcript))
            return transcript

        def project_with_stored_tool(messages: list[ComposerMessage], offered: frozenset[str]) -> list[ComposerMessage]:
            return project_messages([*messages, *rebuilt_tool_rows], offered)

        monkeypatch.setattr(hint_projection, "project_hatch_transcript", retain_stored_as_message)
        monkeypatch.setattr(hint_projection, "project_request_messages", project_with_stored_tool)
    elif reader == "loop-request-build":
        # Ordinary loop history omits stored tool rows. Use the same stored
        # selected result to exercise the loop's in-request tool-row reader.
        prepare_delivery = ComposerServiceImpl._prepare_primary_delivery

        async def prepare_with_stored_tool(service: ComposerServiceImpl, **kwargs: Any) -> Any:
            evidence = kwargs["turn_evidence"]
            assert evidence is not None
            row = rebuild_stored_tool_row(evidence.transcript.snapshot())
            rebuilt_tool_rows.append(row)
            return await prepare_delivery(service, **(kwargs | {"messages": [*kwargs["messages"], row]}))

        monkeypatch.setattr(composer_service, "_state_is_structurally_empty", lambda _state: False)
        monkeypatch.setattr(ComposerServiceImpl, "_prepare_primary_delivery", prepare_with_stored_tool)

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4())},
    )
    terminal = settled.final.json()
    assert terminal["status"] == "failed", settled.final.text
    assert terminal["error"]["http_status"] == 500
    body = terminal["error"]["body"]
    assert body["error_type"] == "audit_integrity_error"
    assert body["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
    expected_requests = {"advisor": 1, "loop-request-build": 0}
    assert len(requests) == expected_requests.get(reader, _RESPONSE_REREQUEST_BUDGET + 1)
    if reader in {"hatch-request-build", "loop-request-build"}:
        assert len(rebuilt_tool_rows) == 1


_CONTEXT_BUDGET_DETAIL = "The request for this turn exceeded ELSPETH's byte limit."


def test_send_message_planner_context_budget_refusal_names_its_cause_on_the_operation_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A planner request whose protected content exceeds the byte maximum is refused before any provider call.

    There is no call record, so the operation record is where the refusal, the
    ceiling it hit and the largest component must be found.
    """
    provider = AsyncMock(spec=litellm.acompletion, side_effect=AssertionError("a context budget refusal makes no provider call"))
    # Was: a 1,000-token setting (context_ceiling_tokens). Now: the token estimate no longer stops a planner
    # request (see the next test), so the refusal this test pins is the byte maximum's: 1,000 bytes, which the
    # system skill alone exceeds.
    client, engine, _sessions = _build_app(tmp_path, monkeypatch, provider, planner_max_request_bytes=1_000)
    session_id = client.post("/api/sessions", json={"title": "planner context budget refusal"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )

    status, body = settled.error()
    detail = body["detail"]
    # The same status as the compose loop's refusal of the same condition: the request, not the server, is at fault.
    assert status == 422, settled.final.text
    assert detail["error_type"] == "composer_planner_failure"
    assert detail["failure_code"] == "context_budget_exceeded"
    assert detail["planner_code"] == "context_budget_exhausted"
    assert detail["detail"] == _CONTEXT_BUDGET_DETAIL
    assert detail["detail_codes"] == ["context_ceiling_bytes", "largest_component_system"]
    provider.assert_not_awaited()
    assert _llm_audit_rows(engine) == []

    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress["phase"] == "failed"
    assert progress["reason"] == "context_budget_exceeded"
    assert (
        progress["likely_next"]
        == "Check this turn's saved progress. Then shorten your message, upload long text as a file, or ask for less at once."
    )

    (disposition,) = _disposition_rows(engine)
    assert disposition.tool_calls[0]["failure_code"] == "context_budget_exceeded"
    assert disposition.tool_calls[0]["rejection_codes"] == ["context_ceiling_bytes", "largest_component_system"]

    operation_id = settled.accepted.json()["operation_id"]
    with engine.connect() as conn:
        operation = (
            conn.execute(select(composer_async_operations_table).where(composer_async_operations_table.c.operation_id == operation_id))
            .mappings()
            .one()
        )
    assert operation["status"] == "failed"
    assert operation["failure_code"] == "http_error"
    recorded = json.loads(operation["result_json"])
    assert recorded["error_type"] == "context_budget_exceeded"
    assert recorded["body"]["detail"]["failure_code"] == "context_budget_exceeded"
    assert recorded["body"]["detail"]["detail"] == _CONTEXT_BUDGET_DETAIL
    assert recorded["body"]["detail"]["detail_codes"] == ["context_ceiling_bytes", "largest_component_system"]

    history = client.get(f"/api/sessions/{session_id}/operations", params={"operation_id": operation_id})
    assert history.status_code == 200, history.text
    (outcome,) = history.json()["items"]
    assert outcome["failure_code"] == "http_error"
    assert outcome["error_type"] == "context_budget_exceeded"


_PROVIDER_CAPACITY_DETAIL = CONTEXT_BUDGET_PROVIDER_REFUSAL_DETAIL


@pytest.mark.parametrize("control", [False, True], ids=["refusal", "ascii-control"])
@pytest.mark.usefixtures("clean_provider_environment")
def test_openrouter_environment_header_refusal_on_real_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: bool) -> None:
    import httpx

    marker = uuid4().hex
    key = "OPENROUTER_API_KEY"
    monkeypatch.setenv(key, "synthetic")  # secret-scan: allow-this-line
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://router.example.test/api/v1")
    monkeypatch.setattr(litellm, "api_key", None)
    monkeypatch.setattr(litellm, "openrouter_key", None)
    monkeypatch.setattr(litellm, "api_base", None)
    client, engine, _ = _build_app(tmp_path, monkeypatch, None, composer_model="openrouter/openai/gpt-4o-mini")
    dispatched: list[bool] = []
    builds: list[str] = []
    encoding_markers: list[bool] = []
    build = httpx.AsyncClient.build_request
    transport_for_url = httpx.AsyncClient._transport_for_url

    def record_build(self: httpx.AsyncClient, method: str, url: str | httpx.URL, **kwargs: Any) -> httpx.Request:
        if httpx.URL(url).host == "router.example.test":
            builds.append(method)
        try:
            return build(self, method, url, **kwargs)
        except UnicodeEncodeError as error:
            encoding_markers.append(marker in error.object)
            raise

    def respond(request: httpx.Request) -> httpx.Response:
        dispatched.append(request.headers.get("authorization") == f"Bearer {marker}")
        return httpx.Response(401, json={"error": {"message": "Control response", "code": 401}})

    def transport(self: httpx.AsyncClient, url: httpx.URL) -> httpx.AsyncBaseTransport:
        selected = transport_for_url(self, url)
        return selected if isinstance(selected, httpx.ASGITransport) else httpx.MockTransport(respond)

    monkeypatch.setattr(httpx.AsyncClient, "build_request", record_build)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", transport)
    session_id = client.post("/api/sessions", json={"title": "header admission"}).json()["id"]
    gateway = pipeline_planner._litellm_acompletion
    failures: list[Exception] = []

    async def observed(**kwargs: Any) -> Any:
        assert kwargs.get("api_key") is None
        try:
            return await gateway(**kwargs)
        except Exception as exc:
            failures.append(exc)
            raise

    monkeypatch.setattr(pipeline_planner, "_litellm_acompletion", observed)
    monkeypatch.setenv(key, marker if control else marker + "é")
    try:
        settled = settle_sync(
            client,
            client.app,
            path=f"/api/sessions/{session_id}/messages",
            body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
        )
        if control:
            assert builds and dispatched and all(dispatched)
            return

        with engine.connect() as conn:
            rows = conn.execute(select(chat_messages_table)).all()
            operations = conn.execute(select(composer_async_operations_table)).all()
        calls = _llm_call_records(engine)
        pending: list[BaseException] = list(failures)
        seen: set[int] = set()
        chain = []
        while pending:
            error = pending.pop()
            if id(error) in seen:
                continue
            seen.add(id(error))
            chain.append((error, str(error), error.args, vars(error)))
            pending.extend(link for link in (error.__cause__, error.__context__) if link is not None)
        evidence = {
            "chain": repr(chain),
            "messages": repr([tuple(row) for row in rows]),
            "operations": repr([tuple(row) for row in operations]),
            "calls": repr(calls),
        }
        marked = [name for name, data in evidence.items() if marker in data]
        assert not marked, f"Unexpected marker {marker} in {marked} (request builds {builds}, encoding markers {encoding_markers})"
        assert not builds and not encoding_markers and not dispatched
        (operation,) = operations
        assert operation.status == "failed"
        (failure,) = failures
        assert key in str(failure)
        assert failure.__cause__ is failure.__context__ is None
        status, body = settled.error()
        assert status == 503 and body["detail"]["planner_code"] == "provider_error"
        assert marker not in repr((body, settled.final.text))
        (call,) = calls
        assert call["call_id"] and call["status"] == "api_error"
        assert call["error_class"] == "InvalidHTTPHeaderValue"
        assert call["error_message"] == "Outbound HTTP header value rejected."
        assert any(row.role == "user" and row.content == _EMPTY_INTENT for row in rows)
        assert not any(
            item.get("_kind") == "composer_diagnostic_evidence" and item["evidence"]["status"] == "provider_failure"
            for row in rows
            for item in row.tool_calls or ()
        )
    finally:
        engine.dispose()


def _llm_call_records(engine: Any) -> list[dict[str, Any]]:
    return [row.tool_calls[0]["call"] for row in _llm_audit_rows(engine)]


@pytest.mark.usefixtures("clean_provider_environment")
@pytest.mark.parametrize("route", ["messages", "recompose", "planner"])
@pytest.mark.parametrize("failure", ["identity", "route"])
def test_changed_provider_configuration_cancels_one_attempt_and_translates_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, failure: str
) -> None:
    provider = AsyncMock(spec=litellm.acompletion, side_effect=AssertionError("A cancelled attempt must not enter the SDK"))
    client, engine, sessions = _build_app(
        tmp_path, monkeypatch, provider, composer_model="azure/primary", configure_endpoint=True, expose_provider_errors=True
    )
    try:
        if failure == "identity":
            monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", _PROVIDER_LEAK_SENTINEL)
        else:
            monkeypatch.setattr(litellm, "get_llm_provider", lambda **_: ("primary", "openai", None, None))
        session_id, status, body = _run_provider_failure_turn(client, sessions, tmp_path, route)
        assert status == (503 if route == "planner" else 502), body
        detail = body["detail"]
        if route == "planner":
            assert detail["error_type"] == "composer_planner_failure"
            assert detail["planner_code"] == "provider_error"
            [disposition] = _disposition_rows(engine)
            assert disposition.tool_calls[0]["planner_code"] == "provider_error"
        else:
            assert detail["error_type"] == "llm_unavailable"
            assert detail["detail"] == ("ProviderCredentialConflict" if failure == "identity" else "ProviderRouteMismatch")
        assert "provider_detail" not in detail and "AZURE_OPENAI_AD_TOKEN" not in repr(body)
        provider.assert_not_awaited()
        assert _llm_call_records(engine) == []
        rows = asyncio.run(sessions.get_messages(UUID(session_id), limit=None))
        [cancelled] = [row for row in rows if row.role == "audit" and row.tool_calls is None]
        assert json.loads(cancelled.content)["kind"] == "provider_attempt.cancelled_before_dispatch"
        assert _PROVIDER_LEAK_SENTINEL not in repr((body, rows))
    finally:
        engine.dispose()


def _run_provider_failure_turn(
    client: SyncASGITestClient, sessions: SessionServiceImpl, tmp_path: Path, route: str
) -> tuple[str, int, dict[str, Any]]:
    session_id = client.post("/api/sessions", json={"title": "Provider response"}).json()["id"]
    state_id = None
    if route != "planner":
        # An existing graph exercises the primary model without the empty-graph planner.
        source_dir = tmp_path / "blobs" / session_id
        source_dir.mkdir(parents=True)
        (source_dir / "input.csv").write_text("name\nAlice\n", encoding="utf-8")
        saved = asyncio.run(
            sessions.save_composition_state(
                UUID(session_id),
                CompositionStateData(
                    sources={
                        "source": {
                            "plugin": "csv",
                            "on_success": "rows",
                            "on_validation_failure": "discard",
                            "options": {"path": str(source_dir / "input.csv"), "schema": {"mode": "observed"}},
                        }
                    },
                    metadata_={"name": "Current", "description": ""},
                ),
                provenance="session_seed",
            )
        )
        state_id = str(saved.id)
    body: dict[str, Any] = {"operation_id": str(uuid4()), "state_id": state_id}
    if route == "recompose":
        user = asyncio.run(sessions.add_message(UUID(session_id), "user", _EMPTY_INTENT, writer_principal="route_user_message"))
        body["expected_user_message_id"] = str(user.id)
    else:
        body["content"] = _EMPTY_INTENT
    endpoint = "recompose" if route == "recompose" else "messages"
    settled = settle_sync(client, client.app, path=f"/api/sessions/{session_id}/{endpoint}", body=body)
    status, payload = settled.error()
    return session_id, status, payload


@pytest.mark.usefixtures("clean_provider_environment")
@pytest.mark.parametrize("route", ["messages", "recompose"])
@pytest.mark.parametrize("failure", ["transport", "header", "ordinary"])
def test_primary_provider_failure_has_one_durable_receipt_and_safe_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, failure: str
) -> None:
    import httpx
    from openai import APIConnectionError

    async def dispatch(**kwargs: object) -> None:
        if failure == "ordinary":
            raise ValueError("ordinary callback error")
        if failure == "transport":
            raise APIConnectionError(request=httpx.Request("POST", "https://example.invalid")) from httpx.LocalProtocolError(
                _PROVIDER_LEAK_SENTINEL
            )
        pytest.fail("header refusal reached the SDK")

    provider = AsyncMock(spec=litellm.acompletion, side_effect=dispatch)
    client, engine, sessions = _build_app(tmp_path, monkeypatch, provider, composer_model="openai/gpt-4o", expose_provider_errors=True)
    try:
        if failure == "header":
            monkeypatch.setenv("OPENAI_ORG_ID", _PROVIDER_LEAK_SENTINEL + "é")
        session_id, status, body = _run_provider_failure_turn(client, sessions, tmp_path, route)
        assert status == (500 if failure == "ordinary" else 502), body
        expected = {"transport": "ProviderTransportEncodingFailure", "header": "InvalidHTTPHeaderValue", "ordinary": "ValueError"}
        assert provider.await_count == (0 if failure == "header" else 1)
        [call] = _llm_call_records(engine)
        assert call["status"] == "api_error" and call["error_class"] == expected[failure]
        assert call["call_id"]
        assert not _disposition_rows(engine)
        if failure == "ordinary":
            assert body["detail"]["error_type"] == "operation_failed"
        else:
            assert body["detail"]["error_type"] == "llm_unavailable"
            assert body["detail"]["detail"] == expected[failure]
            assert "provider_detail" not in body["detail"]
            progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
            assert progress["phase"] == "failed" and progress["reason"] == "provider_unavailable"
        assert _PROVIDER_LEAK_SENTINEL not in repr((body, call))
    finally:
        engine.dispose()


@pytest.mark.usefixtures("clean_provider_environment")
def test_planner_transport_encoding_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AsyncMock(spec=litellm.acompletion, side_effect=UnicodeEncodeError("utf-8", "\ud800", 0, 1, _PROVIDER_LEAK_SENTINEL))
    client, engine, _ = _build_app(tmp_path, monkeypatch, provider)
    try:
        session_id = client.post("/api/sessions", json={"title": "Planner transport"}).json()["id"]
        settled = settle_sync(
            client,
            client.app,
            path=f"/api/sessions/{session_id}/messages",
            body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
        )
        status, body = settled.error()
        assert status == 503 and body["detail"]["planner_code"] == "provider_error"
        provider.assert_awaited_once()
        (call,) = _llm_call_records(engine)
        assert call["status"] == "api_error" and call["error_class"] == "ProviderTransportEncodingFailure"
        assert call["error_message"] == "Provider request encoding or framing failed."
        with engine.connect() as conn:
            rows = conn.execute(select(chat_messages_table)).all()
        assert _PROVIDER_LEAK_SENTINEL not in repr((body, settled.final.text, [tuple(row) for row in rows]))
        receipts = {
            item["evidence"]["status"]: item["evidence"]
            for row in rows
            for item in row.tool_calls or ()
            if item.get("_kind") == "composer_diagnostic_evidence" and item["evidence"]["tool_call_id"] == call["call_id"]
        }
        assert receipts["provider_request"]["arguments"]["disposition"] == "retained"
        graph = json.loads(receipts["provider_failure"]["result"]["content"])
        assert graph["nodes"][0] == {"class": "builtins.UnicodeEncodeError", "id": 0, "relation": "exception"}
    finally:
        engine.dispose()


def test_send_message_planner_request_over_the_token_estimate_is_sent_and_its_record_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A planner request estimated over the token setting and under the byte maximum reaches the provider.

    Was (this setting, in the test above): refused before any provider call, ``context_ceiling_tokens``.
    Now the provider is called. Here the gateway rejects the request for a reason not recognised as
    size, so the user sees the existing provider failure, while the persisted call record says the
    request went out over the estimate.
    """
    provider = AsyncMock(
        spec=litellm.acompletion,
        side_effect=litellm.BadRequestError(
            message=f"GatewayError - request rejected by policy {_PROVIDER_LEAK_SENTINEL}", model="test/planner", llm_provider="openai"
        ),
    )
    # 1,000 tokens at the shipped 3.0 bytes per token: the system skill alone is estimated over the setting.
    client, engine, _sessions = _build_app(tmp_path, monkeypatch, provider, context_max_prompt_tokens=1_000)
    session_id = client.post("/api/sessions", json={"title": "planner over the estimate"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )

    status, body = settled.error()
    assert status == 503, settled.final.text
    assert body["detail"]["failure_code"] == "provider_unavailable"
    assert body["detail"]["planner_code"] == "provider_error"
    assert provider.await_count == 1
    (call,) = _llm_call_records(engine)
    assert call["status"] == "bad_request_error"
    assert call["error_message"] == "BadRequestError"
    assert call["context_budget"]["over_estimate"] is True
    assert call["context_budget"]["max_prompt_tokens"] == 1_000
    assert call["context_budget"]["estimated_tokens_after"] > 1_000
    assert _PROVIDER_LEAK_SENTINEL not in settled.final.text


@pytest.mark.parametrize("expose_provider_errors", [False, True], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize(
    "rejection",
    [
        pytest.param(
            lambda: litellm.ContextWindowExceededError(
                message=f"BedrockException: Context Window Error - Input is too long for requested model. {_PROVIDER_LEAK_SENTINEL}",
                model="bedrock/anthropic.claude-opus-4-8",
                llm_provider="bedrock",
            ),
            id="bedrock-context-window-class",
        ),
        pytest.param(
            lambda: litellm.BadRequestError(
                message=f"GatewayError - prompt is too long: 251000 tokens > 200000 maximum {_PROVIDER_LEAK_SENTINEL}",
                model="test/planner",
                llm_provider="openai",
            ),
            id="gateway-400-wording",
        ),
    ],
)
def test_send_message_planner_gateway_length_rejection_is_the_provider_size_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rejection: Any,
    expose_provider_errors: bool,
) -> None:
    """The compose loop's settled sentence for a gateway length rejection, on the planner path.

    As on the compose loop, a recognised length rejection never shows the provider's text, whatever
    ``composer_expose_provider_errors`` says: the flag governs only rejections not recognised as size.
    """
    provider = AsyncMock(spec=litellm.acompletion, side_effect=rejection())
    client, engine, _sessions = _build_app(tmp_path, monkeypatch, provider, expose_provider_errors=expose_provider_errors)
    session_id = client.post("/api/sessions", json={"title": "planner gateway length rejection"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )

    status, body = settled.error()
    detail = body["detail"]
    assert status == 422, settled.final.text
    assert detail["error_type"] == "composer_planner_failure"
    assert detail["failure_code"] == "context_budget_exceeded"
    assert detail["planner_code"] == "context_budget_exhausted"
    assert detail["detail"] == _PROVIDER_CAPACITY_DETAIL
    assert detail["detail_codes"][0] == "context_ceiling_provider"
    assert "provider_detail" not in detail
    assert provider.await_count == 1

    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress["reason"] == "context_budget_exceeded"

    (call,) = _llm_call_records(engine)
    assert call["status"] == "bad_request_error"
    assert call["error_message"] == "context_length_exceeded"

    operation_id = settled.accepted.json()["operation_id"]
    with engine.connect() as conn:
        operation = (
            conn.execute(select(composer_async_operations_table).where(composer_async_operations_table.c.operation_id == operation_id))
            .mappings()
            .one()
        )
        rows = [dict(row) for row in conn.execute(select(chat_messages_table)).mappings()]
    assert json.loads(operation["result_json"])["body"]["detail"]["detail"] == _PROVIDER_CAPACITY_DETAIL
    # The provider's own text is not shown, flag on or off, and is stored only where every provider
    # failure's is: the private credential-filtered diagnostic receipts (see _assert_no_sentinel_leak).
    private = [row for row in rows if row["tool_calls"] and row["tool_calls"][0].get("_kind") == "composer_diagnostic_evidence"]
    assert private
    assert _PROVIDER_LEAK_SENTINEL not in settled.final.text
    assert _PROVIDER_LEAK_SENTINEL not in operation["result_json"]
    assert _PROVIDER_LEAK_SENTINEL not in json.dumps([row for row in rows if row not in private], default=str)


@pytest.mark.parametrize(
    ("code", "detail_codes"),
    [
        (ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED, ("context_ceiling_tokens", "largest_component_request")),
        (ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED, ("context_ceiling_bytes", "largest_component_transcript")),
        (ComposerPlannerCode.REQUEST_BYTES_EXHAUSTED, ()),
    ],
)
def test_planner_context_budget_refusals_translate_to_context_budget_exceeded(
    code: ComposerPlannerCode, detail_codes: tuple[str, ...]
) -> None:
    from elspeth.web.composer.pipeline_planner import PipelinePlannerError
    from elspeth.web.sessions.routes._helpers import (
        _FREEFORM_PLANNER_FAILURE_HTTP,
        _freeform_planner_failure_code,
        freeform_planner_progress_reason,
    )

    exc = PipelinePlannerError("planner context budget refusal", code=code, detail_codes=detail_codes)

    assert _freeform_planner_failure_code(exc) == "context_budget_exceeded"
    # 422, the status of the compose loop's refusal of the same condition.
    assert _FREEFORM_PLANNER_FAILURE_HTTP["context_budget_exceeded"] == (422, _CONTEXT_BUDGET_DETAIL)
    assert freeform_planner_progress_reason(exc.code) == "context_budget_exceeded"


def test_recompose_freeform_planner_failure_is_translated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client, engine, sessions = _build_app(tmp_path, monkeypatch, _malformed_completion())
    session_id = client.post("/api/sessions", json={"title": "recompose planner failure"}).json()["id"]

    # Recompose requires the transcript to end at a user turn; seed one directly.
    from uuid import UUID

    user_message = asyncio.run(
        sessions.add_message(
            UUID(session_id),
            "user",
            _EMPTY_INTENT,
            writer_principal="route_user_message",
        )
    )

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/recompose",
        body={"expected_user_message_id": str(user_message.id), "operation_id": str(uuid4()), "state_id": None},
    )

    status, body = settled.error()
    assert status == 502, settled.final.text
    assert body["detail"]["error_type"] == "composer_planner_failure"
    assert body["detail"]["failure_code"] == "invalid_provider_response"

    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress["phase"] == "failed"

    disposition_rows = _disposition_rows(engine)
    assert len(disposition_rows) == 1
    assert disposition_rows[0].tool_calls[0]["failure_code"] == "invalid_provider_response"

    _assert_no_sentinel_leak(engine, settled.final.text, expected_withheld_replies=0)
    _assert_withheld_prose_is_not_visible_or_replayed(client, sessions, session_id)
    captured = capsys.readouterr()
    assert _PROVIDER_LEAK_SENTINEL not in captured.out + captured.err + caplog.text


# Independent expectations for progress reason, HTTP failure code, and HTTP status.
# The enum drives the cases, so a new code must be classified explicitly here.
_EXPECTED_SURFACE_CLASSIFICATIONS: dict[ComposerPlannerCode, tuple[ComposerProgressReason, str, int]] = {
    ComposerPlannerCode.CANDIDATE_CONSTRUCTION_ERROR: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.COMPLETION_TOKENS_EXCEEDED: ("provider_unavailable", "invalid_provider_response", 502),
    ComposerPlannerCode.COMPOSITION_EXHAUSTED: ("convergence_composition_budget", "invalid_provider_response", 502),
    ComposerPlannerCode.CONTEXT_BUDGET_EXHAUSTED: ("context_budget_exceeded", "context_budget_exceeded", 422),
    ComposerPlannerCode.COST_CAP_EXCEEDED: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.COST_UNAVAILABLE: ("service_setup_failed", "cost_unavailable", 503),
    ComposerPlannerCode.DECLINED: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.DISCOVERY_CYCLE: ("provider_unavailable", "invalid_provider_response", 502),
    ComposerPlannerCode.DISCOVERY_EXHAUSTED: ("convergence_discovery_budget", "invalid_provider_response", 502),
    ComposerPlannerCode.DISCOVERY_NO_GAIN: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.MALFORMED_RESPONSE: ("provider_unavailable", "invalid_provider_response", 502),
    ComposerPlannerCode.PROSE_REPLY: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.PROVIDER_CALLS_EXHAUSTED: ("provider_unavailable", "invalid_provider_response", 502),
    ComposerPlannerCode.PROVIDER_ERROR: ("provider_unavailable", "provider_unavailable", 503),
    ComposerPlannerCode.REPAIR_BLIND_REPEAT: ("provider_unavailable", "operation_failed", 500),
    ComposerPlannerCode.REPAIR_EXHAUSTED: ("planner_repair_exhausted", "planner_repair_exhausted", 500),
    ComposerPlannerCode.REQUEST_BYTES_EXHAUSTED: ("context_budget_exceeded", "context_budget_exceeded", 422),
    ComposerPlannerCode.RESPONSE_TRUNCATED: ("provider_unavailable", "invalid_provider_response", 502),
    ComposerPlannerCode.TIMEOUT: ("convergence_wall_clock_timeout", "provider_timeout", 504),
    ComposerPlannerCode.TOOL_CALLS_EXHAUSTED: ("tool_call_cap_exceeded", "invalid_provider_response", 502),
    ComposerPlannerCode.VALIDATION_FAILED: ("provider_unavailable", "invalid_provider_response", 502),
}


@pytest.mark.parametrize("code", tuple(ComposerPlannerCode))
def test_freeform_progress_reason_preserves_planner_failure_classification(code: ComposerPlannerCode) -> None:
    from elspeth.web.sessions.routes._helpers import freeform_planner_progress_reason

    assert code in _EXPECTED_SURFACE_CLASSIFICATIONS, f"classify the HTTP and progress surfaces for {code}"
    expected_reason, _, _ = _EXPECTED_SURFACE_CLASSIFICATIONS[code]
    assert freeform_planner_progress_reason(code.value) == expected_reason


# The detail-code shapes a rejection can carry. ``policy_blocked`` is keyed on
# THIS axis, not on the planner code, so test the full cross product.
_DETAIL_CODE_CASES: tuple[tuple[tuple[str, ...], bool], ...] = (
    # Non-rejection failure (timeout, provider error): no codes at all.
    ((), False),
    # Ordinary wiring rejection — must NOT read as a policy refusal.
    (("interpretation_review_contract_unsatisfied",), False),
    (("plugin_options_invalid", "schema_contract_violation"), False),
    # Categorical deployment-policy refusals, from each of the two producing
    # seams (the authoritative source gate and the plugin snapshot).
    (("aws_s3_source_not_allowed",), True),
    (("plugin_not_allowed_on_web",), True),
    # A policy refusal alongside ordinary wiring noise: the policy code wins,
    # because no repair to the wiring can clear it.
    (("plugin_options_invalid", "aws_s3_source_not_allowed"), True),
)


@pytest.mark.parametrize("code", tuple(ComposerPlannerCode))
@pytest.mark.parametrize(("detail_codes", "policy_blocked"), _DETAIL_CODE_CASES)
def test_freeform_failure_http_envelope_respects_policy_precedence(
    code: ComposerPlannerCode, detail_codes: tuple[str, ...], policy_blocked: bool
) -> None:
    """A categorical policy refusal is permanent under EVERY planner code.

    The observed failure surfaced as ``VALIDATION_FAILED`` (the server-derived
    pass-through gate), but the same refusal reaches ``REPAIR_EXHAUSTED`` when the
    model burns its repair budget re-authoring the prohibited component — so the
    classification cannot be keyed on the planner code. Conversely an ordinary
    wiring rejection must NOT be promoted to a policy refusal.
    """
    from elspeth.web.composer.pipeline_planner import PipelinePlannerError
    from elspeth.web.sessions.routes._helpers import _FREEFORM_PLANNER_FAILURE_HTTP, _freeform_planner_failure_code

    assert code in _EXPECTED_SURFACE_CLASSIFICATIONS, f"classify the HTTP and progress surfaces for {code}"
    _, expected_failure, expected_status = _EXPECTED_SURFACE_CLASSIFICATIONS[code]
    if policy_blocked:
        expected_failure, expected_status = "policy_blocked", 422
    exc = PipelinePlannerError("planner failure", code=code, detail_codes=detail_codes)

    actual_failure = _freeform_planner_failure_code(exc)
    assert actual_failure == expected_failure
    status, safe_detail = _FREEFORM_PLANNER_FAILURE_HTTP[actual_failure]
    assert status == expected_status
    assert safe_detail


@pytest.mark.asyncio
async def test_a_request_at_its_cost_limit_names_the_remedy() -> None:
    from elspeth.web.composer.pipeline_planner import PipelinePlannerError
    from elspeth.web.sessions.protocol import SessionServiceProtocol
    from elspeth.web.sessions.routes._helpers import _handle_planner_failure

    exc = PipelinePlannerError("planner failure", code=ComposerPlannerCode.COST_CAP_EXCEEDED)
    service = create_autospec(SessionServiceProtocol, instance=True)
    context = create_autospec(SessionOperationContext, instance=True)
    status, body = await _handle_planner_failure(exc, service, uuid4(), None, session_operation_context=context)
    assert (status, body["failure_code"]) == (500, "operation_failed")
    assert "cost limit" in body["detail"] and "enter a price" in body["detail"]


def test_freeform_policy_blocked_copy_blames_neither_provider_nor_operation_id() -> None:
    """The freeform copy is policy-aware too, not a provider-fault retread."""
    from elspeth.web.sessions.routes._helpers import _FREEFORM_PLANNER_FAILURE_HTTP

    status, copy = _FREEFORM_PLANNER_FAILURE_HTTP["policy_blocked"]
    lowered = copy.lower()

    assert status == 422
    assert "provider" not in lowered
    assert "operation id" not in lowered
    assert "composer model" not in lowered
    assert "deployment policy" in lowered
    # Freeform chat has no component highlight.
    # pins the blocked component — so this copy must not say "highlighted".
    assert "highlighted" not in lowered


_DECLINE_TEXT = "I must decline: this request needs a streaming-join capability no available plugin provides."


def _decline_after_exhaustion_completion() -> Any:
    """Primary planner over-explores to discovery exhaustion; the escape-hatch
    advisor turn answers in text — the honest decline."""
    counter = {"calls": 0}
    discovery = ("list_sources", "list_sinks", "list_transforms")

    async def completion(**kwargs: Any) -> _Response:
        if kwargs["model"] != "test/planner":
            return _Response(
                choices=[_Choice(message=_Message(content=_DECLINE_TEXT, tool_calls=[]))],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            )
        name = discovery[counter["calls"] % len(discovery)]
        counter["calls"] += 1
        return _Response(
            choices=[
                _Choice(
                    message=_Message(
                        content=None,
                        tool_calls=[_ToolCall(id=f"call-{counter['calls']}", function=_Function(name=name, arguments="{}"))],
                    )
                )
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    return completion


def test_send_message_freeform_planner_decline_is_a_normal_assistant_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An escape-hatch decline is a successful conversational outcome, not a
    provider failure: 200 with the advisor's own words, no failure disposition,
    no 'unusable pipeline plan' misattribution."""
    from elspeth.web.composer.advisor_audit import ADVISOR_CHECKPOINT_PASS_AUDIT_KIND

    request = "Build a pipeline that joins two unbounded streams by matching keys."
    planner_completion = _decline_after_exhaustion_completion()
    planner_requests: list[dict[str, Any]] = []
    end_requests: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> _Response:
        model = kwargs["model"]
        if "response_format" in kwargs:
            assert model == composer._settings.composer_advisor_model
            end_requests.append(deepcopy(kwargs))
            assert len(end_requests) == 1, "Only one END SDK response is supplied"
            assert [item["model"] for item in planner_requests] == ["test/planner", "test/planner", "test/planner", model]
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            assert review["current_request"] == request
            assert review["candidate_reply"] == _DECLINE_TEXT
            assert review["saved_effects"]["saved_revision_count"] == 0
            assert review["saved_effects"]["net_changed"] is False
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
                model=model,
                id="decline-end-review",
            )
        planner_requests.append(deepcopy(kwargs))
        assert len(planner_requests) <= 4, "Only three discovery attempts and the hatch are supplied"
        assert model == ("test/planner" if len(planner_requests) <= 3 else composer._settings.composer_advisor_model)
        return await planner_completion(**kwargs)

    client, engine, _sessions = _build_app(tmp_path, monkeypatch, completion)
    composer = client.app.state.composer_service
    session_id = client.post("/api/sessions", json={"title": "freeform planner decline"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": request, "operation_id": str(uuid4()), "state_id": None},
    )

    assert settled.final.status_code == 200, settled.final.text
    body = settled.result()
    assert len(planner_requests) == 4 and len(end_requests) == 1
    assert body["message"]["content"] == _DECLINE_TEXT
    assert _DECLINE_TEXT in settled.final.text
    assert "unusable pipeline plan" not in settled.final.text

    # Not a failure: no disposition row, and progress is not "failed".
    assert _disposition_rows(engine) == []
    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress.get("phase") != "failed"

    # Original discovery retry/hatch semantics remain; publication adds one
    # separately accounted physical END call with an actual accepted audit.
    assert len(_llm_audit_rows(engine)) == 5

    # The decline lands in the visible conversation as an assistant message.
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.content, chat_messages_table.c.tool_calls)).all()
    assistant_rows = [row for row in rows if row.role == "assistant" and _DECLINE_TEXT in (row.content or "")]
    assert len(assistant_rows) == 1
    passes = [
        row.tool_calls[0]["pass"]
        for row in rows
        if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
    ]
    assert len(passes) == 1
    assert passes[0]["phase"] == "end" and passes[0]["source"] == "model"
    assert passes[0]["verdict"] == "clean" and passes[0]["publication_verdict"] == "ADMIT"
    assert passes[0]["provider_attempts"] == 1 and passes[0]["first_attempt_accepted"] is True
    assert type(passes[0]["publication_binding"]) is str and len(passes[0]["publication_binding"]) == 64


def _natural_decline_completion() -> Any:
    """The planner answers naturally on its first ordinary turn."""

    async def completion(**_kwargs: Any) -> _Response:
        return _Response(
            choices=[_Choice(message=_Message(content=_DECLINE_TEXT, tool_calls=[]))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    return completion


@pytest.mark.parametrize(
    ("failure", "source"),
    [
        ("size", "request_refused"),
        ("rate", "rate_limited"),
        ("read-timeout", "not_available"),
        ("read-error", "not_available"),
        ("503", "not_available"),
        ("policy", "not_available"),
    ],
)
@pytest.mark.parametrize("hatch", [False, True], ids=["planner", "hatch"])
def test_planner_reply_after_retry_uses_an_unknown_price_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hatch: bool, failure: str, source: str
) -> None:
    from litellm import exceptions as le

    from elspeth.web.sessions.schemas import ComposerOperationStatusResponse

    answer: Callable[..., Awaitable[_Response]] = _decline_after_exhaustion_completion() if hatch else _natural_decline_completion()
    attempts = 0
    reviewed: list[str] = []

    async def completion(**kwargs: Any) -> _Response:
        nonlocal attempts
        model = kwargs["model"]
        if "response_format" in kwargs:
            reviewed.append(kwargs["messages"][1]["content"])
            verdict = json.dumps(
                {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
            )
            return _Response(
                choices=[_Choice(message=_Message(content=verdict))],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
                model=model,
            )
        if hatch and model == "test/planner":
            return await answer(**kwargs)
        attempts += 1
        if attempts == 1:
            if failure in ("read-timeout", "read-error"):
                cause = httpx.ReadTimeout("timed out") if failure == "read-timeout" else httpx.ReadError("lost response")
                raise le.MidStreamFallbackError("interrupted", model=model, llm_provider="test", original_exception=cause) from cause
            status = {"size": 400, "rate": 429, "policy": 400, "503": 503}[failure]
            request = httpx.Request("POST", "https://example.invalid")
            body = {"error": {"code": "context_length_exceeded"}} if failure == "size" else {}
            http_error = httpx.HTTPStatusError("rejected", request=request, response=httpx.Response(status, json=body, request=request))
            if failure == "size":
                raise le.ContextWindowExceededError("too large", model=model, llm_provider="test") from http_error
            if failure == "rate":
                raise le.RateLimitError("busy", model=model, llm_provider="test") from http_error
            if failure == "policy":
                # The size fitter can act on provider wording. Billing needs independent evidence.
                raise le.ContentPolicyViolationError("context length exceeded", model=model, llm_provider="test") from http_error
            raise LiteLLMAPIError(status_code=503, message="unavailable", model=model, llm_provider="test") from http_error
        return await answer(**kwargs)

    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    session_id = client.post("/api/sessions", json={"title": "planner retry"}).json()["id"]
    # A size rejection can only retry after shedding earlier context.
    with fenced_operation_context(engine, session_id) as context:
        asyncio.run(
            sessions.add_message(
                UUID(session_id), "user", "Use the uploaded file.", writer_principal="route_user_message", session_operation_context=context
            )
        )
    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )
    assert settled.final.status_code == 200, settled.final.text
    result = ComposerOperationStatusResponse.model_validate_json(settled.final.content, strict=True).result
    assert result is not None
    content = result.message.content
    assert attempts == 2
    [failed] = [call for call in _llm_call_records(engine) if call["status"] != "success"]
    assert failed["prompt_tokens"] is failed["completion_tokens"] is failed["total_tokens"] is None
    [review] = reviewed
    assert _DECLINE_TEXT in review
    assert content == _DECLINE_TEXT
    assert failed["provider_cost"] == (0.0 if source != "not_available" else None)
    assert failed["provider_cost_source"] == source


@pytest.mark.parametrize(
    ("model", "answers", "costs"),
    [
        # The answer was generated, and the text in it reads like a size refusal.
        (
            "groq/llama-3.3-70b-versatile",
            [(400, {"code": "tool_use_failed", "message": "Failed.", "failed_generation": "this model's maximum context length is 8192"})],
            [None],
        ),
        # The second call has its own answer and never the first one's.
        (
            "openrouter/openai/gpt-4o",
            [(413, {"message": "Request too large"}), (200, {"code": 400, "message": "This model's maximum context length is 8192"})],
            [0.0, None],
        ),
        ("openrouter/openai/gpt-4o", [(413, {"message": "Request too large"})], [0.0]),
    ],
    ids=["generated-text", "second-call", "refused"],
)
def test_planner_cost_follows_each_calls_own_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, answers: list[tuple[int, dict[str, object]]], costs: list[float | None]
) -> None:
    left = list(answers)
    reviews = 0

    def serve(request: httpx.Request) -> httpx.Response:
        status, error = left.pop(0)
        return httpx.Response(status, json={"error": error})

    # Transports of its own: no request leaves the process.
    transport = httpx.MockTransport(serve)
    routed = httpx.AsyncClient._transport_for_url
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport if url.host == "example.invalid" else routed(self, url)
    )
    send = litellm.acompletion

    async def completion(**kwargs: Any) -> Any:
        nonlocal reviews
        if "response_format" in kwargs:
            reviews += 1
            verdict = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
            return _Response(
                choices=[_Choice(message=_Message(content=json.dumps(verdict)))],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
                model=kwargs["model"],
            )
        if left:
            message = {"role": "user", "content": "hello"}
            return await send(
                model=model, messages=[message], api_key="test-key", api_base="https://example.invalid", num_retries=0, max_retries=0
            )
        return await _natural_decline_completion()(**kwargs)

    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    session_id = client.post("/api/sessions", json={"title": "planner retry"}).json()["id"]
    with fenced_operation_context(engine, session_id) as context:
        asyncio.run(
            sessions.add_message(
                UUID(session_id), "user", "Use the uploaded file.", writer_principal="route_user_message", session_operation_context=context
            )
        )
    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )
    failed = [call for call in _llm_call_records(engine) if call["status"] != "success"]
    assert left == []
    assert [call["provider_cost"] for call in failed] == costs
    # A request that is still too large without earlier history ends the turn, whatever its price.
    published = len(answers) == 1
    assert reviews == int(published)
    assert (_DECLINE_TEXT in settled.final.text) is published


@pytest.mark.parametrize(
    ("failure", "http_status"),
    [("timeout", 504), ("lost", 503), ("connect", 503)],
)
def test_planner_transport_failure_ends_turn_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, http_status: int
) -> None:
    from litellm.exceptions import APIConnectionError, Timeout

    async def completion(**kwargs: Any) -> _Response:
        if failure == "timeout":
            raise Timeout("timed out", model=kwargs["model"], llm_provider="test") from httpx.ReadTimeout("timeout")
        cause = httpx.ConnectError("refused") if failure == "connect" else httpx.ReadError("lost")
        raise APIConnectionError("connection refused", model=kwargs["model"], llm_provider="test") from cause

    client, engine, sessions = _build_app(tmp_path, monkeypatch, completion)
    _, status, _ = _run_provider_failure_turn(client, sessions, tmp_path, "planner")
    assert status == http_status
    [call] = _llm_call_records(engine)
    assert (call["provider_cost"], call["provider_cost_source"]) == (None, "not_available")


def _observe_publication_reviews(monkeypatch: pytest.MonkeyPatch):
    """Observe real derived bindings without substituting publication permission."""
    from elspeth.web.composer.turn_effects import AdvisorPublicationReview, TurnEvidence

    original = TurnEvidence.review_candidate
    reviews: list[AdvisorPublicationReview] = []

    def observe(self: TurnEvidence, **kwargs: Any) -> AdvisorPublicationReview:
        review = original(self, **kwargs)
        reviews.append(review)
        return review

    monkeypatch.setattr(TurnEvidence, "review_candidate", observe)
    return reviews


@pytest.mark.parametrize("publication_verdict", ["ADMIT", "WITHHOLD"])
def test_send_message_ordinary_turn_natural_decline_is_a_normal_assistant_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    publication_verdict: str,
) -> None:
    """One planner decision publishes only after exact-candidate END admission."""
    from elspeth.web.composer.advisor_audit import ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
    from elspeth.web.sessions.routes._helpers import _composer_chat_history

    reviews = _observe_publication_reviews(monkeypatch)
    planner_completion = _natural_decline_completion()
    primary_requests: list[dict[str, Any]] = []
    end_requests: list[dict[str, Any]] = []
    reviewed_payloads = []

    async def completion(**kwargs: Any) -> _Response:
        if "response_format" in kwargs:
            end_requests.append(deepcopy(kwargs))
            assert len(primary_requests) == len(end_requests) == 1, "No additional SDK dispatch is supplied"
            assert kwargs["model"] == client.app.state.composer_service._settings.composer_advisor_model
            assert kwargs.get("tools") is None
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            assert review["current_request"] == _EMPTY_INTENT and review["candidate_reply"] == _DECLINE_TEXT
            assert review["saved_effects"]["saved_revision_count"] == 0
            assert review["saved_effects"]["net_changed"] is False
            reviewed_payloads.append(
                {key: value for key, value in review.items() if key not in {"current_request_ref", "candidate_reply_ref"}}
            )
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "CLEAN",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "The supplied evidence does not support publishing this capability denial."
                                    if publication_verdict == "WITHHOLD"
                                    else "",
                                    "note": None,
                                    "publication_verdict": publication_verdict,
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
                model=kwargs["model"],
                id="natural-decline-end",
            )
        primary_requests.append(deepcopy(kwargs))
        assert len(primary_requests) == 1 and not end_requests, "Only the original planner decision is supplied"
        assert kwargs["model"] == "test/planner"
        return await planner_completion(**kwargs)

    physical_sdk = AsyncMock(spec=litellm.acompletion, side_effect=completion)
    client, engine, sessions = _build_app(tmp_path, monkeypatch, physical_sdk)
    session_id = client.post("/api/sessions", json={"title": "ordinary turn decline"}).json()["id"]

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": _EMPTY_INTENT, "operation_id": str(uuid4()), "state_id": None},
    )

    assert settled.final.status_code == 200, settled.final.text
    body = settled.result()
    assert physical_sdk.await_count == 2
    assert len(primary_requests) == len(end_requests) == 1
    if publication_verdict == "ADMIT":
        assert body["message"]["content"] == _DECLINE_TEXT
    else:
        assert _DECLINE_TEXT not in settled.final.text
    assert body["state"] is None

    # Not a failure: no disposition row, and progress is not "failed".
    assert _disposition_rows(engine) == []
    progress = client.get(f"/api/sessions/{session_id}/composer-progress").json()
    assert progress.get("phase") != "failed"

    # The planner decision remains one call; publication has its own END audit.
    assert len(_llm_audit_rows(engine)) == 2

    # Only an admitted decline lands in the visible conversation, verbatim.
    with engine.connect() as conn:
        rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.content, chat_messages_table.c.tool_calls)).all()
    assistant_rows = [row for row in rows if row.role == "assistant" and (row.content or "") == _DECLINE_TEXT]
    assert len(assistant_rows) == (1 if publication_verdict == "ADMIT" else 0)
    visible = client.get(f"/api/sessions/{session_id}/messages")
    assert visible.status_code == 200, visible.text
    history = _composer_chat_history(asyncio.run(sessions.get_messages(UUID(session_id))))
    replay = json.dumps(lower_for_provider(history).messages)
    if publication_verdict == "WITHHOLD":
        assert _DECLINE_TEXT not in visible.text and _DECLINE_TEXT not in replay
        withheld = [
            row
            for row in rows
            if row.role == "audit"
            and row.tool_calls
            and row.tool_calls[0]["_kind"] == "composer_withheld_reply"
            and row.tool_calls[0]["origin"] == "advisor_publication_withheld"
        ]
        assert len(withheld) == 1 and withheld[0].content == _DECLINE_TEXT
        assert withheld[0].tool_calls[0]["content_hash"] == hashlib.sha256(_DECLINE_TEXT.encode()).hexdigest()
    else:
        assert _DECLINE_TEXT in visible.text and _DECLINE_TEXT in replay
    passes = [
        row.tool_calls[0]["pass"]
        for row in rows
        if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
    ]
    assert len(passes) == 1
    assert passes[0]["phase"] == "end" and passes[0]["source"] == "model"
    assert passes[0]["verdict"] == "clean" and passes[0]["publication_verdict"] == publication_verdict
    assert passes[0]["provider_attempts"] == 1 and passes[0]["first_attempt_accepted"] is True
    assert passes[0]["publication_binding"] in {
        review.binding for review in reviews if json.loads(review.provider_payload_json) == reviewed_payloads[0]
    }


def _valid_pipeline_completion(tmp_path: Path, session_id_holder: dict[str, str]) -> Any:
    """One-shot planner completion emitting a committable csv→json pipeline."""
    import json as _json

    async def completion(**_kwargs: Any) -> _Response:
        session_id = session_id_holder["id"]
        pipeline = {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {
                    "schema": {"mode": "flexible", "fields": ["name: str"]},
                },
                "blob_id": session_id_holder["blob_id"],
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "sink_name": "rows",
                    "plugin": "json",
                    "options": {
                        "path": str(tmp_path / "outputs" / session_id / "result.json"),
                        "schema": {"mode": "observed"},
                        "format": "json",
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
        }
        return _Response(
            choices=[
                _Choice(
                    message=_Message(
                        content=None,
                        tool_calls=[
                            _ToolCall(
                                id="call-1",
                                function=_Function(name="emit_pipeline_proposal", arguments=_json.dumps({"pipeline": pipeline})),
                            )
                        ],
                    )
                )
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
        )

    return completion


def test_later_explicit_imperative_reaches_planner_and_auto_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later explicit command must outrank an earlier informational clause."""
    (tmp_path / "outputs").mkdir(exist_ok=True)
    session_id_holder: dict[str, str] = {}
    client, engine, _sessions = _build_app(
        tmp_path,
        monkeypatch,
        _valid_pipeline_completion(tmp_path, session_id_holder),
    )
    session_id = client.post("/api/sessions", json={"title": "later explicit build"}).json()["id"]
    session_id_holder["id"] = session_id
    session_id_holder["blob_id"] = str(asyncio.run(upload_source(engine, tmp_path, session_id, b"name\nAlice\n")).id)

    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={"content": "How does this work? Now build it.", "operation_id": str(uuid4()), "state_id": None},
    )

    assert settled.final.status_code == 200, settled.final.text
    body = settled.result()
    assert body["state"] is not None
    assert body["proposals"] == []
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(composition_proposals_table)).scalar_one() == 1
        assert conn.execute(select(func.count()).select_from(composition_states_table)).scalar_one() == 1


@pytest.mark.parametrize("base_kind", ["absent", "present"])
def test_freeform_auto_commit_surfaces_interpretation_reviews(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_kind: str,
) -> None:
    """Planner-authored LLM requirements must have durable resolvable events.

    Historical intent: the first planner-authored LLM pipeline in session
    ff368dcb committed pending requirements without resolvable events. Keep
    this registration as the regression. Current admission deliberately stages
    pending-review candidates. Empty sessions use the planner proposal dialect;
    existing graphs use the compose-loop set_pipeline dialect. An actual
    explicit-approval preference change and subsequent HTTP acceptance exercise
    atomic publication/evidence through both paths.
    The separate later-imperative test retains the green auto-commit witness.
    """
    import socket

    from elspeth.web.composer.advisor_audit import (
        ADVISOR_CHECKPOINT_PASS_AUDIT_KIND,
        ADVISOR_GRAPH_REVIEW_AUDIT_KIND,
        AdvisorGraphReviewFact,
    )
    from elspeth.web.composer.pipeline_proposal import composition_content_hash
    from elspeth.web.composer.protocol import PIPELINE_STAGED_REVIEW_PENDING_INTERPRETATION_MESSAGE
    from elspeth.web.interpretation_state import approved_prompt_artifact_hash_from_options, interpretation_sites
    from elspeth.web.sessions.models import (
        composer_async_operations_table,
        interpretation_events_table,
        proposal_events_table,
        quota_provider_attempts_table,
        token_usage_ledger_table,
    )
    from elspeth.web.sessions.pending_interpretation import _interpretation_hash_domain_v2

    # This test scripts only the physical planner SDK boundary. No provider
    # bootstrap, credential discovery, socket connect, or row execution is
    # authorized. A surprising network/runtime-provider path fails the test.
    def denied_connection(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("offline interpretation fixture attempted a socket connection")

    def denied_runtime_completion(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("authoring fixture unexpectedly executed the row provider")

    monkeypatch.setattr(socket.socket, "connect", denied_connection)
    monkeypatch.setattr(socket.socket, "connect_ex", denied_connection)
    monkeypatch.setattr(litellm, "completion", denied_runtime_completion)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    (tmp_path / "outputs").mkdir(exist_ok=True)
    session_id_holder: dict[str, str] = {}
    baseline_completion = _valid_pipeline_completion(tmp_path, session_id_holder)
    physical_requests: list[dict[str, Any]] = []
    reviews = _observe_publication_reviews(monkeypatch)
    end_payloads = []
    planner_path = base_kind == "absent"
    primary_count = 1 if planner_path else 2
    end_count = 0 if planner_path else 1
    physical_count = primary_count + end_count
    candidate_reply = "The proposed pipeline is waiting for your approval."

    async def pending_completion(**kwargs: Any) -> _Response:
        physical_requests.append(deepcopy(kwargs))
        ordinal = len(physical_requests)
        if "response_format" in kwargs:
            assert ordinal == primary_count + 1 and not end_payloads, "Exactly one END follows the original primary calls"
            assert kwargs.get("tools") is None
            assert kwargs["model"] == client.app.state.composer_service._settings.composer_advisor_model
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            assert review["current_request"] == "Build a CSV to JSONL pipeline with an LLM description of each name."
            assert review["candidate_reply"] == candidate_reply
            assert review["saved_effects"]["saved_revision_count"] == 0 and review["saved_effects"]["net_changed"] is False
            end_payloads.append({key: value for key, value in review.items() if key not in {"current_request_ref", "candidate_reply_ref"}})
            return _Response(
                choices=[
                    _Choice(
                        message=_Message(
                            content=json.dumps(
                                {
                                    "verdict": "FLAGGED",
                                    "category": "other",
                                    "steps": [],
                                    "findings": "The proposed change is pending approval; this turn has not committed pipeline changes.",
                                    "note": None,
                                    "publication_verdict": "ADMIT",
                                }
                            )
                        )
                    )
                ],
                usage={"prompt_tokens": 16, "completion_tokens": 8, "total_tokens": 24, "cost": 0.04},
                model=kwargs["model"],
                id="pending-proposal-end-review",
            )
        assert ordinal <= primary_count, "Only the authored mutation and any loop post-tool reply are supplied"
        names = [tool["function"]["name"] for tool in kwargs["tools"]]
        mutation_name = "emit_pipeline_proposal" if planner_path else "set_pipeline"
        assert mutation_name in names
        assert ("set_pipeline" if planner_path else "emit_pipeline_proposal") not in names
        (declaration,) = [tool["function"] for tool in kwargs["tools"] if tool["function"]["name"] == mutation_name]
        parameters = declaration["parameters"]
        assert parameters["type"] == "object"
        assert set(parameters["properties"]) == {"pipeline"}
        assert parameters["required"] == ["pipeline"]
        assert parameters["additionalProperties"] is False
        assert parameters["properties"]["pipeline"]["type"] == "object"
        if ordinal == 2:
            assert kwargs["model"] == physical_requests[0]["model"]
            assert kwargs["tools"] == physical_requests[0]["tools"]
            assert kwargs["messages"][:-2] == physical_requests[0]["messages"]
            authored = kwargs["messages"][-2]
            assert authored["role"] == "assistant"
            (tool_call,) = authored["tool_calls"]
            assert tool_call["id"] == "call-1"
            assert tool_call["function"]["name"] == "set_pipeline"
            feedback = kwargs["messages"][-1]
            assert feedback["role"] == "tool"
            assert feedback["tool_call_id"] == "call-1"
            tool_result = json.loads(feedback["content"])
            assert "error" not in tool_result, tool_result
            assert tool_result["success"] is True
            assert tool_result["data"]["status"] == "APPROVAL_REQUIRED"
            assert tool_result["data"]["tool_name"] == "set_pipeline"
            return _Response(
                choices=[_Choice(message=_Message(content="The proposed pipeline is waiting for your approval."))],
                usage={"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18, "cost": 0.02},
                model="provider/post-tool-v1",
                id="post-tool-request-2",
            )
        assert ordinal == 1
        response = await baseline_completion(**kwargs)
        function = response.choices[0].message.tool_calls[0].function
        pipeline = json.loads(function.arguments)["pipeline"]
        pipeline["source"]["on_success"] = "input_rows"
        pipeline["nodes"] = [
            {
                "id": "interpret_text",
                "node_type": "transform",
                "plugin": "llm",
                "input": "input_rows",
                "on_success": "rows",
                "on_error": "discard",
                "options": {
                    "profile": "offline-review",
                    "system_prompt": "Describe the supplied name. Reply with one short factual description.",
                    "prompt_template": "Describe {{ row.name }} using Use a concise factual tone.",
                    "prompt_template_parts": [
                        {"kind": "text", "text": "Describe {{ row.name }} using "},
                        {"kind": "interpretation_ref", "requirement_id": "tone:interpret_text"},
                    ],
                    "required_input_fields": ["name"],
                    "response_field": "summary",
                    "schema": {"mode": "observed", "guaranteed_fields": ["summary"]},
                    "interpretation_requirements": [
                        {
                            "kind": "vague_term",
                            "user_term": "tone",
                            "draft": "Use a concise factual tone.",
                        }
                    ],
                },
            }
        ]
        # The physical Web dialect wraps the canonical object in the
        # declared pipeline field; the wire decoder unwraps it before dispatch.
        # The provider authors the object; backend validation remains unchanged.
        function.name = mutation_name
        function.arguments = json.dumps({"pipeline": pipeline})
        return response

    physical_sdk = AsyncMock(spec=litellm.acompletion, side_effect=pending_completion)
    client, engine, _sessions = _build_app(
        tmp_path,
        monkeypatch,
        physical_sdk,
        pending_llm_review=True,
    )
    surfacing = client.app.state.composer_service._interpretation_surfacing
    original_prepare = surfacing.prepare_pending_interpretation_reviews
    prepared_calls = []

    def record_preparation(state: CompositionState):
        drafts = original_prepare(state)
        prepared_calls.append((state, drafts))
        return drafts

    monkeypatch.setattr(surfacing, "prepare_pending_interpretation_reviews", record_preparation)
    session_id = client.post("/api/sessions", json={"title": "auto-commit surfacer"}).json()["id"]
    session_id_holder["id"] = session_id
    preferences = client.get(f"/api/sessions/{session_id}/composer/preferences")
    assert preferences.status_code == 200, preferences.text
    assert preferences.json()["trust_mode"] == "auto_commit"
    changed_preferences = client.patch(
        f"/api/sessions/{session_id}/composer/preferences",
        json={"trust_mode": "explicit_approve", "density_default": preferences.json()["density_default"]},
    )
    assert changed_preferences.status_code == 200, changed_preferences.text
    assert changed_preferences.json()["session_id"] == session_id
    assert changed_preferences.json()["trust_mode"] == "explicit_approve"
    assert changed_preferences.json()["density_default"] == preferences.json()["density_default"]
    blob = asyncio.run(upload_source(engine, tmp_path, session_id, b"name\nAlice\n"))
    session_id_holder["blob_id"] = str(blob.id)
    base_record = None
    if base_kind == "present":
        base_record = asyncio.run(
            _sessions.save_composition_state(
                UUID(session_id),
                CompositionStateData(
                    sources={
                        "source": {
                            "plugin": "csv",
                            "on_success": "rows",
                            "on_validation_failure": "discard",
                            "options": {
                                "path": blob.storage_path,
                                "blob_ref": str(blob.id),
                                "schema": {"mode": "flexible", "fields": ["name: str"]},
                            },
                        }
                    },
                    nodes=[],
                    edges=[],
                    outputs=[
                        {
                            "name": "rows",
                            "plugin": "json",
                            "on_write_failure": "discard",
                            "options": {
                                "path": str(tmp_path / "outputs" / session_id / "before.json"),
                                "schema": {"mode": "observed"},
                                "format": "json",
                                "mode": "write",
                                "collision_policy": "auto_increment",
                            },
                        }
                    ],
                    metadata_={"name": "Before proposal", "description": ""},
                    is_valid=True,
                ),
                provenance="session_seed",
            )
        )
    with engine.connect() as conn:
        immutable_before = conn.execute(select(composition_states_table)).mappings().all()
    settled = settle_sync(
        client,
        client.app,
        path=f"/api/sessions/{session_id}/messages",
        body={
            "content": "Build a CSV to JSONL pipeline with an LLM description of each name.",
            "operation_id": str(uuid4()),
            "state_id": str(base_record.id) if base_record is not None else None,
        },
    )
    assert settled.final.status_code == 200, settled.final.text
    result = settled.result()
    if planner_path:
        assert result["message"]["content"] == PIPELINE_STAGED_REVIEW_PENDING_INTERPRETATION_MESSAGE
    else:
        assert result["message"]["content"].startswith(candidate_reply)
        assert "Composer completion is withheld." in result["message"]["content"], "Prose admission must not clear the pending graph"
    assert len(end_payloads) == end_count
    # A committed private review fact blocks completion without manufacturing
    # a graph checkpoint that immediately invalidates the proposal's AbsentBase.
    if base_record is None:
        assert result["state"] is None
    else:
        assert result["state"]["id"] == str(base_record.id)
        assert result["state"]["version"] == base_record.version
        assert result["state"]["composer_meta"]["completion_gates"]["advisor_signoff"]["status"] == "blocked"
    with engine.connect() as conn:
        assert conn.execute(select(composition_states_table)).mappings().all() == immutable_before
        rows = conn.execute(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.role == "audit")).all()
        envelopes = [row.tool_calls[0] for row in rows if row.tool_calls and row.tool_calls[0]["_kind"] == ADVISOR_GRAPH_REVIEW_AUDIT_KIND]
        if planner_path:
            assert envelopes == []
            assert _sessions._graph_review_on_connection(conn, session_id=UUID(session_id), stored=None) is None
        else:
            (envelope,) = envelopes
            review_fact = AdvisorGraphReviewFact.from_envelope(envelope)
            assert review_fact.state_id == base_record.id
            assert review_fact.session_id == UUID(session_id)
            assert review_fact.terminal_operation_id == settled.accepted.json()["operation_id"]
            assert review_fact.action == "blocked" and review_fact.identity.source == "model"
            assert review_fact.gates.advisor_signoff is not None
            assert review_fact.gates.advisor_signoff.cause.value == "graph_rejected"
            assert _sessions._graph_review_on_connection(conn, session_id=UUID(session_id), stored=base_record) == review_fact
    before_acceptance = client.get(f"/api/sessions/{session_id}/state")
    assert before_acceptance.status_code == 200, before_acceptance.text
    if base_record is None:
        assert before_acceptance.json() is None
    else:
        assert before_acceptance.json()["id"] == str(base_record.id)
        assert before_acceptance.json()["composer_meta"]["completion_gates"]["advisor_signoff"]["status"] == "blocked"
        explicit = asyncio.run(_sessions.get_state(base_record.id))
        assert explicit.review_projection is not None and explicit.review_projection.stored == base_record
    visible_history = client.get(f"/api/sessions/{session_id}/messages")
    assert visible_history.status_code == 200, visible_history.text
    assert result["message"]["content"] in [item["content"] for item in visible_history.json()]
    (proposal,) = result["proposals"]
    assert proposal["status"] == "pending"
    assert proposal["tool_name"] == "set_pipeline"
    with engine.connect() as conn:
        proposal_row = (
            conn.execute(select(composition_proposals_table).where(composition_proposals_table.c.id == proposal["id"])).mappings().one()
        )
    assert proposal_row["base_state_id"] == (str(base_record.id) if base_record is not None else None)
    assert prepared_calls == [], "atomic cohort preparation belongs to publication"
    accepted = client.post(
        f"/api/sessions/{session_id}/proposals/{proposal['id']}/accept",
        json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "committed"
    ((prepared_state, drafts),) = prepared_calls
    sites = interpretation_sites(prepared_state)
    assert ("interpret_text", "vague_term", "tone") in {(site.component_id, site.kind.value, site.user_term) for site in sites}
    assert len(sites) == len(drafts) > 0
    assert {(site.component_id, site.kind.value, site.user_term) for site in sites} == {
        (draft.affected_node_id, draft.kind.value, draft.user_term) for draft in drafts
    }
    current = client.get(f"/api/sessions/{session_id}/state")
    assert current.status_code == 200, current.text
    state = current.json()
    assert accepted.json()["committed_state_id"] == state["id"]
    if not planner_path:
        assert state["composer_meta"]["completion_gates"]["advisor_signoff"]["status"] == "blocked"
        assert state["composer_meta"]["completion_gates"]["advisor_signoff"]["for_graph"] == review_fact.identity.for_graph
    composition = CompositionState.from_dict({key: state[key] for key in ("sources", "nodes", "edges", "outputs", "metadata", "version")})
    from elspeth.web.execution.completion_gates import ADVISOR_SIGNOFF_PENDING_DETAIL, merge_completion_gates, parse_completion_gates
    from tests.unit.web.sessions.test_completion_gate_roundtrip import _green_result

    if planner_path:
        gates = parse_completion_gates(state["composer_meta"])
        assert gates is None or gates.advisor_signoff is None
    else:
        readiness = merge_completion_gates(_green_result(), parse_completion_gates(state["composer_meta"]), composition).readiness
        assert not readiness.completion_ready
        assert any(blocker.detail == ADVISOR_SIGNOFF_PENDING_DETAIL for blocker in readiness.blockers)
    stored = asyncio.run(_sessions.get_current_state(UUID(session_id)))
    assert str(stored.id) == state["id"]
    assert composition_content_hash(state_from_record(stored)) == composition_content_hash(prepared_state)
    public = CompositionState.from_dict(redact_source_storage_path(prepared_state.to_dict()))
    assert composition_content_hash(composition) == composition_content_hash(public)
    pending = client.get(f"/api/sessions/{session_id}/interpretations?status=pending")
    assert pending.status_code == 200, pending.text
    events = pending.json()["events"]
    assert {event["id"] for event in events} == {str(draft.event_id) for draft in drafts}
    assert all(event["composition_state_id"] == state["id"] and event["choice"] == "pending" for event in events)
    with engine.connect() as conn:
        actual_rows = conn.execute(select(interpretation_events_table)).mappings().all()
        accepted_payload = conn.execute(
            select(proposal_events_table.c.payload).where(
                proposal_events_table.c.proposal_id == proposal["id"],
                proposal_events_table.c.event_type == "proposal.accepted",
            )
        ).scalar_one()
    assert {row["id"] for row in actual_rows} == {str(draft.event_id) for draft in drafts}
    cohort = accepted_payload["review_cohort"]
    assert {member["event_id"] for member in cohort} == {event["id"] for event in events}
    assert len(cohort) == len(drafts)
    assert accepted_payload["committed_state_content_hash"] == composition_content_hash(state_from_record(stored))
    assert accepted_payload["final_state_content_hash"] == composition_content_hash(state_from_record(stored))
    by_event = {event["id"]: event for event in events}
    for ordinal, (member, draft) in enumerate(zip(cohort, drafts, strict=True)):
        event = by_event[member["event_id"]]
        material = member["semantic_material"]
        assert member["ordinal"] == material["ordinal"] == ordinal
        assert member["candidate_state_id"] == material["candidate_state_id"] == state["id"]
        assert member["event_id"] == str(draft.event_id)
        assert member["tool_call_id"] == event["tool_call_id"] == draft.tool_call_id
        assert material["affected_node_id"] == event["affected_node_id"] == draft.affected_node_id
        assert material["kind"] == event["kind"] == draft.kind.value
        assert material["user_term"] == event["user_term"] == draft.user_term
        assert material["llm_draft"] == event["llm_draft"] == draft.llm_draft
        assert material["surface_origin"] == event["surface_origin"] == draft.surface_origin.value
        for field_name in ("model_identifier", "model_version", "provider", "composer_skill_hash"):
            assert material[field_name] == event[field_name]
        assert member["semantic_hash"] == stable_hash({"schema": "composer.pipeline-review-semantic.v1", "material": material})
        assert member["initial_disposition"] == "pending"
        assert member["initial_resolution_hash"] == stable_hash(member["initial_resolution"])
    (tone_event,) = [event for event in events if event["kind"] == "vague_term" and event["user_term"] == "tone"]
    resolved = client.post(
        f"/api/sessions/{session_id}/interpretations/{tone_event['id']}/resolve",
        json={"choice": "amended", "amended_value": "Use a precise formal tone."},
    )
    assert resolved.status_code == 200, resolved.text
    resolution = resolved.json()
    event = resolution["event"]
    assert event["id"] == tone_event["id"]
    assert event["composition_state_id"] == state["id"]
    assert event["choice"] == "amended"
    assert event["llm_draft"] == tone_event["llm_draft"] == "Use a concise factual tone."
    assert event["accepted_value"] == "Use a precise formal tone."
    assert event["hash_domain_version"] == "v2"
    assert event["arguments_hash"] == stable_hash(
        _interpretation_hash_domain_v2(
            **{
                key: event[key]
                for key in (
                    "session_id",
                    "composition_state_id",
                    "affected_node_id",
                    "tool_call_id",
                    "user_term",
                    "kind",
                    "llm_draft",
                    "accepted_value",
                    "actor",
                    "model_identifier",
                    "model_version",
                    "provider",
                    "composer_skill_hash",
                )
            },
            context="offline planner interpretation regression",
        )
    )
    (resolved_node,) = resolution["new_state"]["nodes"]
    assert "{{interpretation:tone}}" not in resolved_node["options"]["prompt_template"]
    assert "Use a precise formal tone." in resolved_node["options"]["prompt_template"]
    assert resolved_node["options"]["prompt_template"] != prepared_state.nodes[0].options["prompt_template"]
    expected_artifact_hash = approved_prompt_artifact_hash_from_options(resolved_node["options"])
    assert expected_artifact_hash is not None
    assert event["approved_prompt_artifact_hash"] == resolved_node["options"]["approved_prompt_artifact_hash"] == expected_artifact_hash
    (resolved_requirement,) = [
        requirement
        for requirement in resolved_node["options"]["interpretation_requirements"]
        if requirement["kind"] == "vague_term" and requirement["user_term"] == "tone"
    ]
    assert resolved_requirement["status"] == "resolved"
    assert resolved_requirement["event_id"] == event["id"]
    assert resolved_requirement["accepted_value"] == event["accepted_value"]
    assert resolved_requirement["resolved_prompt_template_hash"] == stable_hash(event["accepted_value"])
    reloaded = client.get(f"/api/sessions/{session_id}/interpretations")
    assert reloaded.status_code == 200, reloaded.text
    assert next(item for item in reloaded.json()["events"] if item["id"] == event["id"]) == event
    resolved_current = client.get(f"/api/sessions/{session_id}/state")
    assert resolved_current.status_code == 200, resolved_current.text
    assert resolved_current.json()["id"] == resolution["new_state"]["id"]
    assert composition_content_hash(
        CompositionState.from_dict(
            {key: resolved_current.json()[key] for key in ("sources", "nodes", "edges", "outputs", "metadata", "version")}
        )
    ) == composition_content_hash(
        CompositionState.from_dict(
            {key: resolution["new_state"][key] for key in ("sources", "nodes", "edges", "outputs", "metadata", "version")}
        )
    )
    with engine.connect() as conn:
        resolved_row = (
            conn.execute(
                select(interpretation_events_table).where(
                    interpretation_events_table.c.id == event["id"],
                )
            )
            .mappings()
            .one()
        )
    assert resolved_row["arguments_hash"] == event["arguments_hash"]
    assert resolved_row["approved_prompt_artifact_hash"] == expected_artifact_hash
    assert physical_sdk.await_count == len(physical_requests) == physical_count
    audits = _llm_audit_rows(engine)
    assert len(audits) == physical_count
    calls = [audit.tool_calls[0]["call"] for audit in audits]
    assert len({call["call_id"] for call in calls}) == physical_count
    assert {call["messages_hash"] for call in calls} == {stable_hash(request["messages"]) for request in physical_requests}
    expected_request_ids = {"planner-request-1"}
    expected_models = {"provider/planner-v1"}
    if not planner_path:
        expected_request_ids.update({"post-tool-request-2", "pending-proposal-end-review"})
        expected_models.update({"provider/post-tool-v1", client.app.state.composer_service._settings.composer_advisor_model})
    assert {call["provider_request_id"] for call in calls} == expected_request_ids
    assert {call["model_returned"] for call in calls} == expected_models
    for physical in physical_requests:
        (call,) = [call for call in calls if call["messages_hash"] == stable_hash(physical["messages"])]
        assert call["status"] == "success"
        assert call["model_requested"] == physical["model"]
        assert call["tools_spec_hash"] == (stable_hash(physical["tools"]) if physical.get("tools") is not None else None)
    with engine.connect() as conn:
        audit_rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    passes = [
        row.tool_calls[0]["pass"]
        for row in audit_rows
        if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == ADVISOR_CHECKPOINT_PASS_AUDIT_KIND
    ]
    assert len(passes) == end_count
    if not planner_path:
        assert passes[0]["phase"] == "end" and passes[0]["source"] == "model"
        assert passes[0]["verdict"] == "flagged" and passes[0]["publication_verdict"] == "ADMIT"
        assert passes[0]["provider_attempts"] == 1 and passes[0]["first_attempt_accepted"] is True
        assert passes[0]["publication_binding"] in {
            review.binding for review in reviews if json.loads(review.provider_payload_json) == end_payloads[0]
        }
    with engine.connect() as conn:
        operation = (
            conn.execute(
                select(composer_async_operations_table).where(
                    composer_async_operations_table.c.session_id == session_id,
                    composer_async_operations_table.c.operation_id == settled.accepted.json()["operation_id"],
                )
            )
            .mappings()
            .one()
        )
        attempts = (
            conn.execute(
                select(quota_provider_attempts_table).where(
                    quota_provider_attempts_table.c.session_id == session_id,
                )
            )
            .mappings()
            .all()
        )
        ledger = (
            conn.execute(
                select(token_usage_ledger_table).where(
                    token_usage_ledger_table.c.session_id == session_id,
                )
            )
            .mappings()
            .all()
        )
    assert operation["status"] == "completed"
    assert len(attempts) == len(ledger) == physical_count
    assert {attempt["attempt_id"] for attempt in attempts} == {call["call_id"] for call in calls}
    assert len({attempt["ledger_entry_id"] for attempt in attempts}) == physical_count
    assert {attempt["ledger_entry_id"] for attempt in attempts} == {entry["entry_id"] for entry in ledger}
    for attempt in attempts:
        assert attempt["settled_at"] is not None
        assert attempt["identity_id"] == operation["actor_user_id"] == "alice"
        assert attempt["source"] == "composer"
        assert attempt["operation_id"] == operation["session_operation_id"]
        assert attempt["operation_epoch"] == operation["session_operation_epoch"]
        assert attempt["lease_token"] == operation["session_operation_lease_token"]
        (entry,) = [entry for entry in ledger if entry["entry_id"] == attempt["ledger_entry_id"]]
        (call,) = [call for call in calls if call["call_id"] == attempt["attempt_id"]]
        assert entry["identity_id"] == "alice"
        assert entry["source"] == "composer"
        assert entry["model"] == call["model_returned"]
        assert entry["prompt_tokens"] == call["prompt_tokens"]
        assert entry["completion_tokens"] == call["completion_tokens"]
