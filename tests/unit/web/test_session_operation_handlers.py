"""Fence-loss diagnostics must survive without exposing session existence."""

from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.session_operation_handlers import register_session_operation_exception_handlers
from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error
from tests.helpers import execution_custody

execution_fixture = execution_custody.execution_fixture


def _fence_loss_app(reason: FenceLossReason) -> FastAPI:
    app = FastAPI()
    register_session_operation_exception_handlers(app)

    @app.post("/sessions/{session_id}/blobs")
    async def upload(session_id: str) -> None:
        raise SessionOperationFenceLost(reason)

    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", list(FenceLossReason))
async def test_every_fence_loss_keeps_the_exact_nonleaking_response(reason: FenceLossReason) -> None:
    app = _fence_loss_app(reason)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/sessions/{uuid4()}/blobs")

    assert response.status_code == 404
    assert response.content == b'{"detail":"Session not found"}'
    assert response.json() == {"detail": "Session not found"}
    assert reason.value not in repr(dict(response.headers))


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", list(FenceLossReason))
async def test_fence_loss_records_only_bounded_operator_fields(reason: FenceLossReason) -> None:
    app = _fence_loss_app(reason)
    with capture_logs() as logs:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{uuid4()}/blobs")

    assert response.status_code == 404
    assert logs == [
        {
            "event": "http_session_operation_fence_lost",
            "reason": reason.value,
            "method": "POST",
            "route": "/sessions/{session_id}/blobs",
            "log_level": "warning",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", list(FenceLossReason))
async def test_fence_loss_never_logs_or_returns_request_identity(reason: FenceLossReason) -> None:
    app = _fence_loss_app(reason)
    session_id = str(uuid4())
    user_header = "private-user-identity"
    with capture_logs() as logs:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/sessions/{session_id}/blobs?token=SECRET",
                headers={"X-User": user_header},
            )

    assert response.status_code == 404
    assert logs, "The leak control must exercise an actual diagnostic record"
    for marker in (session_id, "SECRET", user_header):
        assert marker not in repr(logs)
        assert marker not in response.text
        assert marker not in repr(dict(response.headers))


@pytest.mark.asyncio
async def test_fence_loss_without_a_matched_route_does_not_log_the_raw_path() -> None:
    app = FastAPI()
    register_session_operation_exception_handlers(app)
    request = Request({"type": "http", "method": "POST", "path": "/private-id", "headers": []})

    with capture_logs() as logs:
        response = await app.exception_handlers[SessionOperationFenceLost](
            request, SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
        )

    assert response.status_code == 404
    assert logs == [
        {
            "event": "http_session_operation_fence_lost",
            "reason": "lease_expired",
            "method": "POST",
            "route": None,
            "log_level": "warning",
        }
    ]


@pytest.mark.parametrize("reason", list(FenceLossReason))
def test_detached_fence_loss_projection_remains_pure_and_nonleaking(reason: FenceLossReason) -> None:
    with capture_logs() as logs:
        projected = project_composer_operation_error(SessionOperationFenceLost(reason), request_id="private-request-id")

    assert projected.http_status == 404
    assert projected.body == {"detail": "Session not found"}
    assert logs == []


@pytest.mark.asyncio
async def test_a_failing_log_backend_cannot_replace_the_404(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenLogger:
        def warning(self, *args: object, **kwargs: object) -> None:
            raise OSError("log stream closed")

    monkeypatch.setattr("elspeth.web.session_operation_handlers.structlog.get_logger", lambda *a, **k: BrokenLogger())
    app = _fence_loss_app(FenceLossReason.LEASE_EXPIRED)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/sessions/{uuid4()}/blobs")

    assert response.status_code == 404
    assert response.content == b'{"detail":"Session not found"}'


@pytest.mark.asyncio
async def test_a_tier_one_failure_in_the_log_backend_still_escapes(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.errors import AuditIntegrityError

    class IntegrityLogger:
        def warning(self, *args: object, **kwargs: object) -> None:
            raise AuditIntegrityError("integrity failure inside the log backend")

    monkeypatch.setattr("elspeth.web.session_operation_handlers.structlog.get_logger", lambda *a, **k: IntegrityLogger())
    app = _fence_loss_app(FenceLossReason.LEASE_EXPIRED)
    with pytest.raises(AuditIntegrityError):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(f"/sessions/{uuid4()}/blobs")


@pytest.mark.asyncio
async def test_a_conflict_over_a_run_lease_that_ran_out_says_what_this_server_knows_of_that_row(execution_fixture) -> None:
    """The store names the session whose ended run lease is in the way; the answer follows it on every route.

    The run is being recovered, unless this server's last recovery pass had
    to leave that row: then the record is damaged, and saying "try again
    shortly" would not be true.
    """
    import asyncio

    from elspeth.web.coordination.repository import SessionOperationConflictError, SessionOperationRecordDamagedError

    damaged, other = str(uuid4()), str(uuid4())
    app = FastAPI()
    register_session_operation_exception_handlers(app)

    @app.post("/sessions/{session_id}/runs")
    async def start(session_id: str) -> None:
        raise SessionOperationConflictError(session_of_ended_run_lease=session_id)

    @app.post("/runs/{run_id}/cancel")
    async def cancel(run_id: str) -> None:
        # A route that does not name the session: the store's own word for it is what counts.
        raise SessionOperationConflictError(session_of_ended_run_lease=damaged)

    @app.post("/sessions/{session_id}/messages")
    async def turn(session_id: str) -> None:
        raise SessionOperationConflictError

    @app.post("/sessions/{session_id}/fork")
    async def fork(session_id: str) -> None:
        # The record cannot be read at all: every server says so, and no memory is asked.
        raise SessionOperationRecordDamagedError(session_id=session_id, error_type="ValueError")

    async def told(path: str) -> tuple[int, str]:
        response = await client.post(path)
        return response.status_code, response.json()["detail"]

    being_recovered = (409, "The last run in this session was interrupted and is being recovered. Try again shortly.")
    record_damaged = (409, "This session's record is damaged. A new session works; an administrator has to look at the record.")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # The lifespan gives every application its registry.
        registry = execution_fixture.registry(asyncio.get_running_loop())
        app.state.execution_lease_release_registry = registry
        assert await told(f"/sessions/{damaged}/runs") == being_recovered
        assert await told(f"/sessions/{damaged}/messages") == (409, "Session operation is already active")
        assert await told(f"/sessions/{other}/fork") == record_damaged

        # A recovery pass had to leave the row: worth one log line, and no second one while the cause stays.
        assert registry.ended_run_leases_left({damaged: "IntegrityError"}, ()) == {damaged: "IntegrityError"}
        assert registry.ended_run_leases_left({damaged: "IntegrityError"}, ()) == {}
        assert registry.ended_run_leases_left({damaged: "ValueError"}, ()) == {damaged: "ValueError"}
        assert await told(f"/sessions/{damaged}/runs") == record_damaged
        assert await told(f"/runs/{uuid4()}/cancel") == record_damaged
        assert await told(f"/sessions/{other}/runs") == being_recovered
        assert await told(f"/sessions/{damaged}/messages") == (409, "Session operation is already active")

        # A pass that did not have to leave the row, which is still this server's run lease, forgets nothing.
        assert registry.ended_run_leases_left({}, (damaged,)) == {}
        assert await told(f"/sessions/{damaged}/runs") == record_damaged
        assert registry.ended_run_leases_left({damaged: "ValueError"}, ()) == {}

        # A later pass found the row released, or no run lease of this server any more: the session is forgotten.
        assert registry.ended_run_leases_left({}, ()) == {}
        assert await told(f"/sessions/{damaged}/runs") == being_recovered
