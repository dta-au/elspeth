"""Tests for WebSocket /ws/runs/{run_id} endpoint.

Verifies authentication close codes (4001), IDOR protection close codes
(4004), and the pre-accept vs post-accept distinction: auth failures close
BEFORE accept (client never sees a successful connection), while IDOR
failures close AFTER accept (connection established, then terminated).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.routing import APIWebSocketRoute
from starlette.websockets import WebSocketDisconnect

from elspeth.web.auth.models import UserIdentity
from elspeth.web.auth.session_token import SessionBinding
from elspeth.web.composer_stream_auth import ComposerStreamAuthServices
from elspeth.web.execution.errors import InvalidRunEventCursorError
from elspeth.web.execution.schemas import (
    ProgressData,
    RunAccounting,
    RunAccountingIntegrity,
    RunAccountingRouting,
    RunAccountingSource,
    RunAccountingTokens,
    RunEvent,
    RunStatusResponse,
)
from elspeth.web.execution.websocket_ticket import WebSocketTicketStore
from elspeth.web.sessions.protocol import DamagedRunRecordError, RunEventRecord, RunNotFoundError
from tests.fixtures.auth_sessions import make_session_binding, make_session_claims
from tests.fixtures.identities import wire_test_pipeline_user_authority

# ── Helpers ───────────────────────────────────────────────────────────

_TEST_USER_ID = "ws-test-user"


class FakeWebSocket:
    """Minimal WebSocket double for direct route-handler tests."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.accepted = False
        self.sent_json: list[dict[str, Any]] = []
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.disconnected = asyncio.Event()

    async def receive(self) -> dict[str, str]:
        await self.disconnected.wait()
        return {"type": "websocket.disconnect"}

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent_json.append(data)


@dataclass(slots=True)
class FakeRunRecord:
    id: UUID = field(default_factory=uuid4)
    session_id: UUID = field(default_factory=uuid4)
    state_id: UUID = field(default_factory=uuid4)
    status: str = "running"
    started_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    finished_at: datetime | None = None
    rows_processed: int = 0
    rows_succeeded: int = 0
    rows_failed: int = 0
    rows_routed_success: int = 0
    rows_routed_failure: int = 0
    rows_quarantined: int = 0
    error: str | None = None
    landscape_run_id: str | None = None
    pipeline_yaml: str | None = None


@dataclass(slots=True)
class FakeSettings:
    auth_provider: str = "local"
    data_dir: str = "/tmp/elspeth-test-data"


class FakeAuthProvider:
    def __init__(self, user: UserIdentity | None = None) -> None:
        self.user = user or UserIdentity(user_id=_TEST_USER_ID, username="testuser")
        self.authenticate_tokens: list[str] = []

    async def logout(self, _token: str) -> None:
        raise AssertionError("A progress stream must not revoke sessions")

    async def authenticate(self, token: str) -> UserIdentity:
        self.authenticate_tokens.append(token)
        return self.user

    def authorize_binding(self, user: UserIdentity, binding: SessionBinding) -> None:
        assert user == self.user

    def assert_not_authenticated(self) -> None:
        assert self.authenticate_tokens == []


class FakeExecutionService:
    def __init__(
        self,
        *,
        ownership: bool | Exception = True,
        statuses: list[RunStatusResponse] | None = None,
    ) -> None:
        self.ownership = ownership
        self.statuses = list(statuses or [])
        self.verify_run_ownership_calls: list[tuple[UserIdentity, str]] = []
        self.get_status_calls: list[tuple[UUID, RunAccounting | None, FakeRunRecord]] = []

    async def verify_run_ownership(self, user: UserIdentity, run_id: str) -> bool:
        self.verify_run_ownership_calls.append((user, run_id))
        if isinstance(self.ownership, Exception):
            raise self.ownership
        return self.ownership

    async def get_status(
        self,
        run_id: UUID,
        *,
        accounting: RunAccounting | None = None,
        run_record: FakeRunRecord,
    ) -> RunStatusResponse:
        self.get_status_calls.append((run_id, accounting, run_record))
        if not self.statuses:
            raise AssertionError(f"No fake run status configured for {run_id}")
        return self.statuses.pop(0)


class FakeSessionService:
    def __init__(
        self,
        *,
        run_record: FakeRunRecord | None = None,
        run_events: list[RunEventRecord] | None = None,
    ) -> None:
        self.run_record = run_record or FakeRunRecord()
        self.run_events = list(run_events or [])
        self.get_run_calls: list[UUID] = []
        self.list_run_events_calls: list[UUID] = []

    async def get_run(self, run_id: UUID) -> FakeRunRecord:
        self.get_run_calls.append(run_id)
        return self.run_record

    async def list_run_events(self, run_id: UUID) -> list[RunEventRecord]:
        self.list_run_events_calls.append(run_id)
        return list(self.run_events)


