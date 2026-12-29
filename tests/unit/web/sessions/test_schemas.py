"""Edge-case validation tests for session API schemas."""

from __future__ import annotations

import inspect
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, ValidationError

import elspeth.web.sessions.schemas as schemas
from elspeth.web.execution.schemas import (
    RunAccounting,
    RunAccountingIntegrity,
    RunAccountingRouting,
    RunAccountingSource,
    RunAccountingTokens,
)
from elspeth.web.sessions.schemas import (
    CHAT_MESSAGE_MAX_CHARACTERS,
    ChatMessageResponse,
    CompositionStateResponse,
    CreateSessionRequest,
    ForkSessionRequest,
    ForkSessionResponse,
    MessageWithStateResponse,
    RecomposeRequest,
    RevertStateRequest,
    RunResponse,
    SendMessageRequest,
    SessionResponse,
    ValidationEntryResponse,
)


def _accounting() -> RunAccounting:
    return RunAccounting(
        source=RunAccountingSource(rows_processed=10, rows_rejected=0, rows_read=10),
        tokens=RunAccountingTokens(
            emitted=10,
            terminal=10,
            succeeded=10,
            failed=0,
            structural=0,
            pending=0,
            abandoned=0,
        ),
        routing=RunAccountingRouting(
            routed_success=0,
            routed_failure=0,
            quarantined=0,
            discarded=0,
        ),
        integrity=RunAccountingIntegrity(
            closure="closed",
            missing_terminal_outcomes=0,
            duplicate_terminal_outcomes=0,
        ),
    )


class TestCreateSessionRequest:
    def test_default_title_is_none_for_server_side_minting(self) -> None:
        # No client-side default: the route mints the app-wide
        # "Session — <date>" default when title is omitted
        # (elspeth-ef8c18a6cb — one naming convention, server-side).
        req = CreateSessionRequest()
        assert req.title is None

    def test_custom_title(self) -> None:
        req = CreateSessionRequest(title="My pipeline")
        assert req.title == "My pipeline"

    @pytest.mark.parametrize("title", ["", "   ", "\u200b", "\ufeff"])
    def test_rejects_blank_or_invisible_title(self, title: str) -> None:
        with pytest.raises(ValidationError):
            CreateSessionRequest(title=title)


class TestSendMessageRequest:
    def test_rejects_empty_content(self) -> None:
        with pytest.raises(ValidationError, match="content"):
            SendMessageRequest(content="", operation_id=str(uuid.uuid4()))

    @pytest.mark.parametrize("content", ["   ", "\u200b", "\ufeff"])
    def test_rejects_blank_or_invisible_only_content(self, content: str) -> None:
        with pytest.raises(ValidationError, match="content"):
            SendMessageRequest(content=content, operation_id=str(uuid.uuid4()))

    def test_accepts_nonempty_content(self) -> None:
        request_id = uuid.uuid4()
        req = SendMessageRequest(content="hello", operation_id=str(request_id))
        assert req.content == "hello"
        assert req.operation_id == str(request_id)

    def test_requires_client_request_id(self) -> None:
        """Historical registration now checks required durable operation identity."""
        with pytest.raises(ValidationError, match="operation_id"):
            SendMessageRequest(content="hello")

    def test_rejects_invalid_client_request_id(self) -> None:
        """Historical invalid-ID case now checks the canonical operation field."""
        with pytest.raises(ValidationError, match="operation_id"):
            SendMessageRequest(content="hello", operation_id="not-a-uuid")

    def test_accepts_string_client_request_id_as_uuid(self) -> None:
        """Historical UUID-string case now preserves the canonical string identity."""
        request_id = uuid.uuid4()
        req = SendMessageRequest(content="hello", operation_id=str(request_id))
        assert req.operation_id == str(request_id)

    def test_rejects_invalid_state_id(self) -> None:
        with pytest.raises(ValidationError, match="state_id"):
            SendMessageRequest(content="hello", operation_id=str(uuid.uuid4()), state_id="not-a-uuid")

    def test_accepts_valid_uuid_state_id(self) -> None:
        import uuid

        sid = uuid.uuid4()
        req = SendMessageRequest(content="hello", operation_id=str(uuid.uuid4()), state_id=sid)
        assert req.state_id == sid

    def test_accepts_string_uuid_state_id(self) -> None:
        req = SendMessageRequest(
            content="hello",
            operation_id=str(uuid.uuid4()),
            state_id="550e8400-e29b-41d4-a716-446655440000",
        )
        assert str(req.state_id) == "550e8400-e29b-41d4-a716-446655440000"

    def test_accepts_none_state_id(self) -> None:
        req = SendMessageRequest(content="hello", operation_id=str(uuid.uuid4()), state_id=None)
        assert req.state_id is None

    def test_accepts_content_at_max_length(self) -> None:
        # The limit counts whole characters, whatever their encoded size.
        req = SendMessageRequest(content="\U0001f600" * CHAT_MESSAGE_MAX_CHARACTERS, operation_id=str(uuid.uuid4()))
        assert len(req.content) == CHAT_MESSAGE_MAX_CHARACTERS

    def test_rejects_content_exceeding_max_length(self) -> None:
        with pytest.raises(ValidationError, match="content"):
            SendMessageRequest(content="x" * (CHAT_MESSAGE_MAX_CHARACTERS + 1), operation_id=str(uuid.uuid4()))


