"""Advisor checkpoint events are audit rows first, telemetry second.

elspeth-fa18d54eef was diagnosed from two structlog events —
``composer.advisor_checkpoint_pass`` and
``composer.advisor_terminal_publication`` — which made the journal the only
record of which advisor verdicts a turn saw and which branch published its
fixed copy. The logging policy reserves logs for last resort: anything an
auditor would cite belongs in the audit trail first, synchronously, with
telemetry as the real-time mirror. ``web/composer/advisor_audit.py`` is that
seam; these tests pin its ordering, its refusals, and the row shape.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock

import pytest
from opentelemetry.metrics import Counter
from structlog.typing import FilteringBoundLogger

from elspeth.contracts.composer_messages import AssistantMessage
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.literal_values import literal_values
from elspeth.web.composer import advisor_audit
from elspeth.web.composer.advisor_audit import (
    ADVISOR_CHECKPOINT_PASS_AUDIT_KIND,
    ADVISOR_TERMINAL_PUBLICATION_AUDIT_KIND,
    AdvisorCheckpointPassRecord,
    AdvisorTerminalBlockReason,
    AdvisorTerminalPublication,
    advisor_checkpoint_pass_audit_envelope,
    advisor_terminal_publication_audit_envelope,
    persist_advisor_checkpoint_pass,
    persist_advisor_terminal_publication,
)
from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.web.sessions.protocol import SessionServiceProtocol


def test_terminal_publication_admits_every_declared_block_reason() -> None:
    reasons = literal_values(AdvisorTerminalBlockReason)
    admitted: list[str] = []
    for reason in reasons:
        try:
            publication = AdvisorTerminalPublication(
                branch="terminal_block", reason=reason, preflight_shape="green", findings_backend_authored=False
            )
        except AuditIntegrityError:
            continue
        assert publication.reason is not None
        admitted.append(publication.reason)
    assert tuple(admitted) == reasons


def _context(session_id: str) -> SessionOperationContext:
    return SessionOperationContext(
        fence=SessionOperationFence(
            session_id=session_id,
            operation_id=f"advisor-audit-{session_id}",
            lease_token=f"advisor-audit-token-{session_id}",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )


def _pass_record() -> AdvisorCheckpointPassRecord:
    return AdvisorCheckpointPassRecord.from_findings(
        phase="end",
        pass_index=1,
        verdict="flagged",
        source="model",
        findings_text="FLAGGED: FINDINGS_CANARY",
        provider_attempts=1,
        first_attempt_schema_valid=True,
        first_attempt_accepted=True,
        format_reprompt_sent=False,
        step_ids_offered=3,
        step_ids_kept=1,
        note_present=True,
        url_redactions=2,
        email_redactions=1,
        publication_verdict="WITHHOLD",
        publication_binding=stable_hash({"candidate": "synthetic", "evidence": "synthetic"}),
    )


def _publication() -> AdvisorTerminalPublication:
    return AdvisorTerminalPublication(
        branch="repair_review", reason=None, preflight_shape="pending_handoff", findings_backend_authored=False
    )


def _telemetry_data(record: AdvisorCheckpointPassRecord) -> dict[str, Any]:
    payload: dict[str, Any] = dict(record.to_dict())
    del payload["publication_verdict"]
    del payload["publication_binding"]
    return payload


class _OrderedSink:
    """Records audit writes and telemetry emits in the order they happen."""

    def __init__(self, *, write_failure: Exception | None = None) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._write_failure = write_failure
        self.sessions = MagicMock(spec=SessionServiceProtocol)
        self.sessions.add_message = self._add_message

    async def _add_message(self, session_id: Any, role: str, content: str, **kwargs: Any) -> None:
        if self._write_failure is not None:
            raise self._write_failure
        self.events.append(("audit", {"session_id": session_id, "role": role, "content": content, **kwargs}))

    def telemetry(self, **kwargs: Any) -> None:
        self.events.append(("telemetry", kwargs))


class TestRecords:
    @pytest.mark.parametrize("publication_verdict", ("ADMIT", "WITHHOLD"))
    def test_end_publication_decision_and_exact_binding_are_private_audit_facts(self, publication_verdict):
        record = replace(_pass_record(), publication_verdict=publication_verdict, publication_binding="a" * 64)
        assert advisor_checkpoint_pass_audit_envelope(record)["pass"]["publication_verdict"] == publication_verdict
        assert advisor_checkpoint_pass_audit_envelope(record)["pass"]["publication_binding"] == "a" * 64
        for fields in (
            {"publication_verdict": None},
            {"publication_binding": None},
            {"publication_binding": "A" * 64},
            {"publication_verdict": "CLEAN"},
            {"phase": "early"},
            {"source": "prescan"},
        ):
            with pytest.raises(AuditIntegrityError):
                replace(record, **fields)

    def test_checkpoint_pass_serialization_requires_explicit_conformance(self) -> None:
        assert set(_pass_record().to_dict()) == {
            "phase",
            "pass_index",
            "verdict",
            "source",
            "findings_hash",
            "provider_attempts",
            "first_attempt_schema_valid",
            "first_attempt_accepted",
            "format_reprompt_sent",
            "step_ids_offered",
            "step_ids_kept",
            "note_present",
            "url_redactions",
            "email_redactions",
            "publication_verdict",
            "publication_binding",
        }

    def test_checkpoint_pass_factory_rejects_missing_conformance(self) -> None:
        with pytest.raises(TypeError, match="provider_attempts"):
            AdvisorCheckpointPassRecord.from_findings(phase="early", pass_index=0, verdict="clean", source="model", findings_text="")

    def test_checkpoint_pass_hash_payload_shape_is_unchanged(self) -> None:
        """The journal has carried ``{"advisor_findings": text}`` since the
        event was introduced; the row must hash the same payload."""
        record = _pass_record()
        assert record.findings_hash == stable_hash({"advisor_findings": "FLAGGED: FINDINGS_CANARY"})
        assert "FINDINGS_CANARY" not in json.dumps(record.to_dict())

    def test_checkpoint_pass_canonicalization_refusal_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``stable_hash`` is first-party: a refusal is a programmer error and
        escapes before any row is written or event emitted."""

        def _refusing_hash(payload: Any) -> str:
            raise TypeError("canonicalization refusal")

        monkeypatch.setattr(advisor_audit, "stable_hash", _refusing_hash)
        with pytest.raises(TypeError, match="canonicalization refusal"):
            _pass_record()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"phase": "middle"},
            {"pass_index": -1},
            {"pass_index": True},
            {"verdict": "ok"},
            {"source": "human"},
            {"findings_hash": ""},
        ],
    )
    def test_checkpoint_pass_rejects_values_outside_the_closed_vocabulary(self, kwargs: dict[str, Any]) -> None:
        base = _pass_record().to_dict()
        with pytest.raises(AuditIntegrityError):
            AdvisorCheckpointPassRecord(**{**base, **kwargs})

    @pytest.mark.parametrize(
        "field",
        [
            "provider_attempts",
            "first_attempt_schema_valid",
            "first_attempt_accepted",
            "format_reprompt_sent",
            "step_ids_offered",
            "step_ids_kept",
            "note_present",
            "url_redactions",
            "email_redactions",
        ],
    )
    def test_checkpoint_pass_constructor_requires_every_conformance_field(self, field: str) -> None:
        values: dict[str, Any] = dict(_pass_record().to_dict())
        del values[field]
        with pytest.raises(TypeError, match=field):
            AdvisorCheckpointPassRecord(**values)

    @pytest.mark.parametrize("field", ["provider_attempts", "step_ids_offered", "step_ids_kept", "url_redactions", "email_redactions"])
    @pytest.mark.parametrize("value", [True, -1, 1.0, "1"])
    def test_checkpoint_counts_require_nonnegative_exact_ints(self, field: str, value: object) -> None:
        with pytest.raises(AuditIntegrityError):
            replace(_pass_record(), **{field: value})

    @pytest.mark.parametrize("field", ["first_attempt_schema_valid", "first_attempt_accepted", "format_reprompt_sent", "note_present"])
    @pytest.mark.parametrize("value", [0, 1, "true"])
    def test_checkpoint_boolean_fields_require_exact_bools(self, field: str, value: object) -> None:
        with pytest.raises(AuditIntegrityError):
            replace(_pass_record(), **{field: value})

    @pytest.mark.parametrize(
        "changes",
        [
            {"provider_attempts": 4},
            {"provider_attempts": 0},
            {"first_attempt_schema_valid": None},
            {"first_attempt_accepted": None},
            {"first_attempt_schema_valid": False},
            {"first_attempt_accepted": False},
            {"format_reprompt_sent": True},
            {"step_ids_kept": 4},
            {"step_ids_offered": None},
            {"note_present": False},
            {"note_present": None},
            {"url_redactions": None},
            {"email_redactions": None},
            {"verdict": "clean"},
            {"verdict": "malformed"},
            {"source": "prescan"},
            {"provider_attempts": 2},
        ],
    )
    def test_checkpoint_cross_field_invariants_reject_inconsistent_facts(self, changes: dict[str, Any]) -> None:
        with pytest.raises(AuditIntegrityError):
            replace(_pass_record(), **changes)

    @pytest.mark.parametrize(
        ("attempts", "schema", "accepted", "reprompt", "verdict", "source", "has_final"),
        [
            (0, None, None, False, "flagged", "prescan", False),
            (2, None, None, False, "flagged", "model", True),
            (2, False, False, True, "flagged", "model", True),
            (2, True, False, True, "flagged", "model", True),
            (3, None, None, False, "flagged", "model", True),
            (3, False, False, True, "flagged", "model", True),
            (2, False, False, True, "unavailable", "model", False),
            (1, False, False, False, "malformed", "model", False),
        ],
    )
    def test_checkpoint_record_accepts_conformance_table(
        self,
        attempts: int,
        schema: bool | None,
        accepted: bool | None,
        reprompt: bool,
        verdict: Any,
        source: Any,
        has_final: bool,
    ) -> None:
        record = replace(
            _pass_record(),
            provider_attempts=attempts,
            first_attempt_schema_valid=schema,
            first_attempt_accepted=accepted,
            format_reprompt_sent=reprompt,
            verdict=verdict,
            source=source,
            step_ids_offered=3 if has_final else None,
            step_ids_kept=1 if has_final else None,
            note_present=True if has_final else None,
            url_redactions=2 if has_final else None,
            email_redactions=1 if has_final else None,
            publication_verdict="WITHHOLD" if has_final else None,
            publication_binding="a" * 64 if has_final else None,
        )
        assert record.to_dict()["provider_attempts"] == attempts

    def test_clean_record_requires_zero_counts_and_no_note(self) -> None:
        record = replace(
            _pass_record(), verdict="clean", step_ids_offered=0, step_ids_kept=0, note_present=False, url_redactions=0, email_redactions=0
        )
        assert record.to_dict()["note_present"] is False

    @pytest.mark.parametrize("verdict", ["unavailable", "malformed"])
    def test_undispatched_model_failure_has_zero_attempts_and_no_conformance(self, verdict: Any) -> None:
        record = replace(
            _pass_record(),
            verdict=verdict,
            provider_attempts=0,
            first_attempt_schema_valid=None,
            first_attempt_accepted=None,
            format_reprompt_sent=False,
            step_ids_offered=None,
            step_ids_kept=None,
            note_present=None,
            url_redactions=None,
            email_redactions=None,
            publication_verdict=None,
            publication_binding=None,
        )
        assert record.to_dict() == {
            "phase": "end",
            "pass_index": 1,
            "verdict": verdict,
            "source": "model",
            "findings_hash": stable_hash({"advisor_findings": "FLAGGED: FINDINGS_CANARY"}),
            "provider_attempts": 0,
            "first_attempt_schema_valid": None,
            "first_attempt_accepted": None,
            "format_reprompt_sent": False,
            "step_ids_offered": None,
            "step_ids_kept": None,
            "note_present": None,
            "url_redactions": None,
            "email_redactions": None,
            "publication_verdict": None,
            "publication_binding": None,
        }

    @pytest.mark.parametrize(
        "changes",
        [
            {"verdict": "clean"},
            {"verdict": "flagged"},
            {"first_attempt_schema_valid": False, "first_attempt_accepted": False},
            {"first_attempt_schema_valid": True, "first_attempt_accepted": False},
            {"format_reprompt_sent": True},
            {"step_ids_offered": 0},
            {"step_ids_kept": 0},
            {"note_present": False},
            {"url_redactions": 0},
            {"email_redactions": 0},
        ],
    )
    def test_undispatched_model_failure_rejects_invented_response_facts(self, changes: dict[str, Any]) -> None:
        undispatched = replace(
            _pass_record(),
            verdict="unavailable",
            provider_attempts=0,
            first_attempt_schema_valid=None,
            first_attempt_accepted=None,
            format_reprompt_sent=False,
            step_ids_offered=None,
            step_ids_kept=None,
            note_present=None,
            url_redactions=None,
            email_redactions=None,
            publication_verdict=None,
            publication_binding=None,
        )
        with pytest.raises(AuditIntegrityError):
            replace(undispatched, **changes)

    @pytest.mark.parametrize(
        ("branch", "reason", "shape", "backend"),
        [
            ("nowhere", None, "green", False),
            ("terminal_block", None, "green", False),
            ("repair_review", "malformed", "green", False),
            ("terminal_block", "because", "green", False),
            ("repair_review", None, "purple", False),
            ("repair_review", None, "green", True),
        ],
        ids=["branch", "block_without_reason", "reason_off_block", "reason_vocab", "shape", "backend_finding_off_block"],
    )
    def test_publication_rejects_inconsistent_records(self, branch: str, reason: str | None, shape: str, backend: bool) -> None:
        values: dict[str, Any] = {
            "branch": branch,
            "reason": reason,
            "preflight_shape": shape,
            "findings_backend_authored": backend,
        }
        with pytest.raises(AuditIntegrityError):
            AdvisorTerminalPublication(**values)

    def test_envelopes_carry_distinct_kinds_and_nothing_but_closed_fields(self) -> None:
        pass_envelope = advisor_checkpoint_pass_audit_envelope(_pass_record())
        publication_envelope = advisor_terminal_publication_audit_envelope(
            AdvisorTerminalPublication(
                branch="terminal_block", reason="flagged_final_pass", preflight_shape="absent", findings_backend_authored=True
            )
        )
        assert pass_envelope == {
            "_kind": ADVISOR_CHECKPOINT_PASS_AUDIT_KIND,
            "pass": {
                "phase": "end",
                "pass_index": 1,
                "verdict": "flagged",
                "source": "model",
                "findings_hash": stable_hash({"advisor_findings": "FLAGGED: FINDINGS_CANARY"}),
                "provider_attempts": 1,
                "first_attempt_schema_valid": True,
                "first_attempt_accepted": True,
                "format_reprompt_sent": False,
                "step_ids_offered": 3,
                "step_ids_kept": 1,
                "note_present": True,
                "url_redactions": 2,
                "email_redactions": 1,
                "publication_verdict": "WITHHOLD",
                "publication_binding": stable_hash({"candidate": "synthetic", "evidence": "synthetic"}),
            },
        }
        assert publication_envelope == {
            "_kind": ADVISOR_TERMINAL_PUBLICATION_AUDIT_KIND,
            "publication": {
                "branch": "terminal_block",
                "reason": "flagged_final_pass",
                "preflight_shape": "absent",
                "findings_backend_authored": True,
            },
        }
        assert ADVISOR_CHECKPOINT_PASS_AUDIT_KIND != ADVISOR_TERMINAL_PUBLICATION_AUDIT_KIND