class FakeSubscriberQueue:
    def get(self) -> object:
        return self


class FakeBroadcaster:
    def __init__(self) -> None:
        self.queue = FakeSubscriberQueue()
        self.subscribe_calls: list[str] = []
        self.unsubscribe_calls: list[tuple[str, FakeSubscriberQueue]] = []

    def subscribe(self, run_id: str) -> FakeSubscriberQueue:
        self.subscribe_calls.append(run_id)
        return self.queue

    def unsubscribe(self, run_id: str, queue: FakeSubscriberQueue) -> None:
        self.unsubscribe_calls.append((run_id, queue))


def _websocket_endpoint(app: FastAPI) -> Callable[..., Awaitable[None]]:
    for route in app.routes:
        if isinstance(route, APIWebSocketRoute) and route.path == "/ws/runs/{run_id}":
            return cast(Callable[..., Awaitable[None]], route.endpoint)
    raise AssertionError("WebSocket route not found")


async def _call_websocket(
    app: FastAPI,
    run_id: str,
    *,
    ticket: str | None = None,
    token: str | None = None,
) -> FakeWebSocket:
    websocket = FakeWebSocket(app)
    await _websocket_endpoint(app)(websocket, run_id, ticket=ticket, token=token)
    return websocket


def _issue_ws_ticket(
    app: FastAPI,
    run_id: str,
    *,
    user: UserIdentity | None = None,
) -> str:
    identity = user or UserIdentity(user_id=_TEST_USER_ID, username="testuser")
    ticket = app.state.websocket_ticket_store.issue(run_id=run_id, user=identity, binding=make_session_binding())
    return ticket.ticket


def _create_ws_test_app(
    auth_provider: FakeAuthProvider | None = None,
    execution_service: FakeExecutionService | None = None,
    broadcaster: FakeBroadcaster | None = None,
) -> FastAPI:
    """Create a minimal app with only the WebSocket route wired.

    Unlike the REST test app, WebSocket auth uses query-parameter tokens
    and calls auth_provider.authenticate() directly (no get_current_user
    dependency override).
    """
    from elspeth.web.execution.routes import create_execution_router

    app = FastAPI()
    app.state.auth_provider = auth_provider or FakeAuthProvider()
    app.state.execution_service = execution_service or FakeExecutionService()
    app.state.broadcaster = broadcaster or FakeBroadcaster()
    app.state.session_service = FakeSessionService()
    app.state.settings = FakeSettings()
    wire_test_pipeline_user_authority(app, identity_id=_TEST_USER_ID)
    app.state.composer_stream_auth = ComposerStreamAuthServices(
        provider=app.state.auth_provider,
        decode=make_session_claims,
        identity_authority=app.state.identity_authority,
        sessions=app.state.session_service,
        provider_type="local",
    )
    app.state.websocket_ticket_store = WebSocketTicketStore()
    app.state.run_progress_reader = None

    app.include_router(create_execution_router())
    return app


@pytest.mark.asyncio
async def test_negative_reconnect_cursor_is_rejected() -> None:
    app = _create_ws_test_app()
    run_id = str(uuid4())
    websocket = FakeWebSocket(app)
    await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id), after_sequence=-1)
    assert websocket.close_code == 4004


@pytest.mark.asyncio
async def test_durable_stream_polls_again_without_local_broadcast_and_reauthorizes() -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = str(uuid4())
    reader = RepositoryRunProgressReader(cast(Any, None))
    app.state.run_progress_reader = reader
    app.state.execution_service.statuses = [
        RunStatusResponse(
            run_id=run_id, status="running", started_at=datetime.now(tz=UTC), finished_at=None, error=None, landscape_run_id=None
        )
    ]
    with patch.object(RepositoryRunProgressReader, "read_after", side_effect=[(), None]) as read:
        websocket = await _call_websocket(app, run_id, ticket=_issue_ws_ticket(app, run_id))
    assert read.call_count == 2
    assert websocket.close_code == 4004
    assert app.state.broadcaster.subscribe_calls == []


@pytest.mark.asyncio
async def test_durable_stream_passes_reconnect_cursor_and_advances_each_page() -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = uuid4()
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    event = RunEventRecord(
        id=uuid4(),
        run_id=run_id,
        sequence=4,
        timestamp=datetime.now(tz=UTC),
        event_type="error",
        data={"message": "row failed", "node_id": None, "row_id": None},
    )
    websocket = FakeWebSocket(app)
    with patch.object(RepositoryRunProgressReader, "read_after", side_effect=[(event,), None]) as read:
        await _websocket_endpoint(app)(websocket, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)), after_sequence=3)
    assert [call.kwargs["after_sequence"] for call in read.call_args_list] == [3, 4]
    assert len(websocket.sent_json) == 1
    assert websocket.sent_json[0]["event_sequence"] == 4


