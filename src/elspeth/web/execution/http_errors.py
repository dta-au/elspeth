"""Shared HTTP projections for execution admission errors."""

from typing import Literal, TypedDict, assert_never

from fastapi import HTTPException

from elspeth.web.execution.errors import PipelineValidationError
from elspeth.web.execution.fanout_guard import ExecutionFanoutGuardPayload
from elspeth.web.execution.secret_guard import ExecutionSecretApprovalGuardPayload
from elspeth.web.interpretation_state import InterpretationReviewCapacityError, InterpretationReviewIntegrityError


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


def interpretation_review_http_exception(
    exc: InterpretationReviewCapacityError | InterpretationReviewIntegrityError, *, operation: Literal["execute", "publish"]
) -> HTTPException:
    """Name the affected component without exposing internal review evidence."""
    match exc:
        case InterpretationReviewCapacityError():
            status_code = 422
            error_type = "source_data_contract_analysis_limit_exceeded"
            message = "Source data-contract review analysis exceeds the bounded work limit."
        case InterpretationReviewIntegrityError():
            status_code = 409
            error_type = "interpretation_review_drift"
            message = (
                f"The approved {exc.kind.value} review for {exc.component_type} {exc.component_id!r} no longer matches the current pipeline"
            )
            message += ", so the run was not started." if operation == "execute" else "."
        case _:
            assert_never(exc)
    if operation == "publish":
        message += " Nothing was published."
    return HTTPException(
        status_code=status_code,
        detail={
            "error_type": error_type,
            "kind": error_type,
            "detail": message,
            "message": message,
            "component_id": exc.component_id,
            "component_type": exc.component_type,
            "review_kind": exc.kind.value,
        },
    )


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
