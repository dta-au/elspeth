"""The admission a staged proposal would carry, for tests that create the proposal directly."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import NAMESPACE_OID, UUID, uuid5

from pydantic import JsonValue, ValidationError

from elspeth.contracts.composer_admission import AdmissionScope, AdmittedOperation, session_admission_subject
from elspeth.contracts.composer_audit import ComposerToolInvocation
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.call_arguments import RedactedToolArguments
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools._dispatch import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments
from elspeth.web.sessions.converters import state_from_committed_record

_FIRST_STATE = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def staged_display(tool_name: str, arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Use the same manifest projection as the proposal writer."""
    return RedactedToolArguments.of_call(tool_name, arguments, telemetry=NoopRedactionTelemetry()).to_wire()


def staged_admission(
    tool_name: str, arguments: Mapping[str, Any], *, session_id: UUID, state: CompositionState | None = None
) -> AdmittedOperation:
    """Admit one call as its preview would, or a stand-in digest for arguments no preview accepts."""
    state = state if state is not None else _FIRST_STATE
    received = deep_thaw(arguments)
    document: object = received
    if tool_name in _DECLARATIONS_BY_NAME:
        try:
            document = project_admitted_arguments(_DECLARATIONS_BY_NAME[tool_name].binding.model.model_validate(received)).to_dict()
        except ValidationError:
            document = received
    return _operation(tool_name, document, session_id, state)


def _operation(tool_name: str, document: object, session_id: UUID, state: CompositionState) -> AdmittedOperation:
    operation = AdmittedOperation(
        tool_name,
        stable_hash(document),
        AdmissionScope(
            subject_hash=session_admission_subject(str(session_id)),
            version=state.version,
            content_hash=composition_content_hash(state),
            policy_hash=None,
            baseline_hash=None,
        ),
    )
    # A real admission draws its reference at random. Fixtures that build a call's records separately need the same one.
    return replace(operation, reference=str(uuid5(NAMESPACE_OID, operation.digest)))


async def current_staged_admission(service: Any, tool_name: str, arguments: Mapping[str, Any], *, session_id: UUID) -> AdmittedOperation:
    """Admit one call against the session's committed head, or an empty one if the fixture's head is partial."""
    record = await service.get_current_state(session_id)
    try:
        state = state_from_committed_record(record) if record is not None else None
    except AuditIntegrityError:
        state = None
    return staged_admission(tool_name, arguments, session_id=session_id, state=state)


def stand_in_admission(tool_name: str, session_id: UUID | str) -> AdmittedOperation:
    """Name one tool at the first revision, for evidence built without a dispatch. No argument model runs."""
    return _operation(tool_name, {}, UUID(str(session_id)), _FIRST_STATE)


def admitted(invocation: ComposerToolInvocation, session_id: UUID | str = "00000000-0000-0000-0000-000000000000") -> ComposerToolInvocation:
    """Give a hand-built successful invocation the admission a real dispatch would have recorded."""
    version = max(1, invocation.version_before)
    operation = staged_admission(invocation.tool_name, json.loads(invocation.arguments_canonical), session_id=UUID(str(session_id)))
    return replace(
        invocation,
        version_before=version,
        version_after=max(version, invocation.version_after or version),
        admission=replace(operation, scope=replace(operation.scope, version=version)),
    )


def stored_admission(tool_name: str) -> dict[str, JsonValue]:
    """The admission field of a hand-built stored call that completed."""
    return {"admission_reference": stand_in_admission(tool_name, UUID(int=0)).reference}
