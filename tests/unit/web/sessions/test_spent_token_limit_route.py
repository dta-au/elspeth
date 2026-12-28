"""A spent daily token limit refuses a chat message; missing figures alone do not."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from litellm.exceptions import ServiceUnavailableError
from sqlalchemy import insert, select, update

from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.coordination.quota_authority import QuotaExceeded
from elspeth.web.sessions.models import quota_policies_table, sessions_table, token_usage_ledger_table
from tests.helpers.composer_operations import current_head_state_id_sync, message_body
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.test_routes import (
    _install_required_route_prompt_shields,
    _make_app,
    _settled_composer_response,
)
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft


@pytest.mark.parametrize(("reported", "status", "provider_calls"), [(99, 502, 3), (100, 403, 0)])
def test_message_is_refused_only_when_reported_usage_reaches_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reported: int, status: int, provider_calls: int
) -> None:
    calls = 0

    async def unavailable_provider(**_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        raise ServiceUnavailableError(message="unavailable", llm_provider="test", model="test/planner")

    monkeypatch.setattr("litellm.acompletion", unavailable_provider)
    monkeypatch.setattr("elspeth.web.composer.service.LLM_API_RETRY_BASE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **_kwargs: ComposerAvailability(available=True, provider="test", model="test/planner", reason=None),
    )
    app, service = _make_app(tmp_path, quota_enabled=True)
    refusals: list[QuotaExceeded] = []
    service._quota_exceeded_recorder = refusals.append
    _install_required_route_prompt_shields(app, monkeypatch)
    app.state.settings = app.state.settings.model_copy(update={"composer_model": "test/planner", "composer_boot_probe_enabled": False})
    app.state.composer_service = ComposerServiceImpl(
        app.state.catalog_service,
        app.state.settings,
        sessions_service=service,
        session_engine=app.state.session_engine,
        secret_service=app.state.scoped_secret_resolver,
        plugin_snapshot_factory=app.state.plugin_snapshot_factory,
        operator_profile_registry=app.state.operator_profile_registry,
    )
    client = TestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Quota"}).json()["id"])
    asyncio.run(_seed_output_only_draft(app, service, session_id))
    with service._engine.begin() as connection:
        owner = connection.execute(select(sessions_table.c.user_id).where(sessions_table.c.id == str(session_id))).scalar_one()
        connection.execute(update(quota_policies_table).values(tokens_per_day=100))
        for number, prompt_tokens in enumerate((None, reported)):
            connection.execute(
                insert(token_usage_ledger_table).values(
                    entry_id=f"earlier-{number}",
                    identity_id=owner,
                    source="composer",
                    session_id=str(session_id),
                    model="test/planner",
                    prompt_tokens=prompt_tokens,
                    completion_tokens=None,
                    recorded_at=datetime.now(UTC),
                )
            )

    response = _settled_composer_response(
        client,
        app,
        path=f"/api/sessions/{session_id}/messages",
        body=message_body("Hello", state_id=current_head_state_id_sync(client, session_id)),
    )

    assert (response.status_code, calls) == (status, provider_calls), response.text
    if status == 403:
        assert response.json()["detail"]["failure_code"] == "admission_refused"
        assert "quota_exceeded" in response.text
    assert len(refusals) == (1 if status == 403 else 0)
