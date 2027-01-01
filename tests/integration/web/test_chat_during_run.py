"""A running pipeline owns the session. Nothing offered as a way out may need that lease."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination import composer_operation_authority, repository
from elspeth.web.coordination.composer_operation_authority import ComposerAsyncOperationAuthority
from elspeth.web.execution_lease_cleanup import ExecutionLeaseSQLSubmission
from elspeth.web.sessions.routes.composer.operations import composer_operation_status_response
from tests.helpers.session_fences import acquire_compose_context
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.unit.web.sessions.test_composer_async_worker import _admit, _BudgetedComposer, _file_app, _worker

ACTIVE = "A run is active in this session. Wait for it to finish or stop it, then try again."
RECOVERING = "The last run in this session was interrupted and is being recovered. Try again shortly."


async def _send(run: _HeldRun, body: dict[str, str]) -> None:
    path = f"/api/sessions/{run.session_id}"
    run.app.state.composer_service = _BudgetedComposer()
    sent = await run.client.post(f"{path}/messages", json=body, headers=run.headers)
    assert sent.status_code == 202, sent.text
    async with asyncio.timeout(30):
        while True:
            result = await run.client.get(f"{path}/operations/{body['operation_id']}", headers=run.headers)
            assert result.status_code == 200, result.text
            if result.json()["status"] not in ("queued", "running"):
                assert result.json()["status"] == "completed", result.text
                await run.until(lambda: not run.app.state.composer_async_worker._jobs)
                return


@pytest.mark.integration
@_bounded
async def test_run_conflicts_stop_and_resend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def approval(run: _HeldRun) -> tuple[int, str]:
        # The read lease must let the request reach the self-approval check even during execution.
        with monkeypatch.context() as governed:
            governed.setattr(run.app.state, "settings", run.settings.model_copy(update={"workflow_governance": "on"}))
            reply = await run.client.post(
                f"/api/sessions/{run.session_id}/approvals", headers=run.headers, json={"approver_identity_id": "testuser"}
            )
            print("POST /approvals", reply.status_code, reply.text)
            return reply.status_code, reply.json()["detail"]["error_type"]

    async def prepare(run: _HeldRun) -> None:
        nonlocal point, blob, state_id, yaml
        sid = UUID(run.session_id)
        service = run.app.state.session_service
        head = await service.get_current_state(sid)
        state_id = str(head.id)
        async with acquire_compose_context(service, sid) as context:
            message = await service.add_message(
                sid,
                "user",
                "Build a pipeline",
                writer_principal="route_user_message",
                composition_state_id=head.id,
                session_operation_context=context,
            )
            point = str(message.id)
        path = f"/api/sessions/{sid}"
        saved = await run.client.post(f"{path}/blobs/inline", headers=run.headers, json={"filename": "notes.txt", "content": "Notes"})
        blob = saved.raise_for_status().json()
        exported = await run.client.get(f"{path}/state/yaml", headers=run.headers)
        yaml = exported.raise_for_status().text
        assert await approval(run) == (409, "approval_author_is_approver")

    point = state_id = yaml = ""
    blob: dict[str, str] = {}
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event", before_start=prepare) as run:
        path = f"/api/sessions/{run.session_id}"
        file = f"/blobs/{blob['id']}"
        proposal = f"/proposals/{uuid4()}"
        body = {"content": "Check this pipeline", "operation_id": str(uuid4()), "state_id": state_id}
        conflicts = {}

        async def check(method: str, suffix: str, **options: Any) -> None:
            url = suffix if suffix.startswith("/api/") else path + suffix
            reply = await run.client.request(method, url, headers=run.headers, **options)
            detail = reply.json().get("detail", reply.json())
            if isinstance(detail, dict) and "detail" in detail:
                detail = detail["detail"]
            print(method, suffix, reply.status_code, detail)
            conflicts[method, suffix] = (reply.status_code, detail)

        await check("POST", "/state/revert", json={"operation_id": str(uuid4()), "state_id": state_id})
        await check("POST", "/blobs", files={"file": ("new.csv", b"colour\nred\n", "text/csv")})
        await check("POST", "/blobs/inline", json={"filename": "new.txt", "content": "Notes"})
        await check("DELETE", file)
        await check(
            "PUT",
            file + "/prompt-text",
            json={
                "content": "New notes",
                "expected_sha256": blob["content_hash"],
                "node_id": "x",
                "field_path": "template",
            },
        )
        await check("POST", "/state/yaml", json={"yaml": yaml})
        await check("GET", "/state/yaml")
        await check("POST", proposal + "/accept")
        await check("POST", proposal + "/reject", json={})
        await check("POST", f"/interpretations/{uuid4()}/resolve", json={"choice": "accepted_as_drafted"})
        await check("POST", "/interpretations/opt_out")
        await check("PATCH", "", json={"title": "New title"})
        await check("POST", "/fork", json={"operation_id": str(uuid4()), "from_message_id": point, "new_message_content": "Go on"})
        await check("POST", "/mark-ready-for-review")
        await check("POST", "/execute")
        await check("POST", f"/execute?state_id={state_id}", json={"execution_key": str(uuid4())})
        await check("POST", f"/api/runs/{run.run_id}/diagnostics/evaluate")
        with monkeypatch.context() as governed:
            governed.setattr(
                run.app.state, "settings", run.settings.model_copy(update={"workflow_governance": "on", "e2e_state_seed_enabled": True})
            )
            await check("POST", "/library/publish", json={"title": "My workflow"})
            await check("POST", "/state/e2e-seed", json={"state": {}})
        await check("DELETE", "")
        assert await approval(run) == (409, "approval_author_is_approver")
        for suffix in (file, file + "/content", file + "/preview", "/audit-readiness", "/shareable-files", "/validate"):
            read = await run.client.request("POST" if suffix == "/validate" else "GET", path + suffix, headers=run.headers)
            print("shareable", suffix, read.status_code, read.text[:100] if read.is_error else "OK")
            assert read.status_code == 200, read.text

        await check("POST", "/messages", json=body)
        retry = {"operation_id": str(uuid4()), "state_id": state_id, "expected_user_message_id": point}
        await check("POST", "/recompose", json=retry)
        lookups = [await run.client.get(f"{path}/operations/{request['operation_id']}", headers=run.headers) for request in (body, retry)]
        print("operation lookup", [lookup.status_code for lookup in lookups])
        messages = await run.app.state.session_service.get_messages(UUID(run.session_id), limit=None)
        stop = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        print("Stop", stop.status_code, stop.text)
        assert stop.status_code in (200, 202)
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: run.app.state.session_service.session_operation_authority.unreleased_holder(UUID(run.session_id)) is None)
        assert run.stored_status() == "cancelled"
        assert conflicts == dict.fromkeys(conflicts, (409, ACTIVE))
        assert [lookup.status_code for lookup in lookups] == [404, 404]
        assert [str(m.id) for m in messages] == [point]
        await _send(run, body)


@pytest.mark.integration
@pytest.mark.parametrize("expired", [False, True])
@_bounded
async def test_message_queues_until_completed_run_releases_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool) -> None:
    async with _run_with_a_held_write(tmp_path, monkeypatch) as run:
        releasing, resume = Event(), Event()
        invoke = ExecutionLeaseSQLSubmission.invoke

        def held_release(submission: ExecutionLeaseSQLSubmission) -> Any:
            if submission is submission.obligation.release_submission:
                releasing.set()
                assert resume.wait(30)
            return invoke(submission)

        monkeypatch.setattr(ExecutionLeaseSQLSubmission, "invoke", held_release)
        worker = run.app.state.composer_async_worker
        run.app.state.composer_service = _BudgetedComposer()
        sid = UUID(run.session_id)
        head = await run.app.state.session_service.get_current_state(sid)
        path = f"/api/sessions/{sid}"
        body = {"content": "Continue", "operation_id": str(uuid4()), "state_id": str(head.id)}
        try:
            run.release.set()
            await run.until(releasing.is_set)
            assert run.stored_status() == "completed"
            with monkeypatch.context() as pause:
                # Drive one real worker attempt while the release is still held.
                paused_claim = create_autospec(worker._claim_once, return_value=0)
                pause.setattr(worker, "_claim_once", paused_claim)
                worker.notify_work()
                await run.until(lambda: paused_claim.await_count > 0)
                if expired:
                    pause.setattr(run.app.state, "settings", run.settings.model_copy(update={"composer_timeout_seconds": 5.0}))
                sent = await run.client.post(f"{path}/messages", json=body, headers=run.headers)
                assert sent.status_code == 202, sent.text
                jobs = worker._authority
                key = {"session_id": sid, "operation_id": body["operation_id"]}
                queued = jobs.get_for_turn(**key)
                assert queued.status == "queued"
                if expired:
                    assert queued.deadline_at - queued.created_at == timedelta(seconds=5)
                    pause.setattr(composer_operation_authority, "database_now", lambda conn: queued.deadline_at + timedelta(seconds=1))
                    await worker.reap_once()
                    assert jobs.get_for_turn(**key).failure_code == "deadline_expired"
                    return
                (claim,) = jobs.claim_next(limit=1)
                await worker._job(claim)
                assert jobs.get_for_turn(**key).status == "queued"
        finally:
            resume.set()
            await run.until(lambda: not run.app.state.execution_service.execution_lease_release_registry._pending)
        await run.until(lambda: jobs.get_for_turn(**key).status == "completed")
        # The same owner may start another run before its new run record exists.
        service = run.app.state.session_service
        leases = service.session_operation_authority
        await run.until(lambda: leases.unreleased_holder(sid) is None)
        starting = leases.acquire(
            session_id=sid,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=30,
        )
        try:
            refused = await run.client.post(f"{path}/messages", json={**body, "operation_id": str(uuid4())}, headers=run.headers)
            assert refused.status_code == 409 and refused.json()["detail"] == ACTIVE
        finally:
            leases.release(starting)


@pytest.mark.integration
@_bounded
async def test_expired_run_without_a_worker_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _run_with_a_held_write(tmp_path, monkeypatch) as run:
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        service = run.app.state.session_service
        sid = UUID(run.session_id)
        authority = service.session_operation_authority
        await run.until(lambda: authority.unreleased_holder(sid) is None)
        # The worker disappeared after acquisition. Let the product write a lease in the past.
        now = repository.sessions_database_now
        with monkeypatch.context() as clock:
            clock.setattr(repository, "sessions_database_now", lambda conn: now(conn) - timedelta(hours=1))
            authority.acquire(
                session_id=sid,
                operation_kind=SessionOperationKind.EXECUTE,
                owner_instance_id=service.session_operation_owner_instance_id,
                lease_seconds=30,
            )
        body = {"content": "Can we continue?", "operation_id": str(uuid4()), "state_id": str((await service.get_current_state(sid)).id)}
        # SQLite can take over directly. There is no recovery wait or refusal.
        assert authority.unreleased_holder(sid) is not None
        await _send(run, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [SessionOperationKind.EXECUTE, SessionOperationKind.COMPOSE, SessionOperationKind.CREATE])
@pytest.mark.parametrize("claimed", [False, True])
async def test_lease_taken_after_admission(tmp_path: Path, kind: SessionOperationKind, claimed: bool) -> None:
    app, service, engine, composer = _file_app(tmp_path)
    owner = service.session_operation_owner_instance_id
    jobs = ComposerAsyncOperationAuthority(engine, owner_instance_id=owner, claim_lease_seconds=30)
    leases = service.session_operation_authority
    try:
        job = await _admit(app, service, jobs, operation_id=str(uuid4()))
        worker = _worker(app, jobs)
        claims = jobs.claim_next(limit=1) if claimed else ()
        holder = leases.acquire(session_id=job.session_id, operation_kind=kind, owner_instance_id=owner, lease_seconds=30)
        try:
            if not claimed:
                claims = jobs.claim_next(limit=1)
            for claim in claims:
                await worker._job(claim)
            seen = jobs.get_for_turn(session_id=job.session_id, operation_id=job.operation_id)
            assert seen is not None and seen.started_at is None
            print(kind, seen.status, seen.result_json)
            assert composer.calls == 0
            assert await service.get_messages(job.session_id, limit=None) == []
            if kind is SessionOperationKind.EXECUTE:
                assert seen.status == "failed"
                error = composer_operation_status_response(seen, db_now=seen.deadline_at, poll_after_ms=1000).error
                assert error is not None and error.http_status == 409
                assert error.error_type == "session_run_active" and error.body["detail"] == ACTIVE
            else:
                assert seen.status == "queued"
        finally:
            leases.release(holder)
        if kind is not SessionOperationKind.EXECUTE:
            await worker.run_until_idle()
            assert composer.calls == 1
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_expired_run_awaiting_owner_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, service, engine, composer = _file_app(tmp_path)
    owner = service.session_operation_owner_instance_id
    jobs = ComposerAsyncOperationAuthority(engine, owner_instance_id=owner, claim_lease_seconds=30)
    leases = service.session_operation_authority
    try:
        job = await _admit(app, service, jobs, operation_id=str(uuid4()))
        now = repository.sessions_database_now
        with monkeypatch.context() as clock:
            clock.setattr(repository, "sessions_database_now", lambda conn: now(conn) - timedelta(hours=1))
            leases.acquire(
                session_id=job.session_id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=owner, lease_seconds=30
            )
        # Model the decision when the run worker has died but the server membership is live.
        monkeypatch.setattr(leases, "_expired_owner_allows_takeover", lambda *args, **kwargs: False)
        (claim,) = jobs.claim_next(limit=1)
        await _worker(app, jobs)._job(claim)
        seen = jobs.get_for_turn(session_id=job.session_id, operation_id=job.operation_id)
        assert seen is not None and seen.status == "failed" and seen.started_at is None
        error = composer_operation_status_response(seen, db_now=seen.deadline_at, poll_after_ms=1000).error
        assert error is not None and error.http_status == 409
        assert error.body["detail"] == RECOVERING
        assert composer.calls == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_run_wins_before_first_scan_even_when_worker_resumes_past_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, service, engine, composer = _file_app(tmp_path)
    owner = service.session_operation_owner_instance_id
    jobs = ComposerAsyncOperationAuthority(engine, owner_instance_id=owner, claim_lease_seconds=30)
    leases = service.session_operation_authority
    try:
        job = await _admit(app, service, jobs, operation_id=str(uuid4()), deadline_seconds=1)
        holder = leases.acquire(
            session_id=job.session_id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=owner, lease_seconds=60
        )
        try:
            monkeypatch.setattr(composer_operation_authority, "database_now", lambda conn: job.deadline_at + timedelta(seconds=1))
            await _worker(app, jobs).reap_once()
            seen = jobs.get_for_turn(session_id=job.session_id, operation_id=job.operation_id)
            assert seen.status == "failed" and seen.result_json is not None and ACTIVE in seen.result_json
            assert composer.calls == 0
        finally:
            leases.release(holder)
    finally:
        engine.dispose()
