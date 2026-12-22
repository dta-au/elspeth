"""Capture the actual admitted tool operation before a handler can have effects."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from pydantic import BaseModel
from rfc8785 import CanonicalizationError, FloatDomainError, IntegerDomainError

from elspeth.contracts.composer_admission import AdmissionScope, AdmittedOperation, require_same_change
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.protocol import ToolArgumentError

if TYPE_CHECKING:
    from elspeth.web.composer.state import CompositionState
    from elspeth.web.composer.tools.admitted_arguments import AdmittedArguments
    from elspeth.web.composer.tools.binding import BoundToolCall
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot


class EarlierVersionOperationError(Exception):
    """The recorded change is intact, but this version reads its stored arguments differently."""


def require_accepted_change(expected: AdmittedOperation, actual: AdmittedOperation) -> None:
    """Refuse an execution that is not the change its proposal recorded.

    A tool that touches only stored files never reads the graph, so its
    execution may start from a later graph state than the proposal did.
    """
    from elspeth.web.composer.tools.discovery import is_blob_store_only_mutation_tool

    require_same_change(expected, actual, state_bound=not is_blob_store_only_mutation_tool(expected.tool_name))


class AdmissionCapture:
    """Single assignment shared by one dispatch, its executor and its finalizer.

    A handler may fail after admission, so returning the operation alongside
    its result would lose the evidence on precisely those paths. A refused
    precondition consumes the attempt without producing an operation.
    """

    __slots__ = ("_admitted_arguments", "_bound", "_expected", "_operation", "_scope", "_snapshot_hash", "_state", "_tool_name")

    def __init__(
        self,
        tool_name: str,
        scope: AdmissionScope,
        snapshot_hash: str | None,
        *,
        expected: AdmittedOperation | None = None,
        state: CompositionState | None = None,
    ) -> None:
        self._tool_name = tool_name
        self._scope = scope
        self._snapshot_hash = snapshot_hash
        self._expected = expected
        # The state ``scope`` was computed from, so that the same object is not hashed again.
        self._state = state
        self._bound = False
        self._operation: AdmittedOperation | None = None
        self._admitted_arguments: AdmittedArguments | None = None

    @property
    def tool_name(self) -> str:
        return self._tool_name

    @property
    def scope(self) -> AdmissionScope:
        return self._scope

    def bind_comparison(self, baseline: CompositionState, kind: str | None) -> None:
        """Bind a lazily resolved comparison before the attempt closes."""
        from elspeth.web.composer.pipeline_proposal import composition_content_hash

        if self._bound or self.tool_name not in {"diff_pipeline", "get_pipeline_state"}:
            raise FrameworkBugError("This tool cannot bind a comparison")
        digest = stable_hash({"kind": kind, "version": baseline.version, "content": composition_content_hash(baseline)})
        if self.scope.baseline_hash is not None and self.scope.baseline_hash != digest:
            raise FrameworkBugError("The tool comparison baseline changed during admission")
        self._scope = replace(self.scope, baseline_hash=digest)

    @classmethod
    def for_call(
        cls,
        tool_name: str,
        state: CompositionState,
        *,
        session_scope: str,
        plugin_snapshot: PluginAvailabilitySnapshot | None,
        baseline: CompositionState | None = None,
        baseline_kind: str | None = None,
        settings_hash: str | None = None,
        expected: AdmittedOperation | None = None,
    ) -> AdmissionCapture:
        """Open one attempt. ``expected`` is the recorded change this attempt must repeat."""
        from elspeth.web.composer.pipeline_proposal import composition_content_hash

        if type(session_scope) is not str or not session_scope.strip():
            raise FrameworkBugError("A tool admission requires its original subject")
        snapshot_hash = plugin_snapshot.snapshot_hash if plugin_snapshot is not None else None
        policy = None
        if snapshot_hash is not None or settings_hash is not None:
            policy = stable_hash({"snapshot": snapshot_hash, "settings": settings_hash})
        scope = AdmissionScope(
            subject_hash=stable_hash({"session_scope": session_scope}),
            version=state.version,
            content_hash=composition_content_hash(state),
            policy_hash=policy,
            baseline_hash=None,
        )
        capture = cls(tool_name, scope, snapshot_hash, expected=expected, state=state)
        if tool_name in {"diff_pipeline", "get_pipeline_state"} and baseline is not None:
            capture.bind_comparison(baseline, baseline_kind)
        return capture

    def for_prepared_arguments(self) -> AdmissionCapture:
        """Open the second half of an admitted call, whose own preparation changed the arguments to apply.

        The call stays recorded as the operation admitted from what the model sent.
        """
        if self._operation is None:
            raise FrameworkBugError("Only an admitted call can apply prepared arguments")
        return AdmissionCapture(self._tool_name, self._scope, self._snapshot_hash, state=self._state)

    @property
    def operation(self) -> AdmittedOperation | None:
        return self._operation

    @property
    def admitted_arguments(self) -> AdmittedArguments | None:
        """Only the in-flight planner needs private values to account for disclosed information."""
        return self._admitted_arguments

    def _claim(self) -> None:
        if self._bound:
            raise FrameworkBugError("A tool attempt has already been bound")
        self._bound = True

    def record(
        self,
        bound: BoundToolCall,
        state: CompositionState,
        snapshot: PluginAvailabilitySnapshot | None,
        *,
        baseline: CompositionState | None = None,
        baseline_kind: str | None = None,
    ) -> None:
        """Capture once, using the very projection the bound handler consumed."""
        from elspeth.web.composer.pipeline_proposal import composition_content_hash

        if (
            self._bound
            or self.tool_name != bound.tool_name
            or self.scope.version != state.version
            or (state is not self._state and self.scope.content_hash != composition_content_hash(state))
            or self._snapshot_hash != (snapshot.snapshot_hash if snapshot is not None else None)
        ):
            raise FrameworkBugError("Tool admission does not match the handler's scope")
        if bound.admitted_arguments is not None and self.tool_name in {"diff_pipeline", "get_pipeline_state"}:
            if self.tool_name == "get_pipeline_state" and bound.admitted_arguments.values["since_start"] is not True:
                if self.scope.baseline_hash is not None:
                    self._scope = replace(self.scope, baseline_hash=None)
            elif baseline is not None:
                self.bind_comparison(baseline, baseline_kind)
        if bound.admitted_arguments is None:
            self.refuse()
        else:
            self._admit(bound.admitted_arguments)

    def refuse(self) -> None:
        """Close an attempt that was refused before its arguments were bound."""
        self._claim()

    @property
    def refused(self) -> bool:
        return self._bound and self._operation is None

    def _admit(self, arguments: AdmittedArguments) -> AdmittedOperation:
        """Build the operation. Every tool and every caller reaches it here."""
        self._claim()
        try:
            arguments_hash = stable_hash(arguments.to_dict())
        except (IntegerDomainError, FloatDomainError) as exc:
            raise self._not_canonical("numbers that JSON can represent exactly", exc) from exc
        except CanonicalizationError as exc:
            raise self._not_canonical("valid UTF-8 text", exc) from exc
        self._operation = AdmittedOperation(self.tool_name, arguments_hash, self.scope)
        self._admitted_arguments = arguments
        if self._expected is not None:
            # The owner verified the stored arguments. A different meaning alone comes from a
            # changed argument model; any other difference is an integrity failure.
            require_accepted_change(self._expected, replace(self._operation, arguments_hash=self._expected.arguments_hash))
            if arguments_hash != self._expected.arguments_hash:
                raise EarlierVersionOperationError
        return self._operation

    def _not_canonical(self, expected: str, error: CanonicalizationError) -> ToolArgumentError:
        return ToolArgumentError(
            argument=f"{self.tool_name} arguments",
            expected=expected,
            actual_type=type(error).__name__,
            code="argument_canonicalization_failed",
        )


def admit_intercepted(admission: AdmissionCapture, model: BaseModel) -> AdmittedOperation:
    """Record the validated input of a tool the registry does not run. The wire census knows this call reads no field."""
    from elspeth.web.composer.intercepted_tools import INTERCEPTED_TOOLS
    from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments

    if admission.tool_name not in INTERCEPTED_TOOLS or type(model) is not INTERCEPTED_TOOLS[admission.tool_name].model:
        raise FrameworkBugError("Intercepted tool admission does not match its handler")
    return admission._admit(project_admitted_arguments(model))