class TestRecomposeRequest:
    def test_requires_expected_user_message_id(self) -> None:
        with pytest.raises(ValidationError, match="expected_user_message_id"):
            RecomposeRequest(operation_id=str(uuid.uuid4()))

    def test_accepts_expected_user_message_uuid(self) -> None:
        message_id = uuid.uuid4()
        assert RecomposeRequest(operation_id=str(uuid.uuid4()), expected_user_message_id=message_id).expected_user_message_id == message_id

    def test_rejects_invalid_expected_user_message_id(self) -> None:
        with pytest.raises(ValidationError, match="expected_user_message_id"):
            RecomposeRequest(operation_id=str(uuid.uuid4()), expected_user_message_id="not-a-uuid")


class TestForkSessionRequest:
    def test_an_edited_message_has_the_limit_of_a_message(self) -> None:
        fields = {"operation_id": str(uuid.uuid4()), "from_message_id": str(uuid.uuid4())}
        at_limit = "x" * CHAT_MESSAGE_MAX_CHARACTERS
        assert ForkSessionRequest(**fields, new_message_content=at_limit).new_message_content == at_limit
        with pytest.raises(ValidationError, match="new_message_content"):
            ForkSessionRequest(**fields, new_message_content=at_limit + "x")

    def test_rejects_invalid_uuid(self) -> None:
        with pytest.raises(ValidationError):
            ForkSessionRequest(operation_id=str(uuid.uuid4()), from_message_id="not-a-uuid", new_message_content="fork")

    @pytest.mark.parametrize("content", ["", "   ", "\u200b", "\ufeff"])
    def test_rejects_blank_or_invisible_new_message_content(self, content: str) -> None:
        with pytest.raises(ValidationError):
            ForkSessionRequest(
                operation_id=str(uuid.uuid4()),
                from_message_id="550e8400-e29b-41d4-a716-446655440000",
                new_message_content=content,
            )

    def test_requires_operation_id(self) -> None:
        with pytest.raises(ValidationError, match="operation_id"):
            ForkSessionRequest(from_message_id=uuid.uuid4(), new_message_content="fork")

    def test_accepts_strict_current_shape(self) -> None:
        import uuid

        operation_id = str(uuid.uuid4())
        req = ForkSessionRequest(
            operation_id=operation_id,
            from_message_id=uuid.uuid4(),
            new_message_content="fork",
        )
        assert req.operation_id == operation_id
        assert req.new_message_content == "fork"
        assert type(req).model_config.get("strict") is True
        assert type(req).model_config.get("extra") == "forbid"


class TestRevertStateRequest:
    def test_rejects_invalid_uuid(self) -> None:
        with pytest.raises(ValidationError):
            RevertStateRequest(operation_id=str(uuid.uuid4()), state_id="not-a-uuid")


