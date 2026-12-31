"""C-93 ties the stored proposal to the accepted private planner candidate."""

from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.web.composer.audit import PrivateCandidateStatus
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, is_diagnostic_evidence_envelope
from elspeth.web.sessions.models import chat_messages_table, composition_proposals_table
from tests.helpers.session_fences import fenced_operation_context
from tests.integration.web.composer.test_freeform_pipeline_planner import _empty_state, _Response, _terminal_response
from tests.integration.web.composer.test_freeform_proposal_prevalidation import _harness

_LONG_ID = "call_terminal" + "_terminal_segment" * 32


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_id", "expected_id"),
    [
        pytest.param(_LONG_ID, f"planner-candidate:{sha256(_LONG_ID.encode()).hexdigest()}", id="projected-557"),
        pytest.param("call_terminal", "call_terminal", id="short"),
        pytest.param("p" * 512, "p" * 512, id="at-limit"),
    ],
)
async def test_c93_proposal_stores_the_accepted_candidate_call_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_id: str, expected_id: str
) -> None:
    assert len(_LONG_ID) == 557
    harness = _harness(tmp_path)
    session_id = harness.session_id
    source = tmp_path / "blobs" / session_id / "input.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("value\n1\n", encoding="utf-8")
    provider_ids: list[str] = []

    async def completion(**_kwargs: object) -> _Response:
        response = _terminal_response(tmp_path, session_id)
        (terminal,) = response.choices[0].message.tool_calls
        terminal.id = raw_id
        provider_ids.append(terminal.id)
        return response

    monkeypatch.setattr("litellm.acompletion", completion)
    try:
        with fenced_operation_context(
            harness.engine, session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context:
            await harness.service.compose(
                "Build a CSV to JSONL pipeline.",
                [],
                _empty_state(),
                session_id=session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=context,
            )
        assert provider_ids == [raw_id]
        proposals = composition_proposals_table.c
        messages = chat_messages_table.c
        with harness.engine.connect() as conn:
            proposal_call_id = conn.execute(select(proposals.tool_call_id).where(proposals.session_id == session_id)).scalar_one()
            audits = conn.execute(select(messages.tool_calls).where(messages.session_id == session_id, messages.role == "audit")).scalars()
            evidence = [
                ComposerDiagnosticEvidence.from_envelope(envelope, expected_session_id=session_id)
                for envelopes in audits
                for envelope in envelopes or ()
                if is_diagnostic_evidence_envelope(envelope)
            ]
        (candidate,) = [
            item for item in evidence if item.tool_name == "emit_pipeline_proposal" and item.status == PrivateCandidateStatus.ACCEPTED.value
        ]
        assert candidate.tool_call_id == expected_id
        assert proposal_call_id == candidate.tool_call_id
    finally:
        harness.engine.dispose()