@pytest.mark.asyncio
async def test_durable_stream_integrity_failure_closes_1011_and_propagates() -> None:
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = str(uuid4())
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    websocket = FakeWebSocket(app)
    with (
        patch.object(RepositoryRunProgressReader, "read_after", side_effect=AuditIntegrityError("sequence gap")),
        pytest.raises(AuditIntegrityError, match="sequence gap"),
    ):
        await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
    assert websocket.close_code == 1011


@pytest.mark.asyncio
async def test_durable_stream_read_value_error_is_internal_not_invalid_cursor() -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = str(uuid4())
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    websocket = FakeWebSocket(app)
    fault = ValueError("private event read failure")
    with patch.object(RepositoryRunProgressReader, "read_after", side_effect=fault):
        try:
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        except ValueError as exc:
            assert exc is fault
        else:
            pytest.fail(f"Event read fault did not propagate (close code {websocket.close_code})")
    assert websocket.close_code == 1011


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_id", "read_fault"),
    [(str(uuid4()), InvalidRunEventCursorError("cursor exceeds history")), ("invalid-uuid", AssertionError("unexpected read"))],
    ids=["beyond-history", "malformed-run-id"],
)
async def test_durable_stream_invalid_input_retains_client_close(run_id: str, read_fault: Exception) -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    websocket = FakeWebSocket(app)
    with patch.object(RepositoryRunProgressReader, "read_after", side_effect=read_fault):
        await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
    assert websocket.close_code == 4004
    assert websocket.close_reason == "Invalid run event cursor"


@pytest.mark.asyncio
async def test_durable_stream_transient_backend_failure_closes_4503_and_propagates() -> None:
    """A momentary database outage invites the client back; it does not stop it.

    This is also the ordering pin for the two backend arms in
    ``_stream_durable_run_progress``. ``OperationalError`` is a
    ``SQLAlchemyError``, so if the broad arm is ever written above the
    transient one it swallows this case and the close code silently becomes
    1011 — the socket still closes, nothing raises, and only this assertion
    notices.
    """
    from sqlalchemy.exc import OperationalError

    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader
    from elspeth.web.execution.websocket_close import RunStreamCloseCode

    app = _create_ws_test_app()
    run_id = str(uuid4())
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    websocket = FakeWebSocket(app)
    outage = OperationalError("SELECT 1", (), Exception("server closed the connection unexpectedly"))
    with (
        patch.object(RepositoryRunProgressReader, "read_after", side_effect=outage),
        pytest.raises(OperationalError),
    ):
        await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
    assert websocket.close_code == RunStreamCloseCode.BACKEND_UNAVAILABLE


@pytest.mark.asyncio
async def test_durable_stream_permanent_backend_failure_closes_1011_and_propagates() -> None:
    """A defective query fails identically on reconnect, so the client stops.

    The negative half of the pair above: widening
    ``TRANSIENT_BACKEND_FAILURES`` to all of ``SQLAlchemyError`` would send
    this to 4503 and spin the client through the whole backoff ladder against
    a fault no reconnect can clear.
    """
    from sqlalchemy.exc import ProgrammingError

    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader
    from elspeth.web.execution.websocket_close import RunStreamCloseCode

    app = _create_ws_test_app()
    run_id = str(uuid4())
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    websocket = FakeWebSocket(app)
    defect = ProgrammingError("SELECT nope", (), Exception('column "nope" does not exist'))
    with (
        patch.object(RepositoryRunProgressReader, "read_after", side_effect=defect),
        pytest.raises(ProgrammingError),
    ):
        await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
    assert websocket.close_code == RunStreamCloseCode.INTERNAL_ERROR


@pytest.mark.asyncio
async def test_durable_terminal_event_closes_without_local_status_projection() -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = uuid4()
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    event = RunEventRecord(
        id=uuid4(),
        run_id=run_id,
        sequence=1,
        timestamp=datetime.now(tz=UTC),
        event_type="failed",
        data={"status": "failed", "detail": "Owner failed", "node_id": None},
    )
    with patch.object(RepositoryRunProgressReader, "read_after", return_value=(event,)) as read:
        websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))
    assert websocket.close_code == 1000
    assert websocket.sent_json[0]["event_sequence"] == 1
    assert websocket.sent_json[0]["event_type"] == "failed"
    assert read.call_count == 1


