from __future__ import annotations

import errno
import inspect
import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.secrets import FingerprintKeyMissingError, SecretDecryptionError
from elspeth.web.app import create_app
from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import EarlierReleaseStoredDataError, UnregisteredStoredDecisionReviewError
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.sessions.composer_operation_errors import project_composer_operation_error, request_cancelled_error
from elspeth.web.sessions.protocol import StaleComposeStateError


@pytest.fixture
def parity_app(tmp_path: Path):
    return create_app(
        settings=WebSettings(
            data_dir=tmp_path,
            landscape_url=f"sqlite:///{tmp_path}/audit.db",
            payload_store_path=tmp_path / "payloads",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=60,
            composer_boot_probe_enabled=False,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(AuditIntegrityError("PRIVATE exception marker"), id="audit-integrity"),
        pytest.param(RequiredGenerationUnavailable("PRIVATE generation detail"), id="generation-unavailable"),
        pytest.param(AsyncWorkerAdmissionTimeoutError("PRIVATE admission detail"), id="worker-admission-timeout"),
        pytest.param(HTTPException(status_code=400, detail="No user message to recompose"), id="string-no-user"),
        pytest.param(HTTPException(status_code=404, detail="State not found"), id="string-state-missing"),
        pytest.param(HTTPException(status_code=504, detail="Pipeline commit timed out"), id="string-settlement-timeout"),
        pytest.param(
            HTTPException(
                status_code=422,
                detail={"error_type": "composer_convergence_error", "detail": "Convergence failed", "reason": "max_turns_reached"},
            ),
            id="dict-convergence",
        ),
        pytest.param(
            HTTPException(
                status_code=502, detail={"error_type": "llm_unavailable", "detail": "Provider unavailable", "guidance": "Retry later"}
            ),
            id="dict-provider-guidance",
        ),
        pytest.param(
            HTTPException(status_code=409, detail={"error_type": "recompose_already_completed", "detail": "A reply was already saved"}),
            id="dict-saved-reply",
        ),
        pytest.param(StaleComposeStateError("PRIVATE state"), id="stale-flat"),
        pytest.param(
            UnregisteredStoredDecisionReviewError(component_id="PRIVATE node", user_term="PRIVATE term"), id="earlier-release-review"
        ),
        pytest.param(FingerprintKeyMissingError("PRIVATE key"), id="key-missing"),
        pytest.param(SecretDecryptionError("PRIVATE ciphertext"), id="decryption"),
        pytest.param(HTTPException(status_code=422, detail={"detail": "A structured request error"}), id="dict-without-error-type"),
        pytest.param(OSError(errno.EIO, "PRIVATE exception marker"), id="storage"),
        pytest.param(OperationalError("PRIVATE SQL", {}, RuntimeError("PRIVATE driver")), id="database"),
    ],
)
async def test_projector_matches_real_registered_handler(parity_app, exc) -> None:
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/parity",
            "headers": [],
            "query_string": b"",
            "app": parity_app,
            "state": {"request_id": "parity-request"},
        }
    )
    handler = next(parity_app.exception_handlers[cls] for cls in type(exc).__mro__ if cls in parity_app.exception_handlers)
    response = await handler(request, exc)
    projected = project_composer_operation_error(exc, request_id="parity-request")
    assert projected.http_status == response.status_code
    assert projected.body == json.loads(response.body)
    assert "PRIVATE" not in projected.model_dump_json()


@pytest.mark.asyncio
async def test_earlier_release_review_answers_the_earlier_release_conversation_409(parity_app) -> None:
    # The same code and message the messages route answers for a conversation
    # an earlier release recorded, plus the request id every envelope carries.
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/parity",
            "headers": [],
            "query_string": b"",
            "app": parity_app,
            "state": {"request_id": "parity-request"},
        }
    )
    exc = UnregisteredStoredDecisionReviewError(component_id="node", user_term="term")
    response = await parity_app.exception_handlers[EarlierReleaseStoredDataError](request, exc)
    assert response.status_code == 409
    assert json.loads(response.body) == {
        "detail": {
            "code": "session_conversation_earlier_release",
            "message": "This session was recorded by an earlier release. Start a new session to continue in this release.",
            "request_id": "parity-request",
        }
    }
    projected = project_composer_operation_error(exc, request_id="parity-request")
    assert (projected.http_status, projected.body) == (409, json.loads(response.body))


