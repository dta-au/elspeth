"""Failed-turn response fields for composer error helpers."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.errors import FailedTurnMetadata
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.composer.protocol import ComposerConvergenceError, ComposerPluginCrashError, ComposerRuntimePreflightError
from elspeth.web.composer.state import SourceSpec
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.sessions.composer_app_services import composer_app_services
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.routes import _handle_convergence_error, _handle_plugin_crash, _handle_runtime_preflight_failure
from elspeth.web.sessions.routes._helpers import _state_response
from tests.unit.web.sessions.test_routes import _EMPTY_STATE, _compose_session_operation_context, _make_app, _save_test_composition_state
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines

_CATALOG = create_catalog_service()
_PLUGIN_SNAPSHOT = PluginAvailabilitySnapshot.for_trained_operator(_CATALOG)
_PROFILE_REGISTRY = MagicMock(spec=OperatorProfileRegistry)


def _compose_context(session_id: UUID) -> SessionOperationContext:
    return SessionOperationContext(
        fence=SessionOperationFence(
            session_id=str(session_id),
            operation_id="operation_1",
            lease_token="lease_1",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )


@pytest.mark.asyncio
async def test_handle_convergence_error_returns_failed_turn() -> None:
    session_id = uuid4()
    failed_turn = FailedTurnMetadata(
        assistant_message_id="assistant_1",
        tool_calls_attempted=2,
        tool_responses_persisted=2,
    )
    body = await _handle_convergence_error(
        ComposerConvergenceError(3, failed_turn=failed_turn),
        service=cast(Any, object()),
        session_id=session_id,
        user_id="user_1",
        log_prefix="test",
        llm_composition_state_id=None,
        settings=object(),
        secret_service=None,
        plugin_snapshot=_PLUGIN_SNAPSHOT,
        profile_registry=_PROFILE_REGISTRY,
        catalog=_CATALOG,
        session_operation_context=_compose_context(session_id),
    )

    assert body["failed_turn"] == {
        "assistant_message_id": "assistant_1",
        "tool_calls_attempted": 2,
        "tool_responses_persisted": 2,
        "transcript_url": None,
    }


@pytest.mark.asyncio
async def test_handle_plugin_crash_returns_failed_turn() -> None:
    session_id = uuid4()
    failed_turn = FailedTurnMetadata(
        assistant_message_id="assistant_2",
        tool_calls_attempted=3,
        tool_responses_persisted=2,
    )
    body = await _handle_plugin_crash(
        ComposerPluginCrashError(RuntimeError("boom"), failed_turn=failed_turn),
        service=cast(Any, object()),
        session_id=session_id,
        user_id="user_1",
        log_prefix="test",
        llm_composition_state_id=None,
        settings=object(),
        secret_service=None,
        plugin_snapshot=_PLUGIN_SNAPSHOT,
        profile_registry=_PROFILE_REGISTRY,
        catalog=_CATALOG,
        session_operation_context=_compose_context(session_id),
    )

    assert body["failed_turn"] == {
        "assistant_message_id": "assistant_2",
        "tool_calls_attempted": 3,
        "tool_responses_persisted": 2,
        "transcript_url": None,
    }


@pytest.mark.asyncio
async def test_handle_plugin_crash_counts_persisted_tool_responses() -> None:
    session_id = uuid4()

    class _CountingService:
        async def count_tool_responses_for_assistant_async(
            self,
            *,
            session_id: str,
            assistant_message_id: str | None,
        ) -> int:
            assert assistant_message_id == "assistant_counted"
            assert session_id
            return 4

    failed_turn = FailedTurnMetadata(
        assistant_message_id="assistant_counted",
        tool_calls_attempted=4,
        tool_responses_persisted=None,
    )
    body = await _handle_plugin_crash(
        ComposerPluginCrashError(RuntimeError("boom"), failed_turn=failed_turn),
        service=cast(Any, _CountingService()),
        session_id=session_id,
        user_id="user_1",
        log_prefix="test",
        llm_composition_state_id=None,
        settings=object(),
        secret_service=None,
        plugin_snapshot=_PLUGIN_SNAPSHOT,
        profile_registry=_PROFILE_REGISTRY,
        catalog=_CATALOG,
        session_operation_context=_compose_context(session_id),
    )

    assert body["failed_turn"] == {
        "assistant_message_id": "assistant_counted",
        "tool_calls_attempted": 4,
        "tool_responses_persisted": 4,
        "transcript_url": None,
    }


@pytest.mark.asyncio
async def test_handle_runtime_preflight_failure_returns_failed_turn() -> None:
    session_id = uuid4()
    failed_turn = FailedTurnMetadata(
        assistant_message_id=None,
        tool_calls_attempted=1,
        tool_responses_persisted=0,
    )
    body = await _handle_runtime_preflight_failure(
        ComposerRuntimePreflightError(
            original_exc=RuntimeError("preflight"),
            partial_state=None,
            failed_turn=failed_turn,
        ),
        service=cast(Any, object()),
        session_id=session_id,
        user_id="user_1",
        log_prefix="test",
        llm_composition_state_id=None,
        settings=object(),
        secret_service=None,
        plugin_snapshot=_PLUGIN_SNAPSHOT,
        profile_registry=_PROFILE_REGISTRY,
        catalog=_CATALOG,
        session_operation_context=_compose_context(session_id),
    )

    assert body["failed_turn"] == {
        "assistant_message_id": None,
        "tool_calls_attempted": 1,
        "tool_responses_persisted": 0,
        "transcript_url": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["convergence", "plugin_crash", "preflight"])
async def test_partial_state_is_saved_response_json(tmp_path: Path, arm: str) -> None:
    app, service = _make_app(tmp_path)
    services = composer_app_services(app)
    session = await service.create_session("alice", "Recovery", "local")
    prior = await _save_test_composition_state(service, session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    candidate = replace(_EMPTY_STATE, version=prior.version + 1, sources={"input": SourceSpec("csv", "unfinished", {}, "discard")})
    if arm == "convergence":
        handler = _handle_convergence_error
        failure = ComposerConvergenceError(3, partial_state=candidate)
    elif arm == "plugin_crash":
        handler = _handle_plugin_crash
        failure = ComposerPluginCrashError(RuntimeError("plugin"), partial_state=candidate)
    else:
        handler = _handle_runtime_preflight_failure
        failure = ComposerRuntimePreflightError(original_exc=RuntimeError("preflight"), partial_state=candidate)

    async with _compose_session_operation_context(service, session.id) as context:
        body = await handler(
            failure,
            service,
            session.id,
            "alice",
            "test",
            prior.id,
            settings=services.settings,
            secret_service=services.scoped_secret_resolver,
            plugin_snapshot=services.plugin_snapshot_for_user_id("alice"),
            profile_registry=services.operator_profile_registry,
            catalog=services.catalog_service,
            session_operation_context=context,
        )

    _, saved = await service.get_state_versions(session.id)
    # Compared as text: ``==`` would let 0 pass for false and ignore the order of the keys.
    assert json.dumps(body["partial_state"], allow_nan=False) == json.dumps(_state_response(saved).model_dump(mode="json"))