@pytest.mark.asyncio
async def test_idle_client_disconnect_joins_durable_database_poller() -> None:
    from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

    app = _create_ws_test_app()
    run_id = str(uuid4())
    app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
    app.state.execution_service.statuses = [
        RunStatusResponse(
            run_id=run_id, status="running", started_at=datetime.now(tz=UTC), finished_at=None, error=None, landscape_run_id=None
        )
    ]
    websocket = FakeWebSocket(app)
    loop = asyncio.get_running_loop()

    def read_and_disconnect(**kwargs: object) -> tuple[RunEventRecord, ...]:
        loop.call_soon_threadsafe(websocket.disconnected.set)
        return ()

    with patch.object(RepositoryRunProgressReader, "read_after", side_effect=read_and_disconnect) as read:
        await asyncio.wait_for(_websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id)), timeout=2)
        await asyncio.sleep(0.3)
        assert read.call_count == 1


def _accounting(
    *,
    source_rows: int = 1,
    succeeded: int = 1,
    failed: int = 0,
    structural: int = 0,
    pending: int = 0,
    closure: Literal["closed", "open", "unknown"] = "closed",
) -> RunAccounting:
    terminal = succeeded + failed + structural
    return RunAccounting(
        source=RunAccountingSource(rows_processed=source_rows, rows_rejected=0, rows_read=source_rows),
        tokens=RunAccountingTokens(
            emitted=terminal + pending,
            terminal=terminal,
            succeeded=succeeded,
            failed=failed,
            structural=structural,
            pending=pending,
            abandoned=0,
        ),
        routing=RunAccountingRouting(routed_success=0, routed_failure=0, quarantined=0, discarded=0),
        integrity=RunAccountingIntegrity(
            closure=closure,
            missing_terminal_outcomes=0,
            duplicate_terminal_outcomes=0,
        ),
    )


def _make_broadcaster() -> FakeBroadcaster:
    """Create a broadcaster fake with subscribe/unsubscribe call records."""
    return FakeBroadcaster()


# ── Auth Close Code Tests (4001 — before accept) ─────────────────────


class TestWebSocketAuth:
    """Close code 4001 on authentication failure."""

    @pytest.mark.asyncio
    async def test_missing_ticket_closes_4001(self) -> None:
        """No ?ticket= query parameter → 4001 before accept."""
        app = _create_ws_test_app()
        websocket = await _call_websocket(app, "some-run-id")
        assert websocket.accepted is False
        assert websocket.close_code == 4001
        assert "Missing" in (websocket.close_reason or "")

    @pytest.mark.asyncio
    async def test_invalid_ticket_closes_4001(self) -> None:
        """Unknown opaque ticket → 4001 without attempting JWT auth."""
        auth = FakeAuthProvider()
        app = _create_ws_test_app(auth_provider=auth)
        websocket = await _call_websocket(app, "some-run-id", ticket="not-a-real-ticket")
        assert websocket.accepted is False
        assert websocket.close_code == 4001
        assert "ticket" in (websocket.close_reason or "").lower()
        auth.assert_not_authenticated()

    @pytest.mark.asyncio
    async def test_legacy_jwt_query_param_is_rejected_before_authentication(self) -> None:
        """Session JWTs must not be accepted in WebSocket query parameters."""
        auth = FakeAuthProvider(UserIdentity(user_id=_TEST_USER_ID, username="testuser"))
        app = _create_ws_test_app(auth_provider=auth)

        websocket = await _call_websocket(app, "some-run-id", token="full-session-jwt")

        assert websocket.accepted is False
        assert websocket.close_code == 4001
        assert "ticket" in (websocket.close_reason or "").lower()
        auth.assert_not_authenticated()

    def test_ticket_store_expires_and_consumes_tickets_once(self) -> None:
        """Opaque tickets are bound, short-lived, and single-use."""
        now = datetime(2026, 6, 22, 12, 0, tzinfo=UTC)
        store = WebSocketTicketStore(ttl_seconds=30)
        user = UserIdentity(user_id=_TEST_USER_ID, username="testuser")
        issued = store.issue(run_id="run-1", user=user, binding=make_session_binding(), now=now)

        assert store.consume(ticket=issued.ticket, run_id="wrong-run", now=now) is None
        assert store.consume(ticket=issued.ticket, run_id="run-1", now=now) is None

        issued = store.issue(run_id="run-1", user=user, binding=make_session_binding(), now=now)
        assert store.consume(ticket=issued.ticket, run_id="run-1", now=now + timedelta(seconds=31)) is None

        issued = store.issue(run_id="run-1", user=user, binding=make_session_binding(), now=now)
        consumed = store.consume(ticket=issued.ticket, run_id="run-1", now=now)
        assert consumed is not None and consumed.user == user and consumed.binding == issued.binding
        assert store.consume(ticket=issued.ticket, run_id="run-1", now=now) is None


# ── IDOR Close Code Tests (4004 — after accept) ─────────────────────


