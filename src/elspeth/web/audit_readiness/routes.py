"""FastAPI router for the audit-readiness endpoints.

GET /api/sessions/{sid}/audit-readiness         → AuditReadinessSnapshot
GET /api/sessions/{sid}/audit-readiness/explain → AuditReadinessExplain

Both routes are GET-only, return ``Cache-Control: no-store`` (the panel
must reflect the current composition_version on every render), require
authentication, and translate the service's ``LookupError`` /
``record is None`` outcomes into HTTP 404.

The snapshot route uses a dedicated per-user rate-limit bucket because it
runs canonical validation in the process-wide worker pool. The inexpensive
explain route remains unguarded. Neither consumes the composer bucket, which
is sized for LLM-backed calls.

Layer: L3 (application). Imports only L3 peers (sessions, execution
schemas, composer state, auth).
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from elspeth.web.audit_readiness.explain import build_narrative
from elspeth.web.audit_readiness.models import (
    AuditReadinessExplain,
    AuditReadinessSnapshot,
)
from elspeth.web.audit_readiness.service import (
    CompositionStateNotFoundError,
    ReadinessService,
    build_boot_plugin_policy_readiness,
)
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.composer.telemetry_phase8 import record_audit_fetch_failure
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.interpretation_state import UnregisteredStoredDecisionReviewError
from elspeth.web.middleware.rate_limit import (
    WebRateLimiter,
    get_audit_readiness_rate_limiter,
)
from elspeth.web.sessions.converters import state_from_committed_record
from elspeth.web.sessions.http_group_reduction import http_route_template, preserve_http_exception_context, reduce_for_http
from elspeth.web.sessions.ownership import verify_session_ownership
from elspeth.web.sessions.protocol import SessionServiceProtocol
from elspeth.web.sessions.telemetry import _SessionsTelemetry

_NO_STORE = "no-store"


def create_audit_readiness_router() -> APIRouter:
    """Create the audit-readiness router (snapshot + explain endpoints)."""
    router = APIRouter(tags=["audit-readiness"])

    @router.get(
        "/api/sessions/{session_id}/audit-readiness",
        response_model=AuditReadinessSnapshot,
    )
    async def snapshot(
        session_id: UUID,
        request: Request,
        rate_limiter: Annotated[WebRateLimiter, Depends(get_audit_readiness_rate_limiter)],
        user: UserIdentity = Depends(get_current_user),  # noqa: B008
    ) -> JSONResponse:
        """Return the six-row audit-readiness snapshot for ``session_id``."""
        await verify_session_ownership(session_id, user, request)
        await rate_limiter.check(user.user_id)
        service: ReadinessService = request.app.state.readiness_service
        session_service: SessionServiceProtocol = request.app.state.session_service
        lease = await SessionOperationLease.acquire(
            session_service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.BLOB_READ,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=session_service.session_operation_lease_seconds,
        )
        # Phase 8 Sub-task 7f (B3 cohort b2). A 404 from the "no
        # composition state" branch is a not-found signal, not a
        # fetch failure, so it MUST NOT emit
        # composer.audit.fetch_failure_total. Any other exception is
        # a read-path-health signal: emit telemetry, then re-raise
        # so the exception still propagates to FastAPI's default
        # error handling (we deliberately do not swallow into a 200).
        # Telemetry-only signal under the non-decision read exemption in the
        # logging-telemetry-policy skill §The Superset Rule — no companion
        # audit event is required.
        try:
            try:
                result = await service.compute_snapshot(
                    session_id=session_id,
                    user_id=user.user_id,
                    session_operation_context=lease.context,
                )
            except CompositionStateNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except UnregisteredStoredDecisionReviewError:
                # A deliberate answer about the session (earlier release), not
                # a read-path failure: it reaches the app's 409 uncounted.
                raise
            except Exception:
                telemetry: _SessionsTelemetry = request.app.state.sessions_telemetry
                record_audit_fetch_failure(telemetry)
                raise
            return JSONResponse(
                content=result.model_dump(mode="json"),
                headers={"Cache-Control": _NO_STORE},
            )
        finally:
            close_error: BaseExceptionGroup[BaseException] | None = None
            try:
                await lease.close()
            except BaseExceptionGroup as error:
                close_error = error
            if close_error is not None:
                with preserve_http_exception_context(close_error):
                    raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))

    @router.get(
        "/api/sessions/{session_id}/audit-readiness/explain",
        response_model=AuditReadinessExplain,
    )
    async def explain(
        session_id: UUID,
        request: Request,
        user: UserIdentity = Depends(get_current_user),  # noqa: B008
    ) -> JSONResponse:
        """Return the narrative prose form for the Explain detail view.

        Accepted double-read of the composition state record (the
        snapshot route already calls ``get_current_state`` through
        ``ReadinessService``; here we re-read it to build the
        narrative). Tune if profiling shows the cost; the simpler
        contract is worth the second read until then.
        """
        await verify_session_ownership(session_id, user, request)
        session_service: SessionServiceProtocol = request.app.state.session_service
        # Phase 8 Sub-task 7f. Emit on any read-path failure other
        # than the explicit "no composition state" 404 (which is
        # not-found, not fetch-failed). The 404 is raised after the
        # except block so it remains the documented not-found path.
        try:
            record = await session_service.get_current_state(session_id)
        except Exception:
            telemetry: _SessionsTelemetry = request.app.state.sessions_telemetry
            record_audit_fetch_failure(telemetry)
            raise
        if record is None:
            raise HTTPException(
                status_code=404,
                detail="No composition state for this session",
            )
        try:
            state = state_from_committed_record(record)
            result = AuditReadinessExplain(
                session_id=str(session_id),
                composition_version=state.version,
                narrative=build_narrative(
                    state,
                    plugin_policy_readiness=build_boot_plugin_policy_readiness(
                        policy=request.app.state.web_plugin_policy,
                        settings=request.app.state.runtime_web_plugin_config,
                        catalog=request.app.state.catalog_service,
                    ),
                ),
            )
        except Exception:
            # Annotated in the first except above; mypy carries the type
            # across branches even though that branch ended in ``raise``.
            # Re-annotating here would trip mypy's no-redef rule. The
            # runtime binding always happens on this assignment — the
            # first except never reaches this point because it re-raises.
            telemetry = request.app.state.sessions_telemetry
            record_audit_fetch_failure(telemetry)
            raise
        return JSONResponse(
            content=result.model_dump(mode="json"),
            headers={"Cache-Control": _NO_STORE},
        )

    return router
