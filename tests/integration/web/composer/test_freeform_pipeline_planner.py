"""Freeform empty-pipeline requests use the canonical proposal lifecycle."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import structlog
from litellm.exceptions import APIError as LiteLLMAPIError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_planner import PLANNER_TERMINAL_INSTRUCTION, PipelinePlannerError
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.protocol import COMPOSER_HISTORY_USER_AUTHORED_KEY, ComposerResult
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.required_work import RequiredWorkSource, RequiredWorkTicket
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    blobs_table,
    chat_messages_table,
    composition_proposals_table,
    composition_states_table,
    proposal_events_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.advisor_review import parse_advisor_publication_review
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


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
    tool_calls: list[_ToolCall]


@dataclass
class _Choice:
    message: _Message


@dataclass
class _Response:
    choices: list[_Choice]
    usage: Mapping[str, object]
    model: str = "provider/planner-v1"
    id: str = "planner-request-1"
    # OpenRouter's served-endpoint name; absent unless a test sets it.
    provider: str | None = None


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _pipeline(data_dir: Path, session_id: str) -> dict[str, Any]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "options": {
                "path": str(data_dir / "blobs" / session_id / "input.csv"),
                "schema": {"mode": "observed"},
            },
            "on_validation_failure": "discard",
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "rows",
                "plugin": "json",
                "options": {
                    "path": str(data_dir / "outputs" / session_id / "result.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
    }


def _terminal_response(data_dir: Path, session_id: str) -> _Response:
    return _Response(
        choices=[
            _Choice(
                message=_Message(
                    content=None,
                    tool_calls=[
                        _ToolCall(
                            id="freeform-terminal",
                            function=_Function(
                                name="emit_pipeline_proposal",
                                arguments=json.dumps({"pipeline": _pipeline(data_dir, session_id)}),
                            ),
                        )
                    ],
                )
            )
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
    )


def _routing_terminal_response(data_dir: Path, session_id: str, *, condition: str) -> _Response:
    pipeline = _pipeline(data_dir, session_id)
    pipeline["nodes"] = [
        {
            "id": "route_amount",
            "node_type": "gate",
            "input": "rows",
            "condition": condition,
            "routes": ({"true": "fork", "false": "fork"} if condition == "True" else {"true": "high_value", "false": "standard"}),
            **({"fork_to": ["high_value", "standard"]} if condition == "True" else {}),
        }
    ]
    pipeline["outputs"] = [
        {
            "sink_name": sink_name,
            "plugin": "json",
            "options": {
                "path": str(data_dir / "outputs" / session_id / f"{sink_name}.jsonl"),
                "schema": {"mode": "observed"},
                "format": "jsonl",
                "mode": "write",
                "collision_policy": "auto_increment",
            },
            "on_write_failure": "discard",
        }
        for sink_name in ("high_value", "standard")
    ]
    return _Response(
        choices=[
            _Choice(
                message=_Message(
                    content=None,
                    tool_calls=[
                        _ToolCall(
                            id=f"freeform-routing-{condition}",
                            function=_Function(
                                name="emit_pipeline_proposal",
                                arguments=json.dumps({"pipeline": pipeline}),
                            ),
                        )
                    ],
                )
            )
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("persisted_base", [False, True], ids=["absent-base", "present-base"])
async def test_empty_build_stages_one_canonical_pipeline_proposal_for_both_trust_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trust_mode: str,
    persisted_base: bool,
) -> None:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    await sessions.update_composer_preferences(
        session.id,
        trust_mode=trust_mode,  # type: ignore[arg-type]
        density_default="high",
        actor="test",
    )
    user_message = await sessions.add_message(
        session.id,
        "user",
        "Build a CSV to JSONL pipeline.",
        writer_principal="route_user_message",
    )
    current_state = None
    if persisted_base:
        current_state = await sessions.save_composition_state(
            session.id,
            CompositionStateData(
                sources={},
                nodes=[],
                edges=[],
                outputs=[],
                metadata_={"name": "Untitled Pipeline", "description": ""},
                is_valid=False,
            ),
            provenance="session_seed",
        )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )
    requests: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> _Response:
        requests.append(kwargs)
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr("litellm.acompletion", completion)

    result = await composer.compose(
        "Build a CSV to JSONL pipeline.",
        [],
        _empty_state(),
        session_id=str(session.id),
        current_state_id=str(current_state.id) if current_state is not None else None,
        user_id="planner-user",
        user_message_id=str(user_message.id),
    )

    proposals = await sessions.list_composition_proposals(session.id, status="pending")
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.tool_name == "set_pipeline"
    assert deep_thaw(proposal.arguments_json) == _pipeline(tmp_path, str(session.id))
    assert proposal.pipeline_metadata is not None
    assert proposal.pipeline_metadata.base["kind"] == ("present" if persisted_base else "absent")
    assert proposal.base_state_id == (current_state.id if current_state is not None else None)
    if current_state is not None:
        assert proposal.pipeline_metadata.base == {
            "kind": "present",
            "state_id": str(current_state.id),
            "composition_content_hash": composition_content_hash(_empty_state()),
        }
    assert result.state == _empty_state()
    if trust_mode == "auto_commit":
        assert result.pipeline_commit_intent is not None
        assert result.pipeline_commit_intent.proposal_id == proposal.id
        assert result.pipeline_commit_intent.draft_hash == proposal.pipeline_metadata.draft_hash  # type: ignore[union-attr]
    else:
        assert result.pipeline_commit_intent is None

    with engine.connect() as conn:
        audit_rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    planner_audit_kinds = [
        calls[0].get("_kind")
        for role, calls in audit_rows
        if role == "audit" and calls and calls[0].get("_kind") in {"llm_call_audit", "planner_attempt_audit"}
    ]
    assert planner_audit_kinds == ["llm_call_audit", "planner_attempt_audit"]
    assert len(requests) == 1
    assert requests[0]["max_tokens"] == settings.composer_planner_max_completion_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_mode", ["explicit_approve", "auto_commit"])
async def test_second_empty_build_while_a_proposal_is_pending_stages_no_second_proposal_under_explicit_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trust_mode: str,
) -> None:
    """The planner must not add a same-base sibling to a pending proposal the user has not decided.

    The provider still plans the second request and its audit persists; only
    the publication is refused. ``auto_commit`` keeps its existing behaviour.
    """
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    await sessions.update_composer_preferences(session.id, trust_mode="explicit_approve", density_default="high", actor="test")
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )
    requests: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> _Response:
        requests.append(kwargs)
        response = _terminal_response(tmp_path, str(session.id))
        # A real provider issues a fresh tool-call id for every completion.
        calls = response.choices[0].message.tool_calls
        calls[0] = _ToolCall(id=f"freeform-terminal-{len(requests)}", function=calls[0].function)
        return response

    monkeypatch.setattr("litellm.acompletion", completion)

    async def build(text: str) -> Any:
        user_message = await sessions.add_message(session.id, "user", text, writer_principal="route_user_message")
        return await composer.compose(
            text,
            [],
            _empty_state(),
            session_id=str(session.id),
            current_state_id=None,
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )

    await build("Build a CSV to JSONL pipeline.")
    (first,) = await sessions.list_composition_proposals(session.id, status="pending")
    if trust_mode == "auto_commit":
        await sessions.update_composer_preferences(session.id, trust_mode="auto_commit", density_default="high", actor="test")

    second = await build("Build it again, the same way.")

    # The provider planned both requests: the refusal never replaces the planner.
    assert len(requests) == 2
    pending = await sessions.list_composition_proposals(session.id, status="pending")
    if trust_mode == "explicit_approve":
        assert [proposal.id for proposal in pending] == [first.id]
        assert str(first.id) in second.message
        assert "was not recorded" in second.message
        assert second.pipeline_commit_intent is None
    else:
        assert len(pending) == 2
    assert second.state == _empty_state()


@pytest.mark.asyncio
async def test_planner_llm_call_audit_persists_the_served_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline planner records its call through ``build_llm_call_record(response=...)``.

    That branch reads the provider object directly rather than an admitted
    metadata carrier, so ``provider_served`` must be proven on the persisted
    ``llm_call_audit`` row of a real planner turn, not only on the compose loop.
    """
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    user_message = await sessions.add_message(
        session.id,
        "user",
        "Build a CSV to JSONL pipeline.",
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )

    async def completion(**_kwargs: Any) -> _Response:
        response = _terminal_response(tmp_path, str(session.id))
        response.provider = "DeepInfra"
        return response

    monkeypatch.setattr("litellm.acompletion", completion)

    await composer.compose(
        "Build a CSV to JSONL pipeline.",
        [],
        _empty_state(),
        session_id=str(session.id),
        user_id="planner-user",
        user_message_id=str(user_message.id),
    )

    with engine.connect() as conn:
        audit_rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    planner_calls = [
        calls[0]["call"]
        for role, calls in audit_rows
        if role == "audit" and calls and calls[0].get("_kind") == "llm_call_audit" and calls[0]["call"]["planner_call_ordinal"] is not None
    ]
    assert len(planner_calls) == 1
    assert planner_calls[0]["provider_served"] == "DeepInfra"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_trust_mode", "flipped_trust_mode"),
    [("auto_commit", "explicit_approve"), ("explicit_approve", "auto_commit")],
    ids=["downgrade-mid-plan", "upgrade-mid-plan"],
)
async def test_trust_mode_change_during_planning_revokes_auto_commit_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_trust_mode: str,
    flipped_trust_mode: str,
) -> None:
    """A preference flip while the planner is in a provider call requires review.

    Regression for elspeth-01d4c6e683: trust authority was snapshotted before
    the provider call, so a user switching auto_commit -> explicit_approve
    mid-plan still had the in-flight plan committed automatically. Auto-commit
    now requires the pre-plan snapshot AND the preference at staging time to
    both be auto_commit; any mismatch lands the proposal on the review path.
    """
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    await sessions.update_composer_preferences(
        session.id,
        trust_mode=initial_trust_mode,  # type: ignore[arg-type]
        density_default="high",
        actor="test",
    )
    user_message = await sessions.add_message(
        session.id,
        "user",
        "Build a CSV to JSONL pipeline.",
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )

    async def completion(**kwargs: Any) -> _Response:
        # The preference flip lands while the provider call is in flight —
        # after the planner snapshotted preferences, before staging.
        await sessions.update_composer_preferences(
            session.id,
            trust_mode=flipped_trust_mode,  # type: ignore[arg-type]
            density_default="high",
            actor="test",
        )
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr("litellm.acompletion", completion)

    result = await composer.compose(
        "Build a CSV to JSONL pipeline.",
        [],
        _empty_state(),
        session_id=str(session.id),
        current_state_id=None,
        user_id="planner-user",
        user_message_id=str(user_message.id),
    )

    # Either direction of mismatch must land on the review path: the
    # proposal is staged as pending and no commit intent is granted.
    proposals = await sessions.list_composition_proposals(session.id, status="pending")
    assert len(proposals) == 1
    assert result.pipeline_commit_intent is None
    assert "for your review" in result.message