class TestWebSocketIDOR:
    """Close code 4004 on ownership verification failure."""

    @pytest.mark.asyncio
    async def test_wrong_user_closes_4004(self) -> None:
        """Authenticated user does not own the run's session → 4004."""
        user = UserIdentity(user_id=_TEST_USER_ID, username="testuser")
        auth = FakeAuthProvider(user)
        svc = FakeExecutionService(ownership=False)

        broadcaster = _make_broadcaster()
        app = _create_ws_test_app(
            auth_provider=auth,
            execution_service=svc,
            broadcaster=broadcaster,
        )
        ticket = _issue_ws_ticket(app, "some-run-id", user=user)
        websocket = await _call_websocket(app, "some-run-id", ticket=ticket)
        assert websocket.accepted is True
        assert websocket.close_code == 4004
        assert "not found" in (websocket.close_reason or "").lower()

    @pytest.mark.asyncio
    async def test_nonexistent_run_closes_4004(self) -> None:
        """A typed run absence retains the public 4004."""
        user = UserIdentity(user_id=_TEST_USER_ID, username="testuser")
        auth = FakeAuthProvider(user)
        svc = FakeExecutionService(ownership=RunNotFoundError("private run lookup"))

        broadcaster = _make_broadcaster()
        app = _create_ws_test_app(
            auth_provider=auth,
            execution_service=svc,
            broadcaster=broadcaster,
        )
        ticket = _issue_ws_ticket(app, "nonexistent", user=user)
        websocket = await _call_websocket(app, "nonexistent", ticket=ticket)
        assert websocket.accepted is True
        assert websocket.close_code == 4004
        assert websocket.close_reason == "Run not found"

    @pytest.mark.asyncio
    async def test_ownership_read_value_error_closes_1011_and_propagates(self) -> None:
        fault = ValueError("private run hydration failure")
        app = _create_ws_test_app(execution_service=FakeExecutionService(ownership=fault))
        run_id = str(uuid4())
        websocket = FakeWebSocket(app)
        try:
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        except ValueError as exc:
            assert exc is fault
        else:
            pytest.fail(f"Ownership read fault did not propagate (close code {websocket.close_code})")
        assert websocket.close_code == 1011

    @pytest.mark.asyncio
    async def test_dangling_session_fk_closes_1011_not_4004(self) -> None:
        """Existing run with a missing parent session → Tier-1 sessions-DB
        corruption → 1011 internal-error close, NOT a benign 4004.

        Regression: ``RunSessionIntegrityError`` (a plain Exception, NOT a
        ValueError subclass) must not be laundered through the Tier-3
        not-found path into a benign 4004. The handler logs to the operator
        channel and closes 1011, mirroring the seed-snapshot integrity path.
        """
        from elspeth.web.execution.errors import RunSessionIntegrityError

        user = UserIdentity(user_id=_TEST_USER_ID, username="testuser")
        auth = FakeAuthProvider(user)
        svc = FakeExecutionService(ownership=RunSessionIntegrityError(run_id="run-1", session_id="missing-session"))

        broadcaster = _make_broadcaster()
        app = _create_ws_test_app(
            auth_provider=auth,
            execution_service=svc,
            broadcaster=broadcaster,
        )
        ticket = _issue_ws_ticket(app, "run-1", user=user)
        websocket = FakeWebSocket(app)
        with pytest.raises(RunSessionIntegrityError) as caught:
            await _websocket_endpoint(app)(websocket, "run-1", ticket=ticket)
        assert caught.value is svc.ownership
        assert websocket.accepted is True
        assert websocket.close_code == 1011
        assert "not found" not in (websocket.close_reason or "").lower()


