"""The messages audit view serves stored END advisor passes that reached three provider calls.

A raw END pass with four calls is omitted and counted in the response header.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer import advisor_checkpoint
from elspeth.web.composer.advisor_audit import (
    ADVISOR_CHECKPOINT_PASS_AUDIT_KIND,
    AdvisorCheckpointPassRecord,
    persist_advisor_checkpoint_pass,
)
from elspeth.web.composer.audit import BufferingRecorder
from tests.unit.web.composer._helpers import _empty_state
from tests.unit.web.composer.test_advisor_transcript_budget import _owner, _probe, _review, _scripted_advisor
from tests.unit.web.sessions.test_messages_route_end_review import (
    END_REVIEW_ROWS_OMITTED_HEADER,
    _add_audit_rows,
    _end_rows,
    _session_with_rows,
    _stored_pass,
)


@pytest.mark.parametrize(
    ("script", "accepted"),
    [
        pytest.param(["junk", "size", "ok"], True, id="accepted-after-format-reprompt-resend"),
        pytest.param(["size", "junk", "junk", "ok"], False, id="failed-after-size-resend-and-retry"),
    ],
)
def test_messages_audit_view_serves_end_pass_with_three_provider_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: list[str], accepted: bool
) -> None:
    records: list[AdvisorCheckpointPassRecord] = []

    async def capture(*, record: AdvisorCheckpointPassRecord, **_kwargs: Any) -> None:
        records.append(record)

    monkeypatch.setattr(advisor_checkpoint, "persist_advisor_checkpoint_pass", capture)
    sent = _scripted_advisor(monkeypatch, script)
    verdict = asyncio.run(
        _owner(tmp_path)._run_advisor_checkpoint(
            phase="end", state=_empty_state(), session_id=None, recorder=BufferingRecorder(), publication_review=_review(_probe(8))
        )
    )

    assert len(sent) == 3
    (record,) = records
    assert record.provider_attempts == 3
    assert record.phase == "end"
    assert verdict.ok is accepted
    assert (record.publication_verdict is not None) is accepted

    client, service, _app, session_id = _session_with_rows(tmp_path / "session")

    async def persist() -> None:
        async with service._call_context(session_id, SessionOperationKind.COMPOSE) as context:
            await persist_advisor_checkpoint_pass(
                sessions=service, session_id=str(session_id), session_operation_context=context, record=record
            )

    asyncio.run(persist())

    response = client.get(f"/api/sessions/{session_id}/messages?include_llm_audit=true")

    end_passes = [row["tool_calls"][0]["pass"] for row in _end_rows(response.json())]
    three_attempt_pass = next((end_pass for end_pass in end_passes if end_pass["provider_attempts"] == 3), None)
    assert three_attempt_pass is not None, "The messages audit view omitted the stored END pass with three provider attempts"
    assert response.status_code == 200, response.text
    assert len(end_passes) == 2
    assert three_attempt_pass["verdict"] == record.verdict
    assert three_attempt_pass["source"] == record.source
    assert three_attempt_pass["publication_verdict"] == record.publication_verdict
    assert response.headers[END_REVIEW_ROWS_OMITTED_HEADER] == "0"


def test_messages_audit_view_omits_and_counts_end_pass_with_four_provider_attempts(tmp_path: Path) -> None:
    client, service, _app, session_id = _session_with_rows(tmp_path)
    raw_pass = {"_kind": ADVISOR_CHECKPOINT_PASS_AUDIT_KIND, "pass": _stored_pass(provider_attempts=4)}
    asyncio.run(_add_audit_rows(service, session_id, [[raw_pass]]))

    response = client.get(f"/api/sessions/{session_id}/messages?include_llm_audit=true")

    assert response.status_code == 200, response.text
    assert [row["tool_calls"][0]["pass"]["provider_attempts"] for row in _end_rows(response.json())] == [1]
    assert response.headers[END_REVIEW_ROWS_OMITTED_HEADER] == "1"
