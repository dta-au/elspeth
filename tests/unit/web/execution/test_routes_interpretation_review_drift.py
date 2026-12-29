"""POST /execute distinguishes user-correctable refusals, absence, and internal failures."""

from __future__ import annotations

from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretBytes

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.secrets import AdmittedSecretSite, AdmittedSecretSites
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.config import WebSettings
from elspeth.web.execution import validation as execution_validation
from elspeth.web.execution.envelope import EnvelopeRecoveryReason, ExecutionEnvelopeRefused
from elspeth.web.execution.protocol import ExecutionService, YamlGenerator
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.interpretation_state import InterpretationReviewCapacityError, InterpretationReviewIntegrityError
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.unit.web.execution.test_routes import _composition_state_record, _create_test_app, _execution_service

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


def _app_with_real_execution(execution_fixture: ExecutionTestCustody, *, pipeline_yaml: str | None = None) -> FastAPI:
    svc = _execution_service()
    execute = svc.execute
    app = _create_test_app(execution_service=svc, execution_fixture=execution_fixture)
    app.state.session_service.get_active_run.return_value = None
    yaml_generator = create_autospec(YamlGenerator, instance=True, spec_set=True)
    if pipeline_yaml is not None:
        yaml_generator.generate_yaml.return_value = pipeline_yaml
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
            secret_service=scoped_secret_service_without_secrets(),
            yaml_generator=yaml_generator,
            telemetry=build_sessions_telemetry(),
            execution_lease_release_registry=app.state.execution_lease_release_registry,
            catalog=create_autospec(CatalogService, instance=True, spec_set=True),
        )
    )
    execute.side_effect = real_service.execute
    return app


@pytest.fixture
def _admitted_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate the envelope's last-line check from earlier policy and plugin
    # validation. Execution still freezes the generated YAML and captures it
    # before creating a run.
    preflight = create_autospec(
        execution_validation.validate_pipeline,
        return_value=ValidationResult(
            is_valid=True,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
        ),
    )
    monkeypatch.setattr(execution_validation, "validate_pipeline", preflight)


def _app_with_envelope_options(execution_fixture: ExecutionTestCustody, options: dict[str, str | dict[str, str]]) -> FastAPI:
    pipeline_yaml = yaml.safe_dump({"source": {"plugin": "null", "on_success": "out", "options": options}})
    app = _app_with_real_execution(execution_fixture, pipeline_yaml=pipeline_yaml)
    app.state.session_service.get_current_state.return_value = _composition_state_record(
        session_id=app.state.execute_session_id, state_id=uuid4()
    )
    return app


@pytest.mark.asyncio
@pytest.mark.usefixtures("_admitted_pipeline")
@pytest.mark.parametrize(
    ("option", "value", "reason"),
    [
        pytest.param(
            "api_key",
            "synthetic-credential-sentinel",
            "literal_credential_not_durable",
            id="literal-credential",
        ),
        pytest.param(
            "label",
            "${SYNTHETIC_ENVIRONMENT_SENTINEL}",
            "environment_reference_not_durable",
            id="environment-reference",
        ),
    ],
)
async def test_execute_refuses_non_durable_pipeline_content_without_echo(
    execution_fixture: ExecutionTestCustody, option: str, value: str, reason: str
) -> None:
    app = _app_with_envelope_options(execution_fixture, {option: value})

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/api/sessions/{app.state.execute_session_id}/execute")

    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": {
            "error_type": reason,
            "detail": "The pipeline contains content that cannot be saved for execution.",
        }
    }
    assert value.strip("${}") not in resp.text
    app.state.session_service.create_run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_admitted_pipeline")
async def test_execute_unavailable_envelope_secret_version_stays_500(
    execution_fixture: ExecutionTestCustody, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_name = "SYNTHETIC_MISSING_SECRET"
    app = _app_with_envelope_options(execution_fixture, {"api_key": {"secret_ref": secret_name}})
    # The generated document is fixed by this test, not derived from the state,
    # so the frozen admission is fixed to the one site that document holds.
    # Capture then has to pin a version for it, and none is available.
    from elspeth.web.execution import service as service_module
    from elspeth.web.execution.secret_sites import admit_frozen_secret_sites

    admitted = AdmittedSecretSites((AdmittedSecretSite(("source", "options", "api_key"), secret_name, None, "marker", "authored"),))
    monkeypatch.setattr(service_module, "admit_frozen_secret_sites", create_autospec(admit_frozen_secret_sites, return_value=admitted))
    path = f"/api/sessions/{app.state.execute_session_id}/execute"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(ExecutionEnvelopeRefused) as caught:
            await client.post(path)
    assert caught.value.reason is EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(path)

    assert resp.status_code == 500, resp.text
    assert secret_name not in resp.text
    app.state.session_service.create_run.assert_not_awaited()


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