@pytest.mark.asyncio
async def test_referential_empty_build_projects_authoritative_prior_user_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A referential build turn must not erase the request it refers to."""
    message = "Build the requested pipeline."
    _engine, sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )
    original_request = (
        "Read transactions.csv, route rows where amount > 500 to high_value, route every other row to standard, and write both as JSONL."
    )
    refinement = "Keep an audit trace field in both outputs."
    requests: list[dict[str, Any]] = []
    responses = [
        _routing_terminal_response(tmp_path, str(session.id), condition="row['amount'] > 500"),
    ]

    async def completion(**kwargs: Any) -> _Response:
        requests.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr("litellm.acompletion", completion)

    await composer.compose(
        message,
        [
            {"role": "user", "content": original_request, COMPOSER_HISTORY_USER_AUTHORED_KEY: True},
            {"role": "assistant", "content": "I can prepare that pipeline."},
            {"role": "user", "content": refinement, COMPOSER_HISTORY_USER_AUTHORED_KEY: True},
            {"role": "assistant", "content": "Understood."},
        ],
        _empty_state(),
        session_id=str(session.id),
        user_id="planner-user",
        user_message_id=str(user_message.id),
    )

    assert len(requests) == 1
    provider_requests: list[tuple[str, dict[str, Any]]] = []
    for provider_message in requests[0]["messages"]:
        if provider_message["role"] != "user":
            continue
        try:
            payload = json.loads(provider_message["content"])
        except json.JSONDecodeError:
            continue
        if type(payload) is dict and "instruction" in payload and payload["instruction"] == PLANNER_TERMINAL_INSTRUCTION:
            provider_requests.append((provider_message["content"], payload))
    assert len(provider_requests) == 1
    _provider_user_message, provider_payload = provider_requests[0]
    assert provider_payload["intent"] == message
    assert provider_payload["conversation_context"] == {
        "prior_user_requests": [
            {"history_index": 0, "content": original_request},
            {"history_index": 2, "content": refinement},
        ],
        "additional_prior_user_requests_omitted": 0,
        "prior_assistant_messages": [
            {"history_index": 1, "content": "I can prepare that pipeline."},
            {"history_index": 3, "content": "Understood."},
        ],
    }
    authoritative_requests = json.dumps(provider_payload["conversation_context"]["prior_user_requests"])
    assert "I can prepare that pipeline." not in authoritative_requests
    assert "Understood." not in authoritative_requests
    proposals = await sessions.list_composition_proposals(session.id, status="pending")
    assert len(proposals) == 1
    assert deep_thaw(proposals[0].arguments_json)["nodes"][0]["condition"] == "row['amount'] > 500"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trust_mode", "expected_status", "expected_reason"),
    [
        ("auto_commit", "rejected", "request_cancelled"),
        ("explicit_approve", "pending", None),
    ],
)
async def test_cancellation_during_proposal_create_preserves_trust_mode_lifecycle_without_dispatch_or_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trust_mode: str,
    expected_status: str,
    expected_reason: str | None,
) -> None:
    """Cancelled auto mode terminalises; explicit review stays crash-resumable."""
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    await sessions.update_composer_preferences(
        session.id,
        trust_mode=trust_mode,  # type: ignore[arg-type]
        density_default="high",
        actor="test",
    )
    user_message = await sessions.add_message(
        session.id,
        "user",
        "Build a CSV to JSONL pipeline.",
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )

    async def completion(**_kwargs: Any) -> _Response:
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr("litellm.acompletion", completion)

    loop = asyncio.get_running_loop()
    worker_started = asyncio.Event()
    release_worker = threading.Event()
    worker_finished = asyncio.Event()
    from elspeth.web.sessions import service as sessions_module

    original_finish_once = sessions_module.run_required_sql_finish_once
    creation_tickets: list[RequiredWorkTicket] = []

    async def pause_create_worker(ticket: RequiredWorkTicket, func: Callable[[], Any]) -> Any:
        if ticket.key.source is not RequiredWorkSource.PROPOSAL_CREATION_SQL:
            return await original_finish_once(ticket, func)
        assert ticket.key.session_id == str(session.id)
        creation_tickets.append(ticket)

        def paused_create() -> Any:
            loop.call_soon_threadsafe(worker_started.set)
            if not release_worker.wait(timeout=5.0):
                raise TimeoutError("test did not release proposal creation worker")
            try:
                return func()
            finally:
                loop.call_soon_threadsafe(worker_finished.set)

        return await original_finish_once(ticket, paused_create)

    monkeypatch.setattr(sessions_module, "run_required_sql_finish_once", pause_create_worker)
    compose_task = asyncio.create_task(
        composer.compose(
            "Build a CSV to JSONL pipeline.",
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )
    )
    await asyncio.wait_for(worker_started.wait(), timeout=5.0)
    compose_task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    cancellation_escaped_before_worker = compose_task.done()
    release_worker.set()
    await asyncio.wait_for(worker_finished.wait(), timeout=5.0)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(compose_task, timeout=5.0)

    assert len(creation_tickets) == 1
    assert creation_tickets[0].complete
    proposals = await sessions.list_composition_proposals(session.id)
    assert not cancellation_escaped_before_worker, "request cancellation escaped while proposal creation was still in flight"
    assert len(proposals) == 1
    assert proposals[0].status == expected_status
    assert proposals[0].committed_state_id is None
    authority = await sessions.get_authoritative_pipeline_proposal(
        session_id=session.id,
        proposal_id=proposals[0].id,
    )
    assert authority.row.status == expected_status

    with engine.connect() as conn:
        terminal_payloads = (
            conn.execute(select(proposal_events_table.c.payload).where(proposal_events_table.c.event_type == "proposal.rejected"))
            .scalars()
            .all()
        )
        assert conn.execute(select(composition_states_table)).all() == []
        audit_rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    if expected_reason is None:
        assert terminal_payloads == []
    else:
        assert len(terminal_payloads) == 1
        assert terminal_payloads[0]["reason_code"] == expected_reason
        assert terminal_payloads[0]["dispatch"] is None
    assert any(role == "audit" and calls and calls[0].get("_kind") == "llm_call_audit" for role, calls in audit_rows)
    assert not any(calls and calls[0].get("_kind") == "audit" for _role, calls in audit_rows)

    # A subsequent real write proves proposal creation and cancellation cleanup
    # released the process/session transaction locks.
    await asyncio.wait_for(
        sessions.add_message(session.id, "system", "lock probe", writer_principal="route_system_message"),
        timeout=2.0,
    )


@pytest.mark.asyncio
async def test_auto_commit_cancellation_survives_rejection_failure_and_repeated_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Required SQL retains both request cancellations and the exact cleanup failure."""
    from elspeth.web.sessions import service as sessions_module

    message = "Build a CSV to JSONL pipeline."
    engine, sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )
    await sessions.update_composer_preferences(
        session.id,
        trust_mode="auto_commit",
        density_default="high",
        actor="test",
    )

    async def completion(**_kwargs: Any) -> _Response:
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr("litellm.acompletion", completion)

    loop = asyncio.get_running_loop()
    proposal_created = asyncio.Event()
    release_create_result = threading.Event()
    creation_worker_finished = asyncio.Event()
    rejection_started = asyncio.Event()
    release_rejection = threading.Event()
    rejection_worker_finished = asyncio.Event()
    rejection_kwargs: dict[str, Any] = {}
    original_finish_once = sessions_module.run_required_sql_finish_once
    original_reject = sessions.reject_pipeline_composition_proposal_finish_once
    creation_cancellations: list[asyncio.CancelledError] = []
    rejection_cancellations: list[asyncio.CancelledError] = []
    observed_tickets: list[RequiredWorkTicket] = []
    rejection_failure = AuditIntegrityError("rejection audit write failed")

    async def observe_rejection(**kwargs: Any) -> Any:
        expected = kwargs["expected"]
        rejection_kwargs.update(reason=expected.reason, dispatch=expected.dispatch, actor=expected.actor)
        return await original_reject(**kwargs)

    async def hold_required_sql(ticket: RequiredWorkTicket, func: Callable[[], Any]) -> Any:
        if ticket.key.source is RequiredWorkSource.PROPOSAL_CREATION_SQL:
            assert ticket.key.session_id == str(session.id)
            observed_tickets.append(ticket)

            def held_create() -> Any:
                try:
                    row = func()
                    loop.call_soon_threadsafe(proposal_created.set)
                    if not release_create_result.wait(timeout=5.0):
                        raise TimeoutError("test did not release committed proposal creation worker")
                    return row
                finally:
                    loop.call_soon_threadsafe(creation_worker_finished.set)

            outcome = await original_finish_once(ticket, held_create)
            creation_cancellations.extend(outcome.deferred_cancellations)
            return outcome
        if ticket.key.source is RequiredWorkSource.PROPOSAL_REJECTION_SQL:
            assert ticket.key.session_id == str(session.id)
            observed_tickets.append(ticket)

            def failing_rejection() -> Any:
                try:
                    loop.call_soon_threadsafe(rejection_started.set)
                    if not release_rejection.wait(timeout=5.0):
                        raise TimeoutError("test did not release proposal rejection worker")
                    raise rejection_failure
                finally:
                    loop.call_soon_threadsafe(rejection_worker_finished.set)

            outcome = await original_finish_once(ticket, failing_rejection)
            rejection_cancellations.extend(outcome.deferred_cancellations)
            return outcome
        return await original_finish_once(ticket, func)

    monkeypatch.setattr(sessions_module, "run_required_sql_finish_once", hold_required_sql)
    monkeypatch.setattr(sessions, "reject_pipeline_composition_proposal_finish_once", observe_rejection)

    compose_task = asyncio.create_task(
        composer.compose(
            message,
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )
    )
    await asyncio.wait_for(proposal_created.wait(), timeout=5.0)
    compose_task.cancel("initial request cancellation")
    await asyncio.sleep(0)
    release_create_result.set()
    await asyncio.wait_for(rejection_started.wait(), timeout=5.0)
    compose_task.cancel("later shutdown cancellation")
    await asyncio.sleep(0)
    release_rejection.set()

    with pytest.raises(BaseExceptionGroup) as exc_info:
        await asyncio.wait_for(compose_task, timeout=5.0)

    def original_leaves(root: BaseException) -> tuple[BaseException, ...]:
        if isinstance(root, BaseExceptionGroup):
            return tuple(leaf for child in root.exceptions for leaf in original_leaves(child))
        return (root,)

    assert type(exc_info.value) is BaseExceptionGroup
    assert len(creation_cancellations) == len(rejection_cancellations) == 1
    leaves = original_leaves(exc_info.value)
    assert len(leaves) == 3
    assert leaves[0] is creation_cancellations[0]
    assert leaves[1] is rejection_failure
    assert leaves[2] is rejection_cancellations[0]
    assert type(leaves[0]) is type(leaves[2]) is asyncio.CancelledError
    assert leaves[0].args == ("initial request cancellation",)
    assert leaves[2].args == ("later shutdown cancellation",)
    assert str(rejection_failure) == "rejection audit write failed"
    assert len(observed_tickets) == 2
    assert all(ticket.complete for ticket in observed_tickets)
    assert creation_worker_finished.is_set()
    assert rejection_worker_finished.is_set()
    assert rejection_kwargs["reason"] == "request_cancelled"
    assert rejection_kwargs["dispatch"] is None
    assert rejection_kwargs["actor"] == "system:auto_reject_request_cancelled"
    proposals = await sessions.list_composition_proposals(session.id)
    assert len(proposals) == 1
    assert proposals[0].status == "pending", "failed terminal cleanup must not fabricate a rejected row"
    with engine.connect() as conn:
        assert conn.execute(select(composition_states_table)).all() == []
        audit_rows = conn.execute(select(chat_messages_table.c.role, chat_messages_table.c.tool_calls)).all()
    assert any(role == "audit" and calls and calls[0].get("_kind") == "llm_call_audit" for role, calls in audit_rows)
    assert not any(calls and calls[0].get("_kind") == "audit" for _role, calls in audit_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "state"),
    [
        ("What can you help me build?", _empty_state()),
        (
            "Add a JSONL output to this pipeline.",
            CompositionState(
                source=SourceSpec(
                    plugin="csv",
                    on_success="rows",
                    options={"path": "/tmp/input.csv", "schema": {"mode": "observed"}},
                    on_validation_failure="discard",
                ),
                nodes=(),
                edges=(),
                outputs=(),
                metadata=PipelineMetadata(),
                version=1,
            ),
        ),
    ],
    ids=["empty-informational", "nonempty-incremental"],
)
async def test_structural_entry_selects_planner_or_ordinary_compose_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    state: CompositionState,
) -> None:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    user_message = await sessions.add_message(
        session.id,
        "user",
        message,
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )
    expected = ComposerResult(message="ordinary loop", state=state)
    ordinary_loop = AsyncMock(spec=composer._compose_loop, return_value=expected)
    monkeypatch.setattr(composer, "_compose_loop", ordinary_loop)
    planner_path = not state.sources
    provider_requests: list[dict[str, Any]] = []
    reply = "I can help you plan a pipeline and explain the available plugins."

    async def completion(**kwargs: Any) -> _Response:
        provider_requests.append(kwargs)
        if "response_format" in kwargs:
            assert len(provider_requests) == 2, "Exactly one END follows the planner's informational answer"
            assert kwargs["model"] == settings.composer_advisor_model
            assert kwargs.get("tools") is None
            review = parse_advisor_publication_review(kwargs["messages"][1]["content"])
            assert review["current_request"] == message
            assert review["candidate_reply"] == reply
            assert review["saved_effects"]["saved_revision_count"] == 0
            assert review["saved_effects"]["net_changed"] is False
            content = json.dumps(
                {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
            )
        else:
            assert len(provider_requests) == 1, "Only one informational planner response is supplied"
            assert kwargs["model"] == settings.composer_model
            names = [tool["function"]["name"] for tool in kwargs["tools"]]
            assert "emit_pipeline_proposal" in names
            assert "set_pipeline" not in names
            content = reply
        return _Response(
            choices=[_Choice(message=_Message(content=content, tool_calls=[]))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            model=kwargs["model"],
        )

    monkeypatch.setattr("litellm.acompletion", completion)

    result = await composer.compose(
        message,
        [],
        state,
        session_id=str(session.id),
        user_id="planner-user",
        user_message_id=str(user_message.id),
    )

    if planner_path:
        ordinary_loop.assert_not_awaited()
        assert len(provider_requests) == 2
        assert result.message.startswith(reply)
        assert result.state == state
        with engine.connect() as conn:
            assert conn.execute(select(composition_states_table)).all() == []
    else:
        assert result is expected
        ordinary_loop.assert_awaited_once()
        assert provider_requests == []
    assert await sessions.list_composition_proposals(session.id) == []


@pytest.mark.asyncio
async def test_planner_audit_failure_publishes_no_proposal_authority_or_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    user_message = await sessions.add_message(
        session.id,
        "user",
        "Build a CSV to JSONL pipeline.",
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )

    provider_calls: list[dict[str, Any]] = []

    async def completion(**kwargs: Any) -> _Response:
        provider_calls.append(kwargs)
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr("litellm.acompletion", completion)
    # Fail the planner cohort in its real SQL worker, after guard admission
    # and the physical provider checkpoint have completed independently.
    original_insert = sessions._insert_chat_message
    audit_failure = SQLAlchemyError("audit write failed")
    failed_inserts: list[SQLAlchemyError] = []

    def fail_planner_attempt_insert(*args: Any, **kwargs: Any) -> Any:
        tool_calls = kwargs["tool_calls"]
        if kwargs["role"] == "audit" and tool_calls and tool_calls[0]["_kind"] == "planner_attempt_audit":
            failed_inserts.append(audit_failure)
            raise audit_failure
        return original_insert(*args, **kwargs)

    monkeypatch.setattr(sessions, "_insert_chat_message", fail_planner_attempt_insert)

    with pytest.raises(AuditIntegrityError, match="audit persistence failed before proposal creation") as caught:
        await composer.compose(
            "Build a CSV to JSONL pipeline.",
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )

    assert failed_inserts == [audit_failure]
    assert caught.value.__cause__ is audit_failure
    assert len(provider_calls) == 1
    persisted = await sessions.get_messages(session.id, limit=None)
    durable_call_kinds = [
        envelope["_kind"]
        for row in persisted
        for envelope in (row.tool_calls or ())
        if envelope["_kind"] in {"prompt_guard_audit", "llm_call_audit", "planner_attempt_audit"}
    ]
    assert durable_call_kinds == ["prompt_guard_audit", "llm_call_audit"]
    assert await sessions.list_composition_proposals(session.id) == []
    with engine.connect() as conn:
        assert conn.execute(select(composition_proposals_table)).all() == []
        assert conn.execute(select(proposal_events_table)).all() == []
        assert conn.execute(select(composition_states_table)).all() == []


async def _recipe_composer_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    message: str,
) -> tuple[Any, SessionServiceImpl, Any, Any, ComposerServiceImpl]:
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="planner-user")
        grant_test_pipeline_user(conn, identity_id="planner-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("planner-user", "Planner", "local")
    user_message = await sessions.add_message(
        session.id,
        "user",
        message,
        writer_principal="route_user_message",
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_boot_probe_enabled=False,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        create_catalog_service(),
        settings,
        sessions_service=sessions,
        session_engine=engine,
    )
    return engine, sessions, session, user_message, composer


@pytest.mark.asyncio
async def test_freeform_matching_provider_cancellation_persists_once_without_self_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider cancellation remains the original exception after its audit commits."""
    message = "Build a CSV to JSONL pipeline."
    engine, sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )

    async def cancelling_completion(**_kwargs: Any) -> _Response:
        raise asyncio.CancelledError("provider cancelled matching freeform planner request")

    monkeypatch.setattr("litellm.acompletion", cancelling_completion)

    with pytest.raises(asyncio.CancelledError) as caught:
        await composer.compose(
            message,
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )

    assert type(caught.value) is asyncio.CancelledError
    assert caught.value.args == ("provider cancelled matching freeform planner request",)
    assert caught.value.__cause__ is None
    persisted = await sessions.get_messages(session.id, limit=None)
    audit_calls = [
        envelope["call"] for row in persisted for envelope in (row.tool_calls or ()) if envelope.get("_kind") == "llm_call_audit"
    ]
    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == ComposerLLMCallStatus.CANCELLED.value
    assert await sessions.list_composition_proposals(session.id) == []
    _assert_no_pipeline_side_effects(engine)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_outcome", "expected_status"),
    (
        ("success", ComposerLLMCallStatus.SUCCESS),
        ("error", ComposerLLMCallStatus.API_ERROR),
        ("cancel", ComposerLLMCallStatus.CANCELLED),
    ),
)
async def test_freeform_planner_manifest_mismatch_is_durable_before_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_outcome: str,
    expected_status: ComposerLLMCallStatus,
) -> None:
    import elspeth.web.composer.pipeline_planner as planner_module

    message = "Build a CSV to JSONL pipeline."
    engine, sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )
    requests: list[dict[str, Any]] = []
    manifests: list[Any] = []
    owned_messages: list[list[dict[str, Any]]] = []
    integrity_failures: list[AuditIntegrityError] = []
    real_builder = planner_module.build_planner_capability_manifest  # type: ignore[attr-defined]
    real_matcher = planner_module._assert_planner_call_matches_manifest
    provider_failure: BaseException | None = None
    if provider_outcome == "error":
        provider_failure = LiteLLMAPIError(
            status_code=503,
            message="provider unavailable",
            llm_provider="test-provider",
            model="test/planner",
        )
    elif provider_outcome == "cancel":
        provider_failure = asyncio.CancelledError()

    def capture_manifest(**kwargs: Any) -> Any:
        manifest = real_builder(**kwargs)
        manifests.append(manifest)
        owned_messages.append(kwargs["messages"])
        return manifest

    def observe_mismatch(call: Any, manifest: Any, recorder: Any) -> None:
        try:
            real_matcher(call, manifest, recorder)
        except AuditIntegrityError as failure:
            integrity_failures.append(failure)
            raise

    async def mutating_completion(**kwargs: Any) -> _Response:
        assert len(owned_messages) == 1
        assert kwargs["messages"] is not owned_messages[0]
        original_content = owned_messages[0][0]["content"]
        kwargs["messages"][0]["content"] += "\nprovider-side mutation"
        assert owned_messages[0][0]["content"] == original_content
        # Guarded SDK kwargs are detached. Corrupt the actual planner-owned
        # context after its real manifest was built to exercise the integrity gate.
        owned_messages[0][0]["content"] += "\nowned planner input mutation"
        requests.append(kwargs)
        if provider_failure is not None:
            raise provider_failure
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr(planner_module, "build_planner_capability_manifest", capture_manifest)
    monkeypatch.setattr(planner_module, "_assert_planner_call_matches_manifest", observe_mismatch)
    monkeypatch.setattr("litellm.acompletion", mutating_completion)

    expected_error_type = {
        "success": AuditIntegrityError,
        "error": ExceptionGroup,
        "cancel": BaseExceptionGroup,
    }[provider_outcome]
    with pytest.raises(expected_error_type) as caught:
        await composer.compose(
            message,
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )

    assert type(caught.value) is expected_error_type
    assert len(integrity_failures) == 1
    assert type(integrity_failures[0]) is AuditIntegrityError
    assert str(integrity_failures[0]) == "planner call inputs changed after capability manifest construction"
    if provider_failure is None:
        assert caught.value is integrity_failures[0]
    else:
        assert isinstance(caught.value, BaseExceptionGroup)
        assert caught.value.message == "Provider original body and audit construction outcomes"
        assert len(caught.value.exceptions) == 2
        assert caught.value.exceptions[0] is provider_failure
        assert caught.value.exceptions[1] is integrity_failures[0]

    persisted = await sessions.get_messages(session.id, limit=None)
    audit_calls = [
        envelope["call"] for row in persisted for envelope in (row.tool_calls or ()) if envelope.get("_kind") == "llm_call_audit"
    ]
    assert len(requests) == len(manifests) == len(audit_calls) == 1
    assert audit_calls[0]["status"] == expected_status.value
    assert audit_calls[0]["messages_hash"] != manifests[0].rendered_prompt_hash
    assert audit_calls[0]["tools_spec_hash"] == manifests[0].effective_tool_hash
    assert await sessions.list_composition_proposals(session.id) == []
    _assert_no_pipeline_side_effects(engine)


@pytest.mark.asyncio
async def test_freeform_manifest_mismatch_audit_write_defers_request_cancellation_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request cancel racing mismatch-audit persistence wins after the row commits."""
    import elspeth.web.composer.pipeline_planner as planner_module

    message = "Build a CSV to JSONL pipeline."
    engine, sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )

    owned_messages: list[list[dict[str, Any]]] = []
    real_builder = planner_module.build_planner_capability_manifest

    def capture_manifest(**kwargs: Any) -> Any:
        manifest = real_builder(**kwargs)
        owned_messages.append(kwargs["messages"])
        return manifest

    async def mutating_completion(**kwargs: Any) -> _Response:
        assert len(owned_messages) == 1
        assert kwargs["messages"] is not owned_messages[0]
        original_content = owned_messages[0][0]["content"]
        kwargs["messages"][0]["content"] += "\nprovider-side mutation"
        assert owned_messages[0][0]["content"] == original_content
        owned_messages[0][0]["content"] += "\nowned planner input mutation"
        return _terminal_response(tmp_path, str(session.id))

    monkeypatch.setattr(planner_module, "build_planner_capability_manifest", capture_manifest)
    monkeypatch.setattr("litellm.acompletion", mutating_completion)

    loop = asyncio.get_running_loop()
    audit_worker_started = asyncio.Event()
    release_audit_worker = threading.Event()
    audit_worker_finished = asyncio.Event()
    original_insert = sessions._insert_chat_message  # type: ignore[attr-defined]

    def pause_mismatch_audit_insert(*args: Any, **kwargs: Any) -> Any:
        row_id = original_insert(*args, **kwargs)
        tool_calls = kwargs["tool_calls"]
        # Physical evidence already checkpointed; race the manifest-mismatch cohort.
        if kwargs["role"] == "audit" and tool_calls and tool_calls[0]["_kind"] == "planner_attempt_audit":
            loop.call_soon_threadsafe(audit_worker_started.set)
            if not release_audit_worker.wait(timeout=5.0):
                raise TimeoutError("test did not release mismatch audit worker")
            loop.call_soon_threadsafe(audit_worker_finished.set)
        return row_id

    monkeypatch.setattr(sessions, "_insert_chat_message", pause_mismatch_audit_insert)
    compose_task = asyncio.create_task(
        composer.compose(
            message,
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )
    )
    await asyncio.wait_for(audit_worker_started.wait(), timeout=5.0)
    compose_task.cancel("request cancelled during mismatch audit persistence")
    await asyncio.sleep(0)
    cancellation_escaped_before_worker = compose_task.done()
    release_audit_worker.set()
    await asyncio.wait_for(audit_worker_finished.wait(), timeout=5.0)

    with pytest.raises(asyncio.CancelledError) as caught:
        await asyncio.wait_for(compose_task, timeout=5.0)

    assert not cancellation_escaped_before_worker
    assert caught.value.args == ("request cancelled during mismatch audit persistence",)
    assert type(caught.value.__cause__) is AuditIntegrityError
    assert "planner call inputs changed" in str(caught.value.__cause__)
    persisted = await sessions.get_messages(session.id, limit=None)
    audit_calls = [
        envelope["call"] for row in persisted for envelope in (row.tool_calls or ()) if envelope.get("_kind") == "llm_call_audit"
    ]
    assert len(audit_calls) == 1
    assert audit_calls[0]["status"] == ComposerLLMCallStatus.SUCCESS.value
    assert await sessions.list_composition_proposals(session.id) == []
    _assert_no_pipeline_side_effects(engine)