class TestAuditPrimacy:
    @pytest.mark.asyncio
    async def test_checkpoint_pass_row_commits_before_its_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sink = _OrderedSink()
        monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
        session_id = str(uuid.uuid4())
        record = _pass_record()

        await persist_advisor_checkpoint_pass(
            sessions=sink.sessions, session_id=session_id, session_operation_context=_context(session_id), record=record
        )

        envelope = advisor_checkpoint_pass_audit_envelope(record)
        assert [kind for kind, _ in sink.events] == ["audit", "telemetry"]
        row = sink.events[0][1]
        assert row["session_id"] == uuid.UUID(session_id)
        assert row["role"] == "audit"
        assert row["writer_principal"] == "compose_loop"
        assert row["tool_calls"] == [envelope]
        assert json.loads(row["content"]) == envelope
        assert row["session_operation_context"].fence.session_id == session_id
        assert sink.events[1][1] == {"session_id": session_id, **_telemetry_data(record)}
        assert "publication_binding" not in sink.events[1][1]
        assert "publication_verdict" not in sink.events[1][1]

    @pytest.mark.asyncio
    async def test_terminal_publication_row_commits_before_its_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sink = _OrderedSink()
        monkeypatch.setattr(advisor_audit, "record_advisor_terminal_publication", sink.telemetry)
        session_id = str(uuid.uuid4())
        publication = _publication()

        await persist_advisor_terminal_publication(
            sessions=sink.sessions, session_id=session_id, session_operation_context=_context(session_id), publication=publication
        )

        envelope = advisor_terminal_publication_audit_envelope(publication)
        assert [kind for kind, _ in sink.events] == ["audit", "telemetry"]
        row = sink.events[0][1]
        assert row["role"] == "audit"
        assert row["tool_calls"] == [envelope]
        assert json.loads(row["content"]) == envelope
        assert sink.events[1][1] == {"session_id": session_id, **publication.to_dict()}

    @pytest.mark.asyncio
    async def test_audit_write_failure_propagates_and_no_event_fires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A journal line claiming a pass the legal record does not hold is
        the inversion the policy forbids."""
        sink = _OrderedSink(write_failure=RuntimeError("session store down"))
        monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
        monkeypatch.setattr(advisor_audit, "record_advisor_terminal_publication", sink.telemetry)
        session_id = str(uuid.uuid4())

        with pytest.raises(RuntimeError, match="session store down"):
            await persist_advisor_checkpoint_pass(
                sessions=sink.sessions, session_id=session_id, session_operation_context=_context(session_id), record=_pass_record()
            )
        with pytest.raises(RuntimeError, match="session store down"):
            await persist_advisor_terminal_publication(
                sessions=sink.sessions, session_id=session_id, session_operation_context=_context(session_id), publication=_publication()
            )
        assert sink.events == []

    @pytest.mark.asyncio
    async def test_sessionless_compose_records_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No session means no session audit store (eval harnesses, direct
        unit invocation): there is no row, so no mirror event fires either —
        every path into the emitters has a committed row behind it."""
        sink = _OrderedSink()
        monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
        monkeypatch.setattr(advisor_audit, "record_advisor_terminal_publication", sink.telemetry)

        await persist_advisor_checkpoint_pass(sessions=None, session_id=None, session_operation_context=None, record=_pass_record())
        await persist_advisor_terminal_publication(
            sessions=None, session_id=None, session_operation_context=None, publication=_publication()
        )

        assert sink.events == []

    @pytest.mark.asyncio
    async def test_session_without_its_operation_context_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A session write is fenced; a session id without the turn's operation
        is a defect, never an unfenced write and never a silent downgrade."""
        sink = _OrderedSink()
        monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
        monkeypatch.setattr(advisor_audit, "record_advisor_terminal_publication", sink.telemetry)
        session_id = str(uuid.uuid4())

        with pytest.raises(TypeError, match="advisor_checkpoint_pass_audit row requires the turn's session_operation_context"):
            await persist_advisor_checkpoint_pass(
                sessions=sink.sessions, session_id=session_id, session_operation_context=None, record=_pass_record()
            )
        with pytest.raises(TypeError, match="advisor_terminal_publication_audit row requires the turn's session_operation_context"):
            await persist_advisor_terminal_publication(
                sessions=sink.sessions, session_id=session_id, session_operation_context=None, publication=_publication()
            )
        assert sink.events == []

    @pytest.mark.asyncio
    async def test_session_without_a_wired_store_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sink = _OrderedSink()
        monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
        session_id = str(uuid.uuid4())
        with pytest.raises(RuntimeError, match="sessions_service not wired"):
            await persist_advisor_checkpoint_pass(
                sessions=None, session_id=session_id, session_operation_context=_context(session_id), record=_pass_record()
            )
        assert sink.events == []


class TestRowsInARealSessionStore:
    @pytest.mark.asyncio
    async def test_checkpoint_row_is_exact_and_excluded_from_model_history(self, tmp_path: Any) -> None:
        from elspeth.web.sessions.routes._helpers import (
            _composer_chat_history,
            _composer_conversation_messages,
            _composer_conversation_or_llm_audit_messages,
        )
        from tests.fixtures.identities import ensure_test_identity

        from .conftest import build_test_sessions_service

        sessions = build_test_sessions_service(data_dir=tmp_path)
        with sessions._engine.begin() as conn:
            ensure_test_identity(conn, identity_id="audit-checkpoint-user")
        session = await sessions.create_session("audit-checkpoint-user", "Advisor checkpoint rows", "local")
        record = _pass_record()
        async with sessions._call_context(session.id, SessionOperationKind.COMPOSE) as context:
            await sessions.add_message(
                session.id,
                "assistant",
                "CONVERSATION_CONTROL",
                writer_principal="compose_loop",
                session_operation_context=context,
            )
            await persist_advisor_checkpoint_pass(
                sessions=sessions,
                session_id=str(session.id),
                session_operation_context=context,
                record=record,
            )

        messages = await sessions.get_messages(session.id)
        assert len(messages) == 2
        assert json.loads(messages[1].content) == advisor_checkpoint_pass_audit_envelope(record)
        assert dict(messages[1].tool_calls[0]) == advisor_checkpoint_pass_audit_envelope(record)
        assert _composer_chat_history(messages) == [AssistantMessage("CONVERSATION_CONTROL")]
        assert _composer_conversation_messages(messages) == [messages[0]]
        assert _composer_conversation_or_llm_audit_messages(messages) == [messages[0]]

    @pytest.mark.asyncio
    async def test_rows_persist_as_audit_only_and_stay_out_of_the_conversation(self, tmp_path: Any) -> None:
        """Through the live fence into SQLite: both rows land as ``role="audit"``
        with their envelopes, are excluded from the LLM conversation, and are
        not mistaken for LLM-call sidecars by the opt-in audit view."""
        from elspeth.web.sessions.routes._helpers import (
            _composer_conversation_messages,
            _composer_conversation_or_llm_audit_messages,
        )

        from .conftest import build_test_sessions_service

        sessions = build_test_sessions_service(data_dir=tmp_path)
        from tests.fixtures.identities import ensure_test_identity

        with sessions._engine.begin() as conn:
            ensure_test_identity(conn, identity_id="audit-user")
        session = await sessions.create_session("audit-user", "Advisor audit rows", "local")
        record = _pass_record()
        publication = _publication()

        async with sessions._call_context(session.id, SessionOperationKind.COMPOSE) as compose_context:
            await persist_advisor_checkpoint_pass(
                sessions=sessions, session_id=str(session.id), session_operation_context=compose_context, record=record
            )
            await persist_advisor_terminal_publication(
                sessions=sessions, session_id=str(session.id), session_operation_context=compose_context, publication=publication
            )

        messages = await sessions.get_messages(session.id)
        audit_rows = [message for message in messages if message.role == "audit"]
        assert [message.tool_calls[0]["_kind"] for message in audit_rows] == [
            ADVISOR_CHECKPOINT_PASS_AUDIT_KIND,
            ADVISOR_TERMINAL_PUBLICATION_AUDIT_KIND,
        ]
        assert [dict(message.tool_calls[0]) for message in audit_rows] == [
            advisor_checkpoint_pass_audit_envelope(record),
            advisor_terminal_publication_audit_envelope(publication),
        ]
        assert all(message.writer_principal == "compose_loop" for message in audit_rows)
        assert all(json.loads(message.content) == dict(message.tool_calls[0]) for message in audit_rows)
        assert _composer_conversation_messages(messages) == []
        assert _composer_conversation_or_llm_audit_messages(messages) == []


def test_checkpoint_event_mirrors_exact_counts_without_unbounded_metric_dimensions(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer import advisor_checkpoint_telemetry as telemetry

    counter = MagicMock(spec_set=Counter)
    logger = MagicMock(spec_set=FilteringBoundLogger)
    monkeypatch.setattr(telemetry, "_ADVISOR_CHECKPOINT_PASSES_COUNTER", counter)
    monkeypatch.setattr(telemetry, "slog", logger)
    record = replace(_pass_record(), step_ids_offered=5001, url_redactions=3003, email_redactions=2002)
    telemetry.record_advisor_checkpoint_pass(session_id="session-canary", **_telemetry_data(record))
    logger.info.assert_called_once_with("composer.advisor_checkpoint_pass", session_id="session-canary", **_telemetry_data(record))
    counter.add.assert_called_once_with(1, {"phase": "end", "verdict": "flagged", "source": "model"})


@pytest.mark.parametrize("code", ["invalid_request", "context_length_exceeded"])
def test_rejected_audit_records_roundtrip_only_closed_evidence(code):
    from elspeth.contracts.provider_rejection import SafeRequestRejection

    details = SafeRequestRejection(
        reason_code=code,
        reason_disposition="retained",
        reason_source="http_response",
        diagnostic_reference="provider-failure:" + "a" * 64,
    )
    record = AdvisorCheckpointPassRecord.from_findings(
        phase="early",
        pass_index=0,
        verdict="request_rejected",
        source="model",
        findings_text="PRIVATE_FINDINGS_CANARY",
        provider_attempts=1,
        first_attempt_schema_valid=None,
        first_attempt_accepted=None,
        format_reprompt_sent=False,
        step_ids_offered=None,
        step_ids_kept=None,
        note_present=None,
        url_redactions=None,
        email_redactions=None,
        publication_verdict=None,
        publication_binding=None,
        request_rejection=details,
    )
    publication = AdvisorTerminalPublication.for_block(
        reason="request_rejected",
        preflight_shape="absent",
        findings_backend_authored=False,
        request_rejection=details,
    )
    assert record.to_dict()["request_rejection"] == details.to_wire()
    assert publication.to_dict()["request_rejection"] == details.to_wire()
    assert AdvisorCheckpointPassRecord.from_dict(json.loads(json.dumps(record.to_dict()))) == record
    assert AdvisorTerminalPublication.from_dict(json.loads(json.dumps(publication.to_dict()))) == publication
    with pytest.raises(AuditIntegrityError):
        AdvisorCheckpointPassRecord.from_dict({**record.to_dict(), "source": "prescan"})
    assert record.findings_hash == stable_hash({"advisor_findings": "PRIVATE_FINDINGS_CANARY"})
    assert "PRIVATE_FINDINGS_CANARY" not in json.dumps(record.to_dict())
    assert "original" not in json.dumps([record.to_dict(), publication.to_dict()])


def test_historical_audit_absence_loads_but_new_rejected_producers_require_evidence():
    old = replace(
        _pass_record(),
        verdict="request_rejected",
        first_attempt_schema_valid=None,
        first_attempt_accepted=None,
        step_ids_offered=None,
        step_ids_kept=None,
        note_present=None,
        url_redactions=None,
        email_redactions=None,
        publication_verdict=None,
        publication_binding=None,
    ).to_dict()
    restored = AdvisorCheckpointPassRecord.from_dict(json.loads(json.dumps(old)))
    assert restored.request_rejection is None and "request_rejection" not in restored.to_dict()
    old_publication = {
        "branch": "terminal_block",
        "reason": "request_rejected",
        "preflight_shape": "absent",
        "findings_backend_authored": False,
    }
    assert AdvisorTerminalPublication.from_dict(old_publication).request_rejection is None
    assert AdvisorCheckpointPassRecord.from_dict(_pass_record().to_dict()) == _pass_record()
    with pytest.raises(AuditIntegrityError, match="safe rejection evidence"):
        AdvisorCheckpointPassRecord.from_findings(
            phase="early",
            pass_index=0,
            verdict="request_rejected",
            source="model",
            findings_text="rejected",
            provider_attempts=1,
            first_attempt_schema_valid=None,
            first_attempt_accepted=None,
            format_reprompt_sent=False,
            step_ids_offered=None,
            step_ids_kept=None,
            note_present=None,
            url_redactions=None,
            email_redactions=None,
            publication_verdict=None,
            publication_binding=None,
        )
    with pytest.raises(AuditIntegrityError, match="safe rejection evidence"):
        AdvisorTerminalPublication.for_block(
            reason="request_rejected",
            preflight_shape="absent",
            findings_backend_authored=False,
            request_rejection=None,
        )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"message": "PRIVATE_PROVIDER_TEXT"},
        {
            "category": "request_rejected",
            "exception_type": "BadRequestError",
            "reason_code": "PRIVATE_UNKNOWN",
            "reason_disposition": "retained",
            "reason_source": "sdk_body",
            "diagnostic_reference": None,
            "retryable": False,
        },
    ],
)
def test_present_rejection_audit_evidence_is_never_trusted_as_raw_data(bad):
    for factory, base in (
        (AdvisorCheckpointPassRecord.from_dict, _pass_record().to_dict()),
        (AdvisorTerminalPublication.from_dict, _publication().to_dict()),
    ):
        with pytest.raises(AuditIntegrityError):
            factory({**base, "request_rejection": bad})


@pytest.mark.parametrize(
    "changes",
    [
        {"reason_source": "unavailable"},
        {"diagnostic_reference": "PRIVATE_REFERENCE"},
        {"retryable": True},
        {"extra": "PRIVATE_PROVIDER_TEXT"},
    ],
)
def test_rejection_audit_reader_refuses_malformed_evidence_and_verdict_mismatches(changes):
    from elspeth.contracts.provider_rejection import SafeRequestRejection

    details = SafeRequestRejection(reason_code="invalid_request", reason_disposition="retained", reason_source="sdk_body")
    wire = details.to_wire()
    for factory, base in (
        (AdvisorCheckpointPassRecord.from_dict, _pass_record().to_dict()),
        (AdvisorTerminalPublication.from_dict, _publication().to_dict()),
    ):
        with pytest.raises(AuditIntegrityError):
            factory({**base, "request_rejection": {**wire, **changes}})
        # Even a valid descriptor cannot be attached to a flagged pass or repair publication.
        with pytest.raises(AuditIntegrityError):
            factory({**base, "request_rejection": wire})


@pytest.mark.asyncio
async def test_private_rejection_audit_precedes_unchanged_telemetry(monkeypatch):
    from elspeth.contracts.provider_rejection import SafeRequestRejection

    details = SafeRequestRejection(reason_code="invalid_request", reason_disposition="retained", reason_source="sdk_body")
    record = replace(
        _pass_record(),
        verdict="request_rejected",
        first_attempt_schema_valid=None,
        first_attempt_accepted=None,
        step_ids_offered=None,
        step_ids_kept=None,
        note_present=None,
        url_redactions=None,
        email_redactions=None,
        publication_verdict=None,
        publication_binding=None,
        request_rejection=details,
    )
    sink = _OrderedSink()
    monkeypatch.setattr(advisor_audit, "record_advisor_checkpoint_pass", sink.telemetry)
    session_id = str(uuid.uuid4())
    await persist_advisor_checkpoint_pass(
        sessions=sink.sessions, session_id=session_id, session_operation_context=_context(session_id), record=record
    )
    assert [name for name, _ in sink.events] == ["audit", "telemetry"]
    assert sink.events[0][1]["tool_calls"][0]["pass"]["request_rejection"] == details.to_wire()
    assert "request_rejection" not in sink.events[1][1]
    assert "provider-failure" not in json.dumps(sink.events[1][1])