@pytest.mark.asyncio
async def test_inconsistent_receipt_is_confined_to_the_call(parity_app, test_client) -> None:
    from elspeth.contracts.composer_audit import ComposerToolStatus
    from elspeth.web.composer.audit import finish_success
    from elspeth.web.composer.stored_tool_invocation import StoredToolInvocation
    from tests.helpers.tool_calls import begin_dispatch
    from tests.unit.web.sessions.test_messages_route_tool_outcomes import _get, _seed_compose_turn_with_outcomes, _validation

    test_client.app.add_exception_handler(HTTPException, parity_app.exception_handlers[HTTPException])
    result = {"success": False, "affected_nodes": [], "version": 2, "validation": _validation(valid=False).model_dump()}
    invocation = finish_success(
        begin_dispatch("call_read", "list_transforms", {}, version_before=2, actor="compose_loop"),
        result_payload=result,
        version_after=2,
    )
    envelope = StoredToolInvocation.for_write(
        invocation,
        arguments_canonical=invocation.arguments_canonical,
        authority_arguments_canonical=None,
        result_canonical=invocation.result_canonical,
        error_class=None,
        error_message=None,
    ).to_envelope()
    envelope["invocation"]["status"] = ComposerToolStatus.SUCCESS.value
    seeded = _seed_compose_turn_with_outcomes(test_client, stored_contents={"call_read": result}, read_envelope=envelope)
    response = await _get(test_client, f"/api/sessions/{seeded['session_id']}/messages")
    assert response.status_code == 200
    assert response.headers["X-Elspeth-Tool-Results-Unavailable"] == "1"
    assistant = next(row for row in response.json() if row["role"] == "assistant")
    applied, unavailable, rejected = assistant["tool_calls"]
    assert unavailable["result_unavailable"] is True
    assert "outcome" not in unavailable
    assert applied["outcome"] == "applied"
    assert rejected["outcome"] == "rejected"


