"""Call the Composer executors and audit envelope without the compose loop.

Production always opens an admission for a call and records the operation.
These wrappers open one when a test does not care which operation it was.
A test about admission passes its own capture.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

from pydantic import JsonValue

from elspeth.contracts.composer_admission import AdmittedOperation
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import audit
from elspeth.web.composer.call_arguments import CustodySafeArguments, UndecodedCallText
from elspeth.web.composer.received_arguments import DispatchableArguments, ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools.admitted_arguments import AdmittedArguments
from elspeth.web.composer.tools.sessions import _handle_request_interpretation_review
from tests.helpers.proposal_admission import stand_in_admission
from tests.helpers.source_proof import checked_preview

SESSION_SCOPE = "session:test-tool-call"


def _dispatchable(arguments: Mapping[str, JsonValue] | DispatchableArguments) -> DispatchableArguments:
    return ReceivedToolArguments(arguments) if isinstance(arguments, Mapping) else arguments


async def handle_request_interpretation_review(arguments: Mapping[str, Any], state: CompositionState, **options: Any) -> ToolResult:
    """Call the review handler with arguments that nobody has admitted yet."""
    return await _handle_request_interpretation_review(ReceivedToolArguments(arguments), state, **options)


def execute_tool(
    tool_name: str,
    arguments: Mapping[str, JsonValue] | DispatchableArguments,
    state: CompositionState,
    catalog: PolicyCatalogView,
    *,
    admission: AdmissionCapture | None = None,
    **options: Any,
) -> ToolResult:
    if admission is None:
        admission = AdmissionCapture.for_call(
            tool_name,
            state,
            session_scope=SESSION_SCOPE,
            plugin_snapshot=options["plugin_snapshot"],
            baseline=options.get("baseline"),
            baseline_kind=options.get("baseline_kind"),
        )
    result = _dispatch.execute_tool(tool_name, _dispatchable(arguments), state, catalog, admission=admission, **options)
    return checked_preview(tool_name, result)


def execute_discovery_tool_with_context(
    tool_name: str,
    arguments: Mapping[str, JsonValue] | ReceivedToolArguments,
    state: CompositionState,
    context: ToolContext,
    *,
    admission: AdmissionCapture | None = None,
) -> ToolResult:
    if admission is None:
        admission = open_call(tool_name, state, context)
    result = _dispatch.execute_discovery_tool_with_context(tool_name, _dispatchable(arguments), state, context, admission=admission)
    return checked_preview(tool_name, result)


def open_call(tool_name: str, state: CompositionState, context: ToolContext) -> AdmissionCapture:
    """Open the attempt a tool batch would open for this call."""
    return AdmissionCapture.for_call(tool_name, state, session_scope=SESSION_SCOPE, plugin_snapshot=context.plugin_snapshot)


def admitted_capture(operation: AdmittedOperation) -> AdmissionCapture:
    """An attempt that has already been admitted as ``operation``."""
    capture = AdmissionCapture(operation.tool_name, operation.scope, None)
    capture.refuse()
    capture._operation = operation
    return capture


def begin_dispatch(
    tool_call_id: str,
    tool_name: str,
    arguments: Mapping[str, Any] | CustodySafeArguments | str,
    *,
    version_before: int,
    actor: str,
    **options: Any,
) -> audit.DispatchAudit:
    """Open the audit envelope of a call that a dispatcher has already admitted.

    A mapping stands for a call as the model sent it, and text for a call that
    was never decoded. The commit of a stored proposal passes the closed record.
    """
    if "admission" not in options:
        operation = stand_in_admission(tool_name, UUID(int=0))
        options["admission"] = admitted_capture(replace(operation, scope=replace(operation.scope, version=version_before)))
    if isinstance(arguments, CustodySafeArguments):
        recorded: CustodySafeArguments | UndecodedCallText = arguments
    elif isinstance(arguments, str):
        recorded = UndecodedCallText(arguments)
    else:
        recorded = CustodySafeArguments.of_call(tool_name, arguments)
    return audit.begin_dispatch(tool_call_id, tool_name, recorded, version_before=version_before, actor=actor, **options)


def admit_stand_in(admission: AdmissionCapture) -> None:
    """Admit a call answered by a test's own executor, as the real one does before its handler runs."""
    admission._admit(AdmittedArguments({}, ()))


def answering(*outcomes: ToolResult | Exception) -> Callable[..., ToolResult]:
    """A stand-in executor. Each call takes the next outcome, and the last one repeats.

    A result is returned after the call is admitted. An exception is raised
    before that, as the real executor does for arguments it cannot bind.
    """
    remaining = list(outcomes)

    def execute(*_args: Any, admission: AdmissionCapture, **_kwargs: Any) -> ToolResult:
        outcome = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(outcome, Exception):
            raise outcome
        admit_stand_in(admission)
        return outcome

    return execute