class TestSessionRequestExtraFieldsRejected:
    @pytest.mark.parametrize(
        ("model_cls", "payload"),
        [
            (CreateSessionRequest, {"title": "Chat", "legacy": "x"}),
            (
                SendMessageRequest,
                {
                    "content": "hello",
                    "operation_id": "00000000-0000-4000-8000-000000000001",
                    "stateId": "550e8400-e29b-41d4-a716-446655440000",
                },
            ),
            (
                ForkSessionRequest,
                {
                    "operation_id": "00000000-0000-4000-8000-000000000001",
                    "from_message_id": "550e8400-e29b-41d4-a716-446655440000",
                    "new_message_content": "fork",
                    "extra": True,
                },
            ),
            (
                RevertStateRequest,
                {
                    "operation_id": "00000000-0000-4000-8000-000000000001",
                    "state_id": "550e8400-e29b-41d4-a716-446655440000",
                    "extra": "x",
                },
            ),
        ],
    )
    def test_request_model_rejects_unknown_keys(self, model_cls: type[object], payload: dict[str, object]) -> None:
        with pytest.raises(ValidationError, match="extra"):
            model_cls.model_validate(payload)


class TestRunResponse:
    def test_rejects_invalid_status(self) -> None:
        from datetime import UTC, datetime

        with pytest.raises(ValidationError, match="status"):
            RunResponse(
                id="run-1",
                session_id="sess-1",
                status="invalid_status",
                accounting=None,
                started_at=datetime.now(UTC),
                composition_version=1,
            )

    def test_accepts_valid_status(self) -> None:
        from datetime import UTC, datetime

        resp = RunResponse(
            id="run-1",
            session_id="sess-1",
            status="completed",
            accounting=_accounting(),
            started_at=datetime.now(UTC),
            composition_version=1,
        )
        assert resp.status == "completed"
        assert resp.accounting is not None
        assert resp.accounting.tokens.succeeded == 10


def _valid_session_response_kwargs() -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "id": "sess-1",
        "user_id": "user-1",
        "title": "Session",
        "created_at": now,
        "updated_at": now,
    }


def _valid_chat_message_kwargs() -> dict[str, object]:
    return {
        "id": "msg-1",
        "session_id": "sess-1",
        "role": "user",
        "content": "hello",
        "segments": [{"kind": "text", "content": "hello"}],
        "tool_calls": None,
        "created_at": datetime.now(UTC),
    }


def _valid_composition_state_kwargs() -> dict[str, object]:
    return {
        "declared_order": {"sources": [], "branches": {}},
        "id": "state-1",
        "session_id": "sess-1",
        "version": 1,
        "sources": None,
        "nodes": None,
        "edges": None,
        "outputs": None,
        "metadata": None,
        "is_valid": True,
        "validation_errors": None,
        "validation_warnings": None,
        "validation_suggestions": None,
        "derived_from_state_id": None,
        "created_at": datetime.now(UTC),
    }


def _valid_run_response_kwargs() -> dict[str, object]:
    return {
        "id": "run-1",
        "session_id": "sess-1",
        "status": "completed",
        "accounting": _accounting(),
        "started_at": datetime.now(UTC),
        "composition_version": 1,
    }


# ── Tier 1 strictness regression tests ───────────────────────────────
#
# Session response models serialize system-owned data (Tier 1).  Silent
# coercion or dropped extras on the way out would let a backend bug
# (wrong type emitted by the service layer, or a stale field lingering
# from a refactor) flow into the audit-visible API surface without
# complaint.  Mirror the execution/schemas.py strictness contract.


