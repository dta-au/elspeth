"""Transform runtime-preflight execution at run-init.

This module owns the orchestrator's run-init step that drives each transform's
*declared* external-readiness check (``transform.runtime_preflight(ctx)``) and
records each as an audited operation before the source begins loading rows.

**Distinct from ``preflight.py``.** That sibling module is the static,
composer/service-shared pipeline-assembly + route-target validation contract
(no I/O, no audit recording, deliberately primitive so it can be called from
both the composer ``/validate`` endpoint and the execution service). This
module is orchestrator-run-only: it performs live external readiness checks
with full ``track_operation`` audit recording. Same word, different concern —
they intentionally do not share a module.

Pure delegation target for the Orchestrator (same pattern as
graph_wiring.py / run_status.py): it holds no orchestrator state and operates
only on the parameters passed in.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, cast

from elspeth.contracts import errors as contract_errors
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import GracefulShutdownError, OrchestrationInvariantError, PluginRetryableError
from elspeth.contracts.generation import LLMClientError
from elspeth.core.operations import track_operation
from elspeth.engine.admission import AdmissionPermit, admit_work, caller_latch, confirm_user_stop
from elspeth.engine.orchestrator.cleanup import plugin_node_scope
from elspeth.engine.retry import RetryShutdownRequestedError

if TYPE_CHECKING:
    from elspeth.contracts import TransformProtocol
    from elspeth.contracts.plugin_context import PluginContext
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine.retry import RetryManager


def _runtime_preflight_is_retryable(exc: BaseException) -> bool:
    if issubclass(type(exc), PluginRetryableError):
        return cast(PluginRetryableError, exc).retryable
    if issubclass(type(exc), contract_errors.RuntimePreflightFailedError):
        return cast(contract_errors.RuntimePreflightFailedError, exc).retryable
    return False


def runtime_preflight_round_is_retryable(exc: BaseException) -> bool:
    """Only exhaustion of the check's own retryable attempts warrants another round."""
    return isinstance(exc, contract_errors.MaxRetriesExceeded) and _runtime_preflight_is_retryable(exc.last_error)


class _RuntimePreflightRetryMetadata:
    """Collect type-only retry metadata for the runtime preflight operation."""

    def __init__(self) -> None:
        self._attempt_count = 0
        self._retry_errors: list[dict[str, int | str]] = []

    def record_attempt(self) -> None:
        self._attempt_count += 1

    def record_retry(self, attempt: int, error: BaseException) -> None:
        self._retry_errors.append({"attempt": attempt, "error_type": type(error).__name__})

    def output_data(self) -> dict[str, int | list[dict[str, int | str]]]:
        return {
            "attempt_count": self._attempt_count,
            "retry_count": len(self._retry_errors),
            "retry_errors": list(self._retry_errors),
        }


def _invoke_runtime_preflight(permit: AdmissionPermit, transform: TransformProtocol, ctx: PluginContext) -> None:
    permit.consume()
    transform.runtime_preflight(ctx)


def run_transform_runtime_preflights(
    factory: RecorderFactory,
    run_id: str,
    transforms: Sequence[TransformProtocol],
    ctx: PluginContext,
    *,
    retry_manager: RetryManager | None = None,
    resuming: bool = False,
    shutdown_event: threading.Event | None = None,
    check_coordination_latch: Callable[[], None] | None,
) -> None:
    """Run transform-declared external readiness checks before source load."""

    latch = caller_latch(check_coordination_latch)

    def check_admission() -> AdmissionPermit:
        permit = admit_work(shutdown_event, check_coordination_latch=latch)
        if permit is None:
            raise GracefulShutdownError(rows_processed=0, run_id=run_id)
        return permit

    check_admission()
    for transform in transforms:
        if not transform.requires_runtime_preflight:
            continue
        check_admission()
        if transform.node_id is None:
            raise OrchestrationInvariantError(f"Transform {transform.name!r} requires runtime preflight before its node_id was assigned")

        operation_id = None
        try:
            with plugin_node_scope(ctx, transform.node_id):
                retry_metadata = _RuntimePreflightRetryMetadata()
                with track_operation(
                    recorder=factory.execution,
                    run_id=run_id,
                    node_id=transform.node_id,
                    operation_type="runtime_preflight",
                    ctx=ctx,
                    input_data={"transform_plugin": transform.name},
                ) as handle:
                    operation_id = handle.operation.operation_id
                    deferred = None
                    try:
                        # Capture this iteration's transform; retries invoke the
                        # same admission and actual-attempt accounting boundary.
                        def run_runtime_preflight(
                            _transform: TransformProtocol = transform,
                            _metadata: _RuntimePreflightRetryMetadata = retry_metadata,
                        ) -> None:
                            permit = check_admission()
                            _metadata.record_attempt()
                            _invoke_runtime_preflight(permit, _transform, ctx)

                        if retry_manager is None:
                            run_runtime_preflight()
                        else:
                            retry_manager.execute_with_retry(
                                run_runtime_preflight,
                                is_retryable=_runtime_preflight_is_retryable,
                                on_retry=retry_metadata.record_retry,
                                shutdown_event=shutdown_event,
                                check_coordination_latch=latch,
                            )
                    except contract_errors.RuntimePreflightFailedError as error:
                        if not (resuming or ctx.run_mode is RunMode.REPLAY) or (latch is not None and latch.raised(error)):
                            raise
                        if not isinstance(error.cause, LLMClientError) or error.cause.refusal is None:
                            raise
                        # Complete this check so replay selects its refused call, then check the remaining steps.
                        deferred = error.cause.refusal
                    finally:
                        decision = {} if deferred is None else {"deferred_to_rows": deferred}
                        handle.output_data = {**retry_metadata.output_data(), **decision}
        except contract_errors.MaxRetriesExceeded as exc:
            # track_operation can preserve the original error if the closing write failed.
            if resuming and not (latch is not None and latch.raised(exc)):
                recorded = factory.execution.get_operation(operation_id) if operation_id is not None else None
                if recorded is None or recorded.status != "failed":
                    raise contract_errors.AuditIntegrityError("Runtime preflight failure was not recorded") from exc
            raise
        except RetryShutdownRequestedError as exc:
            # Close the audited operation and restore attribution before
            # translating the manager's own stop. Authority refusal takes
            # precedence, just as it does at ordinary admission boundaries.
            confirm_user_stop(latch)
            raise GracefulShutdownError(rows_processed=0, run_id=run_id) from exc
        check_admission()
    check_admission()