class TestWebSocketTimeoutRecovery:
    """Timeout path must probe authoritative status, not send ad-hoc payloads."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("internal_fault", [False, True], ids=["absent", "internal"])
    async def test_seed_read_distinguishes_absence_from_internal_fault(self, internal_fault: bool) -> None:
        run_id = str(uuid4())
        app = _create_ws_test_app()
        websocket = FakeWebSocket(app)
        fault = ValueError("private run hydration failure") if internal_fault else RunNotFoundError("private run lookup")
        with patch.object(FakeSessionService, "get_run", side_effect=fault):
            try:
                await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
            except ValueError as exc:
                assert internal_fault
                assert exc is fault
            else:
                assert not internal_fault, f"Seed read fault did not propagate (close code {websocket.close_code})"
        assert websocket.close_code == (1011 if internal_fault else 4004)
        if not internal_fault:
            assert websocket.close_reason == "Run not found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("phase", ["seed", "idle_recheck"])
    @pytest.mark.parametrize("logger_fails", [False, True])
    async def test_accounting_corruption_escapes_after_internal_error_close(self, phase: str, logger_fails: bool) -> None:
        from elspeth.web.execution import routes

        run_id = str(uuid4())
        app = _create_ws_test_app()
        websocket = FakeWebSocket(app)
        corruption = routes._RunStatusIntegrityError("private accounting evidence")
        initial = routes._LoadedRunStatus(
            response=RunStatusResponse(
                run_id=run_id,
                status="running",
                started_at=datetime.now(tz=UTC),
                finished_at=None,
                error=None,
                landscape_run_id=None,
            ),
            record=FakeRunRecord(),
        )
        outcomes = [corruption] if phase == "seed" else [initial, corruption]
        with (
            patch.object(
                routes,
                "_load_run_status_snapshot_with_accounting",
                new=AsyncMock(spec=routes._load_run_status_snapshot_with_accounting, side_effect=outcomes),
            ),
            patch.object(routes.asyncio, "wait_for", new=AsyncMock(spec=routes.asyncio.wait_for, side_effect=TimeoutError())),
            patch.object(routes.slog, "error", side_effect=OSError("logger unavailable") if logger_fails else None),
            pytest.raises(routes._RunStatusIntegrityError) as caught,
        ):
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        assert caught.value is corruption
        assert websocket.close_code == 1011
        assert websocket.sent_json == []
        assert app.state.broadcaster.unsubscribe_calls == [(run_id, app.state.broadcaster.queue)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("phase", ["seed", "idle_recheck", "durable_poll"])
    async def test_a_run_with_a_damaged_record_ends_the_stream_for_good(self, phase: str) -> None:
        """1011 stops the page's reconnecting. The application's handler for the error cannot answer a socket."""
        from elspeth.web.execution import routes
        from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader

        run_id = str(uuid4())
        app = _create_ws_test_app()
        if phase == "durable_poll":
            app.state.run_progress_reader = RepositoryRunProgressReader(cast(Any, None))
        websocket = FakeWebSocket(app)
        damage = DamagedRunRecordError(run_id, error_type="AuditIntegrityError")
        initial = routes._LoadedRunStatus(
            response=RunStatusResponse(
                run_id=run_id,
                status="running",
                started_at=datetime.now(tz=UTC),
                finished_at=None,
                error=None,
                landscape_run_id=None,
            ),
            record=FakeRunRecord(),
        )
        with (
            patch.object(RepositoryRunProgressReader, "read_after", return_value=()),
            patch.object(
                routes,
                "_load_run_status_snapshot_with_accounting",
                new=AsyncMock(
                    spec=routes._load_run_status_snapshot_with_accounting,
                    side_effect=[initial, damage] if phase == "idle_recheck" else [damage],
                ),
            ),
            patch.object(routes.asyncio, "wait_for", new=AsyncMock(spec=routes.asyncio.wait_for, side_effect=TimeoutError())),
            patch.object(routes.slog, "error") as logged,
        ):
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        assert (websocket.close_code, websocket.close_reason) == (1011, "Run record failed integrity validation")
        assert websocket.sent_json == []
        logged.assert_called_once_with(
            "websocket_run_status_integrity_error", run_id=run_id, phase=phase, exc_class="DamagedRunRecordError"
        )

    @pytest.mark.asyncio
    async def test_run_row_vanishing_after_seed_is_integrity_failure_not_4004(self) -> None:
        """A run row the seed snapshot found cannot legitimately disappear.

        No ELSPETH writer deletes a ``runs`` row: ``decide_and_soft_archive``
        physically deletes only a session with no durable history and
        soft-archives one that has a run, and run admission shares the
        per-session ARCHIVE fence, so the ``runs.session_id`` cascade never
        fires for an existing run. So ``_RunStatusNotFoundError`` on the idle recheck is Tier-1
        referential corruption, not the seed path's client-facing not-found:
        it must take the 1011 integrity path and escape, never a benign 4004.
        """
        from elspeth.web.execution import routes

        run_id = str(uuid4())
        app = _create_ws_test_app()
        websocket = FakeWebSocket(app)
        vanished = routes._RunStatusNotFoundError()
        initial = routes._LoadedRunStatus(
            response=RunStatusResponse(
                run_id=run_id,
                status="running",
                started_at=datetime.now(tz=UTC),
                finished_at=None,
                error=None,
                landscape_run_id=None,
            ),
            record=FakeRunRecord(),
        )
        with (
            patch.object(
                routes,
                "_load_run_status_snapshot_with_accounting",
                new=AsyncMock(spec=routes._load_run_status_snapshot_with_accounting, side_effect=[initial, vanished]),
            ),
            patch.object(routes.asyncio, "wait_for", new=AsyncMock(spec=routes.asyncio.wait_for, side_effect=TimeoutError())),
            patch.object(routes.slog, "error") as logged,
            pytest.raises(routes._RunStatusIntegrityError) as caught,
        ):
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        assert caught.value.__cause__ is vanished
        assert websocket.close_code == 1011
        assert "not found" not in (websocket.close_reason or "").lower()
        assert websocket.sent_json == []
        logged.assert_called_once_with(
            "websocket_run_status_integrity_error",
            run_id=run_id,
            phase="idle_recheck",
            exc_class="_RunStatusIntegrityError",
        )
        assert app.state.broadcaster.unsubscribe_calls == [(run_id, app.state.broadcaster.queue)]

    @pytest.mark.asyncio
    async def test_seed_not_found_still_closes_4004_without_raising(self) -> None:
        """The seed-phase sentinel keeps the client-facing 4004 the judge
        accepted for that arm (web.yaml, ``websocket_run_progress`` R6
        ``fp=406b6b78b3682f23``): no event has been streamed yet, and the
        1011-and-raise reclassification above is scoped to the idle recheck,
        where the seed snapshot has already proven the row existed."""
        from elspeth.web.execution import routes

        run_id = str(uuid4())
        app = _create_ws_test_app()
        websocket = FakeWebSocket(app)
        with (
            patch.object(
                routes,
                "_load_run_status_snapshot_with_accounting",
                new=AsyncMock(spec=routes._load_run_status_snapshot_with_accounting, side_effect=[routes._RunStatusNotFoundError()]),
            ),
            patch.object(routes.slog, "error") as logged,
        ):
            await _websocket_endpoint(app)(websocket, run_id, ticket=_issue_ws_ticket(app, run_id))
        assert websocket.close_code == 4004
        assert websocket.sent_json == []
        logged.assert_not_called()
        assert app.state.broadcaster.unsubscribe_calls == [(run_id, app.state.broadcaster.queue)]

    @staticmethod
    def _make_authed_app(execution_service: FakeExecutionService) -> FastAPI:
        auth = FakeAuthProvider(UserIdentity(user_id=_TEST_USER_ID, username="testuser"))
        broadcaster = _make_broadcaster()
        return _create_ws_test_app(
            auth_provider=auth,
            execution_service=execution_service,
            broadcaster=broadcaster,
        )

    @pytest.mark.asyncio
    async def test_timeout_with_still_running_status_does_not_emit_heartbeat_payload(self) -> None:
        """After an idle timeout, the next payload must still be a real RunEvent."""
        run_id = uuid4()
        svc = FakeExecutionService(
            statuses=[
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=datetime.now(tz=UTC),
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                ),
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=datetime.now(tz=UTC),
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                ),
            ],
        )
        app = self._make_authed_app(svc)
        # elspeth-5069612f3c — exercise the routed split on the streaming
        # progress path so a regression that drops the new wire fields back
        # to the pre-fix two-field shape would fail this assertion. Without
        # this, only terminal events would carry the split and an in-flight
        # silent-zero regression would slip through.
        queued_event = RunEvent(
            run_id=str(run_id),
            timestamp=datetime.now(tz=UTC),
            event_type="progress",
            data=ProgressData(
                source_rows_processed=2,
                tokens_succeeded=0,
                tokens_failed=0,
                tokens_quarantined=0,
                tokens_routed_success=3,
                tokens_routed_failure=1,
            ),
        )

        with patch(
            "elspeth.web.execution.routes.asyncio.wait_for",
            new=AsyncMock(
                spec=asyncio.wait_for,
                side_effect=[TimeoutError(), queued_event, WebSocketDisconnect(code=1000)],
            ),
        ):
            websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))
        payload = websocket.sent_json[0]

        assert payload["event_type"] == "progress"
        assert payload["data"]["source_rows_processed"] == 2
        assert payload["data"]["tokens_routed_success"] == 3
        assert payload["data"]["tokens_routed_failure"] == 1
        assert "type" not in payload

    @pytest.mark.asyncio
    async def test_replays_persisted_run_events_before_waiting_for_live_queue(self) -> None:
        run_id = uuid4()
        svc = FakeExecutionService(
            statuses=[
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=datetime.now(tz=UTC),
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                )
            ],
        )
        app = self._make_authed_app(svc)
        app.state.session_service.run_events = [
            RunEventRecord(
                id=uuid4(),
                run_id=run_id,
                sequence=1,
                timestamp=datetime.now(tz=UTC),
                event_type="error",
                data={"message": "row failed", "node_id": None, "row_id": None},
            )
        ]

        with patch(
            "elspeth.web.execution.routes.asyncio.wait_for",
            new=AsyncMock(spec=asyncio.wait_for, side_effect=WebSocketDisconnect(code=1000)),
        ):
            websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))

        assert websocket.sent_json == [
            {
                "event_sequence": 1,
                "run_id": str(run_id),
                "timestamp": websocket.sent_json[0]["timestamp"],
                "event_type": "error",
                "data": {"message": "row failed", "node_id": None, "row_id": None},
            }
        ]
        assert app.state.session_service.list_run_events_calls == [run_id]

    @pytest.mark.asyncio
    async def test_replay_sends_later_persisted_events_before_closing_on_terminal(self) -> None:
        run_id = uuid4()
        timestamp = datetime.now(tz=UTC)
        svc = FakeExecutionService(
            statuses=[
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=timestamp,
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                )
            ],
        )
        app = self._make_authed_app(svc)
        app.state.session_service.run_events = [
            RunEventRecord(
                id=uuid4(),
                run_id=run_id,
                sequence=1,
                timestamp=timestamp,
                event_type="progress",
                data={
                    "source_rows_processed": 1,
                    "tokens_succeeded": 0,
                    "tokens_failed": 0,
                    "tokens_quarantined": 0,
                    "tokens_routed_success": 0,
                    "tokens_routed_failure": 0,
                },
            ),
            RunEventRecord(
                id=uuid4(),
                run_id=run_id,
                sequence=2,
                timestamp=timestamp,
                event_type="completed",
                data={
                    "status": "completed",
                    "accounting": _accounting().model_dump(mode="json"),
                    "landscape_run_id": "land-1",
                },
            ),
            RunEventRecord(
                id=uuid4(),
                run_id=run_id,
                sequence=3,
                timestamp=timestamp,
                event_type="error",
                data={"message": "late row error", "node_id": None, "row_id": None},
            ),
        ]

        websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))

        assert [payload["event_type"] for payload in websocket.sent_json] == ["progress", "completed", "error"]
        assert websocket.sent_json[1]["data"]["accounting"]["tokens"]["succeeded"] == 1
        assert websocket.close_code == 1000

    @pytest.mark.asyncio
    async def test_reconnect_skips_live_event_already_delivered_by_replay(self) -> None:
        run_id = uuid4()
        timestamp = datetime.now(tz=UTC)
        svc = FakeExecutionService(
            statuses=[
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=timestamp,
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                )
            ],
        )
        app = self._make_authed_app(svc)
        replay_record = RunEventRecord(
            id=uuid4(),
            run_id=run_id,
            sequence=1,
            timestamp=timestamp,
            event_type="error",
            data={"message": "row failed", "node_id": None, "row_id": None},
        )
        app.state.session_service.run_events = [replay_record]
        duplicate_live = RunEvent(
            run_id=str(run_id),
            timestamp=timestamp,
            event_type="error",
            data={"message": "row failed", "node_id": None, "row_id": None},
        ).with_event_sequence(1)
        later_live = RunEvent(
            run_id=str(run_id),
            timestamp=timestamp,
            event_type="progress",
            data=ProgressData(
                source_rows_processed=2,
                tokens_succeeded=0,
                tokens_failed=0,
                tokens_quarantined=0,
                tokens_routed_success=0,
                tokens_routed_failure=0,
            ),
        ).with_event_sequence(2)

        with patch(
            "elspeth.web.execution.routes.asyncio.wait_for",
            new=AsyncMock(
                spec=asyncio.wait_for,
                side_effect=[duplicate_live, later_live, WebSocketDisconnect(code=1000)],
            ),
        ):
            websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))

        assert [payload["event_type"] for payload in websocket.sent_json] == ["error", "progress"]
        assert websocket.sent_json[0]["data"]["message"] == "row failed"
        assert websocket.sent_json[1]["data"]["source_rows_processed"] == 2

    @pytest.mark.asyncio
    async def test_timeout_synthesizes_terminal_event_when_status_turned_completed(self) -> None:
        """Missed terminal broadcasts must be recovered from authoritative status."""
        run_id = uuid4()
        svc = FakeExecutionService(
            statuses=[
                RunStatusResponse(
                    run_id=str(run_id),
                    status="running",
                    started_at=datetime.now(tz=UTC),
                    finished_at=None,
                    error=None,
                    landscape_run_id=None,
                ),
                RunStatusResponse(
                    run_id=str(run_id),
                    status="completed",
                    started_at=datetime.now(tz=UTC),
                    finished_at=datetime.now(tz=UTC),
                    accounting=_accounting(source_rows=1, succeeded=1),
                    error=None,
                    landscape_run_id="land-1",
                ),
            ],
        )
        app = self._make_authed_app(svc)
        with patch(
            "elspeth.web.execution.routes.asyncio.wait_for",
            new=AsyncMock(spec=asyncio.wait_for, side_effect=[TimeoutError()]),
        ):
            websocket = await _call_websocket(app, str(run_id), ticket=_issue_ws_ticket(app, str(run_id)))
        payload = websocket.sent_json[0]
        assert payload["event_type"] == "completed"
        assert payload["data"]["landscape_run_id"] == "land-1"
        assert websocket.close_code == 1000