class TestSessionStrictCoercionRejected:
    """String-to-int, string-to-bool, and string-to-datetime coercion must crash."""

    def test_session_response_rejects_iso_string_datetime(self) -> None:
        kwargs = _valid_session_response_kwargs()
        kwargs["created_at"] = "2026-04-15T10:00:00+00:00"
        with pytest.raises(ValidationError):
            SessionResponse(**kwargs)  # type: ignore[arg-type]

    def test_chat_message_response_rejects_iso_string_datetime(self) -> None:
        kwargs = _valid_chat_message_kwargs()
        kwargs["created_at"] = "2026-04-15T10:00:00+00:00"
        with pytest.raises(ValidationError):
            ChatMessageResponse(**kwargs)  # type: ignore[arg-type]

    def test_chat_message_response_accepts_tool_call_array(self) -> None:
        kwargs = _valid_chat_message_kwargs()
        kwargs["tool_calls"] = [
            {
                "id": "call-1",
                "type": "function",
                "function": {
                    "name": "set_source",
                    "arguments": '{"type":"csv"}',
                },
                "strict_sent": None,
                "wire_conformant": None,
            }
        ]
        resp = ChatMessageResponse(**kwargs)  # type: ignore[arg-type]
        assert resp.tool_calls is not None
        assert resp.tool_calls[0]["id"] == "call-1"

    def test_chat_message_response_rejects_non_array_tool_calls(self) -> None:
        kwargs = _valid_chat_message_kwargs()
        kwargs["tool_calls"] = {"name": "set_source"}
        with pytest.raises(ValidationError):
            ChatMessageResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_string_int_version(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["version"] = "1"
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_string_bool_is_valid(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["is_valid"] = "true"
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_non_mapping_sources(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["sources"] = "csv"
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_non_mapping_node_entry(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["nodes"] = ["node-1"]
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_nested_non_json_source_value(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["sources"] = {"source": {"type": "csv", "bad": object()}}
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_nested_non_json_metadata_value(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["metadata"] = {"name": "demo", "bad": object()}
        with pytest.raises(ValidationError):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_run_response_rejects_string_int_accounting(self) -> None:
        kwargs = _valid_run_response_kwargs()
        kwargs["accounting"] = {
            "sources": {"primary": {"rows_processed": "10"}},
            "tokens": {
                "emitted": 10,
                "terminal": 10,
                "succeeded": 10,
                "failed": 0,
                "structural": 0,
                "pending": 0,
            },
            "routing": {
                "routed_success": 0,
                "routed_failure": 0,
                "quarantined": 0,
                "discarded": 0,
            },
            "integrity": {
                "closure": "closed",
                "missing_terminal_outcomes": 0,
                "duplicate_terminal_outcomes": 0,
            },
        }
        with pytest.raises(ValidationError):
            RunResponse(**kwargs)  # type: ignore[arg-type]

    def test_run_response_rejects_iso_string_started_at(self) -> None:
        kwargs = _valid_run_response_kwargs()
        kwargs["started_at"] = "2026-04-15T10:00:00+00:00"
        with pytest.raises(ValidationError):
            RunResponse(**kwargs)  # type: ignore[arg-type]

    def test_validation_entry_response_rejects_int_as_str(self) -> None:
        with pytest.raises(ValidationError):
            ValidationEntryResponse(component=42, message="m", severity="warning")  # type: ignore[arg-type]

    def test_validation_entry_response_preserves_public_error_code(self) -> None:
        response = ValidationEntryResponse(
            component="node:shield",
            message="The operator profile is unavailable.",
            severity="high",
            error_code="profile_unavailable",
        )

        assert response.model_dump()["error_code"] == "profile_unavailable"


class TestSessionExtraFieldsRejected:
    """Extra fields must raise, not be silently dropped."""

    def test_session_response_rejects_extra(self) -> None:
        kwargs = _valid_session_response_kwargs()
        kwargs["extra_field"] = "nope"
        with pytest.raises(ValidationError, match="extra"):
            SessionResponse(**kwargs)  # type: ignore[arg-type]

    def test_chat_message_response_rejects_extra(self) -> None:
        kwargs = _valid_chat_message_kwargs()
        kwargs["model_version"] = "gpt-5"
        with pytest.raises(ValidationError, match="extra"):
            ChatMessageResponse(**kwargs)  # type: ignore[arg-type]

    def test_composition_state_response_rejects_extra(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["hash"] = "deadbeef"
        with pytest.raises(ValidationError, match="extra"):
            CompositionStateResponse(**kwargs)  # type: ignore[arg-type]

    def test_run_response_rejects_extra(self) -> None:
        kwargs = _valid_run_response_kwargs()
        kwargs["duration_ms"] = 1234
        with pytest.raises(ValidationError, match="extra"):
            RunResponse(**kwargs)  # type: ignore[arg-type]

    def test_validation_entry_response_rejects_extra(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            ValidationEntryResponse(component="c", message="m", severity="warning", code="X1")  # type: ignore[call-arg]

    def test_message_with_state_response_rejects_extra(self) -> None:
        msg = ChatMessageResponse(**_valid_chat_message_kwargs())  # type: ignore[arg-type]
        with pytest.raises(ValidationError, match="extra"):
            MessageWithStateResponse(message=msg, state=None, usage_tokens=100)  # type: ignore[call-arg]

    def test_fork_session_response_rejects_extra(self) -> None:
        with pytest.raises(ValidationError, match="extra"):
            ForkSessionResponse(session_id=uuid.uuid4(), note="x")  # type: ignore[call-arg]


def test_fork_response_is_strict_locator_only() -> None:
    session_id = uuid.uuid4()

    response = ForkSessionResponse(session_id=session_id)

    assert response.model_dump(mode="python") == {"session_id": session_id}
    with pytest.raises(ValidationError, match="session"):
        ForkSessionResponse.model_validate(
            {
                "session_id": session_id,
                "session": _valid_session_response_kwargs(),
            }
        )


class TestSessionResponseHappyPath:
    """The strictness contract must still allow the production construction paths."""

    def test_session_response_constructs_from_records(self) -> None:
        kwargs = _valid_session_response_kwargs()
        kwargs["forked_from_session_id"] = "sess-parent"
        kwargs["forked_from_message_id"] = "msg-parent"
        resp = SessionResponse(**kwargs)  # type: ignore[arg-type]
        assert resp.forked_from_session_id == "sess-parent"

    def test_composition_state_response_with_populated_containers(self) -> None:
        kwargs = _valid_composition_state_kwargs()
        kwargs["sources"] = {"orders": {"kind": "csv"}, "refunds": {"kind": "json"}}
        kwargs["declared_order"] = {"sources": ["orders", "refunds"], "branches": {}}
        kwargs["nodes"] = [{"id": "n1"}]
        kwargs["validation_errors"] = [{"message": "boom", "error_code": None, "component": None}]
        kwargs["validation_warnings"] = [
            ValidationEntryResponse(component="c", message="m", severity="warning"),
        ]
        resp = CompositionStateResponse(**kwargs)  # type: ignore[arg-type]
        assert resp.sources == {"orders": {"kind": "csv"}, "refunds": {"kind": "json"}}
        assert resp.validation_errors is not None
        assert resp.validation_errors[0].model_dump() == {"message": "boom", "error_code": None, "component": None}
        assert resp.validation_warnings is not None
        assert resp.validation_warnings[0].component == "c"


class TestResponseStrictnessTripwire:
    """Every response model is strict and closed; no model admits extras.

    elspeth-d03d706141 reported five interpretation response models that
    had drifted off the strict base. The property is re-derived from the
    module here so it cannot regress silently again: the inventory comes
    from the live module namespace, never from a hand-kept list.
    """

    @staticmethod
    def _module_models() -> dict[str, type[BaseModel]]:
        return {
            name: cls
            for name, cls in vars(schemas).items()
            if inspect.isclass(cls) and issubclass(cls, BaseModel) and cls.__module__ == schemas.__name__
        }

    def test_every_response_model_is_strict_and_closed(self) -> None:
        responses = {name: cls for name, cls in self._module_models().items() if name.endswith("Response")}
        assert responses, "positive control: the module defines response models"
        off_base = sorted(name for name, cls in responses.items() if not issubclass(cls, schemas._StrictResponse))
        assert off_base == []
        lax = sorted(
            name
            for name, cls in responses.items()
            if cls.model_config.get("strict") is not True or cls.model_config.get("extra") != "forbid"
        )
        assert lax == []

    def test_no_model_admits_extra_keys(self) -> None:
        models = self._module_models()
        assert models, "positive control: the module defines models"
        open_models = sorted(name for name, cls in models.items() if cls.model_config.get("extra") != "forbid")
        assert open_models == []

    @pytest.mark.parametrize(
        "name",
        [
            "InterpretationEventResponse",
            "InterpretationResolveResponse",
            "InterpretationOptOutResponse",
            "ListInterpretationEventsResponse",
            "OptOutSummaryResponse",
        ],
    )
    def test_interpretation_responses_reject_coercion_and_extras(self, name: str) -> None:
        cls = self._module_models()[name]
        assert issubclass(cls, schemas._StrictResponse)
        with pytest.raises(ValidationError):
            cls.model_validate({"__never_a_field__": 1})


@pytest.mark.parametrize("model", [SendMessageRequest, RecomposeRequest])
def test_composer_request_rejects_obsolete_client_request_id(model: type[BaseModel]) -> None:
    payload = {"operation_id": str(uuid.uuid4()), "client_request_id": str(uuid.uuid4())}
    if model is SendMessageRequest:
        payload["content"] = "hello"
    else:
        payload["expected_user_message_id"] = str(uuid.uuid4())
    with pytest.raises(ValidationError, match="client_request_id"):
        model.model_validate(payload)


def test_recompose_requires_durable_operation_id() -> None:
    with pytest.raises(ValidationError, match="operation_id"):
        RecomposeRequest(expected_user_message_id=uuid.uuid4())