@pytest.mark.asyncio
async def test_existing_earlier_release_review_keeps_its_public_409(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.sessions.protocol import CompositionStateData
    from tests.helpers.composer_operations import submit_and_settle
    from tests.helpers.earlier_release_reviews import earlier_release_state_dict
    from tests.helpers.session_fences import fenced_operation_context
    from tests.integration.web.composer.test_freeform_planner_failure_translation import _build_app

    async def unexpected_completion(**_kwargs):
        pytest.fail("An earlier-release decision review must be refused before provider dispatch")

    client, engine, sessions = _build_app(tmp_path, monkeypatch, unexpected_completion)
    async with AsyncClient(transport=ASGITransport(app=client.app), base_url="http://test") as compose_client:
        created = await compose_client.post("/api/sessions", json={"title": "Earlier review"})
        assert created.status_code == 201, created.text
        session_id = UUID(created.json()["id"])
        data = earlier_release_state_dict()
        with fenced_operation_context(engine, session_id) as context:
            head = await sessions.save_composition_state(
                session_id,
                CompositionStateData(
                    sources=data["sources"],
                    nodes=data["nodes"],
                    edges=data["edges"],
                    outputs=data["outputs"],
                    metadata_=data["metadata"],
                ),
                provenance="session_seed",
                session_operation_context=context,
            )
        settled = await submit_and_settle(
            compose_client,
            client.app,
            path=f"/api/sessions/{session_id}/messages",
            body={"content": "Describe my pipeline.", "operation_id": str(uuid4()), "state_id": str(head.id)},
        )
    status, body = settled.error()
    request_id = settled.accepted.headers["X-Request-ID"]

    assert status == 409
    assert body == {
        "detail": {
            "code": "session_conversation_earlier_release",
            "message": "This session was recorded by an earlier release. Start a new session to continue in this release.",
            "request_id": request_id,
        }
    }


def test_integrity_group_outweighs_unknown_defect_and_never_uses_exception_text() -> None:
    group = ExceptionGroup("PRIVATE group", [RuntimeError("PRIVATE unknown"), AuditIntegrityError("PRIVATE audit")])
    projected = project_composer_operation_error(group, request_id="submitted-id")
    assert projected.error_type == "audit_integrity_error"
    assert "PRIVATE" not in projected.model_dump_json()


def test_nonretryable_permission_failure_is_safe_diagnostic() -> None:
    projected = project_composer_operation_error(PermissionError("PRIVATE marker"), request_id="submitted-id")
    assert projected.failure_code == "operation_failed"
    assert projected.diagnostic_id is not None
    assert "PRIVATE" not in projected.model_dump_json()


def test_failure_projection_does_not_log_before_atomic_terminal_audit() -> None:
    with capture_logs() as logs:
        projected = project_composer_operation_error(RuntimeError("PRIVATE failure"), request_id="submitted-id")
    assert projected.failure_code == "operation_failed"
    assert logs == [], "Projection cannot publish a diagnostic breadcrumb before its audit transaction commits"


def test_explicit_canonical_diagnostic_identity_survives_projection_comparison() -> None:
    assert "diagnostic_id" in inspect.signature(project_composer_operation_error).parameters
    canonical_id = "11111111-1111-4111-8111-111111111111"
    first = project_composer_operation_error(RuntimeError("PRIVATE first"), request_id="submitted-id", diagnostic_id=canonical_id)
    second = project_composer_operation_error(PermissionError("PRIVATE second"), request_id="submitted-id", diagnostic_id=canonical_id)
    assert first == second
    assert first.diagnostic_id == first.body["detail"]["diagnostic_id"] == canonical_id


def test_stop_has_reviewed_flat_body() -> None:
    projected = request_cancelled_error(request_id="submitted-id")
    assert projected.http_status == 499
    assert projected.body == {
        "error_type": "request_cancelled",
        "detail": "The composer request was stopped.",
        "request_id": "submitted-id",
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_group_integrity_priority_is_independent_of_leaf_order(reverse: bool) -> None:
    import errno

    from sqlalchemy.exc import OperationalError

    leaves = [
        OperationalError("statement", {}, RuntimeError("private")),
        OSError(errno.ENOSPC, "private"),
        AuditIntegrityError("private"),
        EarlierReleaseStoredDataError(),
        RuntimeError("private"),
    ]
    if reverse:
        leaves.reverse()
    projected = project_composer_operation_error(ExceptionGroup("private", leaves), request_id="owned-request")
    assert projected.error_type == "audit_integrity_error"
    assert projected.http_status == 500
    assert "private" not in projected.model_dump_json()


def test_owned_cancellation_preserves_nominal_integrity_cause() -> None:
    import asyncio

    cancellation = asyncio.CancelledError()
    cancellation.__cause__ = AuditIntegrityError("private")
    projected = project_composer_operation_error(cancellation, request_id="owned-request")
    assert projected.error_type == "audit_integrity_error"
    assert "private" not in projected.model_dump_json()


def test_cancellation_does_not_promote_unknown_cause() -> None:
    import asyncio

    cancellation = asyncio.CancelledError()
    cancellation.__cause__ = RuntimeError("private")
    projected = project_composer_operation_error(cancellation, request_id="owned-request")
    assert projected.failure_code == "operation_failed"
    assert "private" not in projected.model_dump_json()


def test_owned_settlement_cause_preserves_integrity_priority_without_message_matching() -> None:
    from elspeth.contracts.errors import ComposerOwnedSettlementFailure

    marker = ComposerOwnedSettlementFailure()
    marker.__cause__ = AuditIntegrityError("PRIVATE owned audit failure")
    projected = project_composer_operation_error(marker, request_id="submitted-id")
    assert projected.error_type == "audit_integrity_error"
    assert "PRIVATE" not in str(projected.body)


def test_owned_settlement_unknown_cause_remains_safe_generic_failure() -> None:
    from elspeth.contracts.errors import ComposerOwnedSettlementFailure

    marker = ComposerOwnedSettlementFailure()
    marker.__cause__ = RuntimeError("PRIVATE unrelated text")
    projected = project_composer_operation_error(marker, request_id="submitted-id")
    assert projected.failure_code == "operation_failed"
    assert "PRIVATE" not in str(projected.body)


def test_required_recovery_receipt_preserves_operational_storage_projection() -> None:
    from sqlalchemy.exc import OperationalError

    from elspeth.web.sessions.composer_operations import ComposerRequiredRecoveryFailure

    original = OperationalError("PRIVATE SQL", {}, RuntimeError("PRIVATE driver"))
    projected = project_composer_operation_error(ComposerRequiredRecoveryFailure(original), request_id="submitted-id")
    assert projected.http_status == 503
    assert projected.error_type == "database_unavailable"
    assert projected.body == {
        "detail": "Database is currently unavailable. Please retry in a moment.",
        "error_type": "database_unavailable",
        "request_id": "submitted-id",
    }
    assert "PRIVATE" not in projected.model_dump_json()


def test_unowned_sql_wrapper_does_not_promote_operational_cause() -> None:
    from sqlalchemy.exc import OperationalError, SQLAlchemyError

    wrapper = SQLAlchemyError("PRIVATE wrapper")
    wrapper.__cause__ = OperationalError("PRIVATE SQL", {}, RuntimeError("PRIVATE driver"))
    projected = project_composer_operation_error(wrapper, request_id="submitted-id")
    assert projected.http_status == 500
    assert projected.failure_code == "operation_failed"
    assert "PRIVATE" not in projected.model_dump_json()


@pytest.mark.asyncio
async def test_generation_handler_uses_no_sql_diagnostics(parity_app, monkeypatch) -> None:
    import elspeth.web.app as web_app

    def forbidden(*args, **kwargs):
        pytest.fail("operational generation handler performed SQL diagnostics")

    monkeypatch.setattr(web_app, "admit_pool_diagnostics", forbidden)
    monkeypatch.setattr(web_app, "database_sqlstate", forbidden)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/parity",
            "headers": [],
            "query_string": b"",
            "app": parity_app,
            "state": {"request_id": "owned-correlation"},
        }
    )
    response = await parity_app.exception_handlers[RequiredGenerationUnavailable](request, RequiredGenerationUnavailable("PRIVATE"))
    assert response.status_code == 503
    assert json.loads(response.body) == {
        "detail": "Database is currently unavailable. Please retry in a moment.",
        "error_type": "database_unavailable",
        "request_id": "owned-correlation",
    }