def _assert_no_pipeline_side_effects(engine: Any) -> None:
    with engine.connect() as conn:
        assert conn.execute(select(blobs_table)).all() == []
        assert conn.execute(select(composition_proposals_table)).all() == []
        assert conn.execute(select(proposal_events_table)).all() == []
        assert conn.execute(select(composition_states_table)).all() == []


@pytest.mark.asyncio
async def test_freeform_compose_routes_to_the_planner_without_pipeline_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Freeform compose reaches the provider planner, and a planner failure
    leaves zero pipeline side effects.
    """
    message = "Build the requested pipeline."
    engine, _sessions, session, user_message, composer = await _recipe_composer_context(
        tmp_path,
        monkeypatch,
        message=message,
    )
    from elspeth.web.composer import planning_application

    fallback = AsyncMock(
        spec=planning_application.plan_pipeline,
        side_effect=PipelinePlannerError("planner provider unavailable", code=ComposerPlannerCode.PROVIDER_ERROR),
    )
    monkeypatch.setattr(planning_application, "plan_pipeline", fallback)

    with pytest.raises(PipelinePlannerError, match="planner provider unavailable") as failed:
        await composer.compose(
            message,
            [],
            _empty_state(),
            session_id=str(session.id),
            user_id="planner-user",
            user_message_id=str(user_message.id),
        )

    assert failed.value.code == ComposerPlannerCode.PROVIDER_ERROR.value
    fallback.assert_awaited_once()
    _assert_no_pipeline_side_effects(engine)
