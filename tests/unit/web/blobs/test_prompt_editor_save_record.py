"""A prompt file save is an authoring edit, not a new validation."""

import asyncio
from pathlib import Path
from uuid import UUID

import pytest

from elspeth.web.sessions.protocol import CompositionStateData, CompositionValidationError
from elspeth.web.sessions.validation_milestone import is_validation_milestone
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.blobs.test_prompt_editor import _approve_card, _live_prompt_setup, _save


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("pending", [True, False])
def test_editor_save_keeps_the_previous_verdict(tmp_path: Path, valid: bool, pending: bool) -> None:
    client, service, blobs, session_id, blob, _, events = _live_prompt_setup(tmp_path)
    if not pending:
        _approve_card(service, blobs, session_id, events["first"])
    current = asyncio.run(service.get_current_state(UUID(session_id)))
    errors = None if valid else (CompositionValidationError(component="node:first", message="Missing field", error_code="missing_field"),)
    data = CompositionStateData(
        sources=current.sources,
        nodes=current.nodes,
        edges=current.edges,
        outputs=current.outputs,
        metadata_=current.metadata_,
        is_valid=valid,
        validation_errors=errors,
        composer_meta={"validation_lane": "strict", "repair_turns_used": 1},
    )
    with fenced_operation_context(blobs._engine, session_id) as operation:
        before = asyncio.run(
            service.save_composition_state(UUID(session_id), data, provenance="tool_call", session_operation_context=operation)
        )
    assert is_validation_milestone(before) is valid
    response = _save(client, session_id, blob["id"], "after\n", blob["content_hash"])
    assert response.status_code == 200, response.text
    history = asyncio.run(service.get_state_versions(UUID(session_id), limit=10))
    edits = [row for row in history if row.version > before.version]
    assert len(edits) == 2  # File edit and review resolution or refresh.
    for saved in edits:
        assert (saved.is_valid, saved.validation_errors) == (valid, errors)
        assert saved.composer_meta == {"validation_lane": "authoring_only", "repair_turns_used": 1}
        assert not is_validation_milestone(saved)