@pytest.mark.parametrize("owned_wrapper", ["settlement", "recovery", "cancellation"])
def test_owned_generation_cause_preserves_fixed_projection_and_original_identity(owned_wrapper) -> None:
    import asyncio

    from elspeth.contracts.errors import ComposerOwnedSettlementFailure
    from elspeth.web.sessions.composer_operations import ComposerRequiredRecoveryFailure

    original = RequiredGenerationUnavailable("PRIVATE generation detail")
    if owned_wrapper == "settlement":
        wrapper = ComposerOwnedSettlementFailure()
        wrapper.__cause__ = original
    elif owned_wrapper == "recovery":
        wrapper = ComposerRequiredRecoveryFailure(original)
    else:
        wrapper = asyncio.CancelledError()
        wrapper.__cause__ = original
    projected = project_composer_operation_error(wrapper, request_id="owned")
    assert projected.http_status == 503 and projected.error_type == "database_unavailable"
    assert wrapper.__cause__ is original
    assert "PRIVATE" not in projected.model_dump_json()


@pytest.mark.parametrize("wrapper_type", [RuntimeError, TimeoutError, ValueError])
def test_unowned_generation_cause_is_never_promoted(wrapper_type) -> None:
    original = RequiredGenerationUnavailable("PRIVATE generation detail")
    wrapper = wrapper_type("PRIVATE database shutdown timeout text")
    wrapper.__cause__ = original
    projected = project_composer_operation_error(wrapper, request_id="owned")
    assert projected.http_status == 500 and projected.error_type == "operation_failed"
    assert wrapper.__cause__ is original
    assert "PRIVATE" not in projected.model_dump_json()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("audit", [False, True])
def test_generation_group_priority_is_order_independent_and_retains_original_group(reverse, audit) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    generation = RequiredGenerationUnavailable("PRIVATE")
    leaves = [generation, OSError(errno.ENOSPC, "PRIVATE"), SQLAlchemyError("PRIVATE"), RuntimeError("PRIVATE")]
    if audit:
        leaves.append(AuditIntegrityError("PRIVATE"))
    if reverse:
        leaves.reverse()
    group = ExceptionGroup("PRIVATE", leaves)
    original_leaves = group.exceptions
    projected = project_composer_operation_error(group, request_id="owned")
    assert projected.http_status == (500 if audit else 503)
    assert projected.error_type == ("audit_integrity_error" if audit else "database_unavailable")
    assert group.exceptions is original_leaves and generation in group.exceptions
    assert "PRIVATE" not in projected.model_dump_json()
