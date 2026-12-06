"""POST /execute distinguishes review drift, state absence, and internal failures."""

from __future__ import annotations

from unittest.mock import AsyncMock, create_autospec

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretBytes

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.config import WebSettings
from elspeth.web.execution.protocol import ExecutionService, YamlGenerator
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import InterpretationReviewCapacityError, InterpretationReviewIntegrityError
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.unit.web.execution.test_routes import _create_test_app, _execution_service

execution_fixture = execution_custody.execution_fixture

_RAW_INTEGRITY_MESSAGE = f"llm node 'rate' prompt-template review hash drifted (stored {'b' * 64})"


@pytest.mark.asyncio
async def test_execute_maps_review_drift_to_structured_409(execution_fixture: ExecutionTestCustody) -> None:
    exc = InterpretationReviewIntegrityError(
        _RAW_INTEGRITY_MESSAGE,
        component_id="rate",
        component_type="transform",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
    )
    svc = _execution_service()
    svc.execute = AsyncMock(spec=ExecutionService.execute, side_effect=exc)
    app = _create_test_app(execution_service=svc, execution_fixture=execution_fixture)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    assert resp.status_code == 409
    public_detail = (
        "The approved llm_prompt_template review for transform 'rate' no longer matches the current pipeline, so the run was not started."
    )
    assert resp.json()["detail"] == {
        "error_type": "interpretation_review_drift",
        "kind": "interpretation_review_drift",
        "detail": public_detail,
        "message": public_detail,
        "component_id": "rate",
        "component_type": "transform",
        "review_kind": "llm_prompt_template",
    }
    assert "b" * 64 not in resp.text
    assert "hash drifted" not in resp.text


@pytest.mark.asyncio
async def test_source_review_drift_names_the_source_component(execution_fixture: ExecutionTestCustody) -> None:
    exc = InterpretationReviewIntegrityError(
        "invented source review drift: reviewed content hash does not match current source content hash",
        component_id="source:orders",
        component_type="source",
        kind=InterpretationKind.INVENTED_SOURCE,
    )
    svc = _execution_service()
    svc.execute = AsyncMock(spec=ExecutionService.execute, side_effect=exc)
    app = _create_test_app(execution_service=svc, execution_fixture=execution_fixture)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["error_type"] == "interpretation_review_drift"
    assert detail["component_id"] == "source:orders"
    assert detail["component_type"] == "source"
    assert detail["review_kind"] == "invented_source"
    assert "content hash" not in resp.text


def _app_with_real_execution(execution_fixture: ExecutionTestCustody) -> FastAPI:
    svc = _execution_service()
    execute = svc.execute
    app = _create_test_app(execution_service=svc, execution_fixture=execution_fixture)
    app.state.session_service.get_active_run.return_value = None
    real_service = execution_fixture.bind(
        ExecutionServiceImpl.for_trained_operator(
            loop=execution_fixture.loop,
            broadcaster=app.state.broadcaster,
            settings=WebSettings(
                data_dir=execution_fixture.data_dir,
                composer_max_composition_turns=4,
                composer_max_discovery_turns=4,
                composer_context_max_prompt_tokens=200_000,
                composer_timeout_seconds=60,
                composer_rate_limit_per_minute=20,
                shareable_link_signing_key=SecretBytes(b"\x00" * 32),
            ),
            session_service=app.state.session_service,
            yaml_generator=create_autospec(YamlGenerator, instance=True, spec_set=True),
            telemetry=build_sessions_telemetry(),
            execution_lease_release_registry=app.state.execution_lease_release_registry,
            catalog=create_autospec(CatalogService, instance=True, spec_set=True),
        )
    )
    execute.side_effect = real_service.execute
    return app


@pytest.mark.asyncio
async def test_execute_internal_state_read_value_error_returns_500(execution_fixture: ExecutionTestCustody) -> None:
    app = _app_with_real_execution(execution_fixture)
    internal_detail = "Internal state read failed"
    app.state.session_service.get_current_state.side_effect = ValueError(internal_detail)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    app.state.session_service.get_current_state.assert_awaited_once_with(app.state.execute_session_id)
    assert resp.status_code == 500, resp.text
    assert internal_detail not in resp.text


@pytest.mark.asyncio
async def test_execute_without_current_state_returns_fixed_404(execution_fixture: ExecutionTestCustody) -> None:
    app = _app_with_real_execution(execution_fixture)
    app.state.session_service.get_current_state.return_value = None

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    app.state.session_service.get_current_state.assert_awaited_once_with(app.state.execute_session_id)
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "State not found"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "error_type"),
    [
        pytest.param(PromptFileReviewStale(), "prompt_file_review_stale", id="prompt-file-stale"),
        pytest.param(
            InterpretationReviewCapacityError(
                "bounded review refused",
                component_id="source:orders",
                component_type="source",
                kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            ),
            "source_data_contract_analysis_limit_exceeded",
            id="interpretation-review-capacity",
        ),
    ],
)
async def test_execute_keeps_typed_review_refusals_at_422(
    execution_fixture: ExecutionTestCustody, error: ValueError, error_type: str
) -> None:
    svc = _execution_service()
    svc.execute = AsyncMock(spec=ExecutionService.execute, side_effect=error)
    app = _create_test_app(execution_service=svc, execution_fixture=execution_fixture)

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["error_type"] == error_type
