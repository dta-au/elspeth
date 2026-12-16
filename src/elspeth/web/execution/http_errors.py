"""Shared HTTP projections for execution admission errors."""

from typing import Literal, TypedDict

from fastapi import HTTPException

from elspeth.web.execution.errors import PipelineValidationError
from elspeth.web.execution.fanout_guard import ExecutionFanoutGuardPayload
from elspeth.web.execution.secret_guard import ExecutionSecretApprovalGuardPayload


class FanoutApprovalDetail(TypedDict):
    error_type: Literal["execution_fanout_ack_required"]
    detail: str
    fanout_guard: ExecutionFanoutGuardPayload


class SecretApprovalDetail(TypedDict):
    error_type: Literal["execution_secret_approval_required"]
    detail: str
    secret_guard: ExecutionSecretApprovalGuardPayload


class ExecutionAcknowledgementRequired(TypedDict):
    detail: FanoutApprovalDetail | SecretApprovalDetail


def pipeline_validation_http_exception(exc: PipelineValidationError) -> HTTPException:
    """Preserve the /validate error shape at every execution HTTP entry."""
    return HTTPException(
        status_code=422,
        detail={
            "error_type": "pipeline_validation_failure",
            "detail": str(exc),
            "kind": "pipeline_validation_failure",
            "errors": [
                {
                    "component_id": err.component_id,
                    "component_type": err.component_type,
                    "message": err.message,
                    "suggestion": err.suggestion,
                    "error_code": err.error_code,
                }
                for err in exc.errors
            ],
        },
    )
