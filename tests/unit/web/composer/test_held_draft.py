"""The draft a turn goes on from after the server decided a review itself."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.composer_interpretation import InterpretationEventRecord
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import declared_json, declared_json_loads
from elspeth.web.composer.held_draft import HeldDraft
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.sessions.protocol import CompositionStateRecord, PendingInterpretationCreationResult, StaleComposeStateError
from tests.unit.web.composer.test_coalesce_authority_hashing import _node as _coalesce
from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
from tests.unit.web.composer.test_row_union_authority_hashing import _node as _row_union
from tests.unit.web.composer.test_tools import _stage1_valid_preview_state

SESSION = uuid4()


def _record(state: CompositionState, *, version: int) -> CompositionStateRecord:
    stored = state.to_dict()
    return CompositionStateRecord(
        id=uuid4(),
        session_id=SESSION,
        version=version,
        sources=stored["sources"],
        nodes=stored["nodes"],
        edges=stored["edges"],
        outputs=stored["outputs"],
        metadata_=stored["metadata"],
        is_valid=False,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
    )


def _source_with(state: CompositionState, **options: object) -> CompositionState:
    source = state.sources["source"]
    return state.with_source(replace(source, options={**deep_thaw(source.options), **options}))


def _decision(
    event: InterpretationEventRecord, saved: CompositionStateRecord, decided: CompositionStateRecord
) -> PendingInterpretationCreationResult:
    return PendingInterpretationCreationResult(event=event, produced_state=decided, decided_on=saved)


@pytest.fixture
def event() -> InterpretationEventRecord:
    # The draft depends on the two states only; the event is passed through.
    return object.__new__(InterpretationEventRecord)


def test_card_changes_no_draft(event: InterpretationEventRecord) -> None:
    held = HeldDraft(_stage1_valid_preview_state(), str(uuid4()))
    assert held.after(PendingInterpretationCreationResult(event=event, produced_state=None)) is held


def test_decision_on_the_held_head_is_taken_over(event: InterpretationEventRecord) -> None:
    state = _stage1_valid_preview_state()
    saved, decided = _record(state, version=3), _record(_source_with(state, decided=True), version=4)

    after = HeldDraft(state, str(saved.id)).after(_decision(event, saved, decided))

    assert after.state_id == str(decided.id)
    assert after.written is decided
    assert after.state.sources["source"].options["decided"] is True
    assert after.state.version == state.version + 1
    assert after.state.nodes == state.nodes
    assert after.state.outputs == state.outputs


def test_part_changed_since_the_saved_draft_keeps_the_turns_own_version(event: InterpretationEventRecord) -> None:
    state = _stage1_valid_preview_state()
    saved, decided = _record(state, version=3), _record(_source_with(state, decided=True), version=4)
    changed = _source_with(state, changed_in_this_turn=True)

    after = HeldDraft(changed, str(saved.id)).after(_decision(event, saved, decided))

    options = after.state.sources["source"].options
    assert options["changed_in_this_turn"] is True
    assert "decided" not in options


def _after_step_decision(
    event: InterpretationEventRecord, state: CompositionState, turn: CompositionState
) -> tuple[CompositionState, CompositionState]:
    step = state.nodes[0]
    decided = state.with_node(replace(step, options={**deep_thaw(step.options), "decided": True}))
    saved = _record(state, version=3)
    after = HeldDraft(turn, str(saved.id)).after(_decision(event, saved, _record(decided, version=4)))
    restored = CompositionState.from_dict(declared_json_loads(declared_json(after.state.to_dict())))
    assert after.state.nodes[0].options["decided"] is True
    assert restored.nodes[0].options["decided"] is True
    return after.state, restored


@pytest.mark.parametrize("barrier", [_row_union("abc"), _coalesce("abc")], ids=["row_union", "coalesce"])
def test_turn_keeps_branch_order_after_another_step_is_decided(event: InterpretationEventRecord, barrier: NodeSpec) -> None:
    state = _approved_state().with_node(barrier)
    turn = state.with_node(replace(barrier, branches={"a": "a_in", "c": "c_in", "b": "b_in"}))

    for draft in _after_step_decision(event, state, turn):
        node = draft.nodes[1]
        assert type(node.branches) is MappingProxyType
        assert list(node.branches.items()) == [("a", "a_in"), ("c", "c_in"), ("b", "b_in")]


def test_turn_keeps_source_option_order_and_untouched_union(event: InterpretationEventRecord) -> None:
    state = _source_with(_approved_state(), columns={"a": 1, "b": 2, "c": 3}).with_node(_row_union("acb"))
    turn = _source_with(state, columns={"a": 1, "c": 3, "b": 2})

    for draft in _after_step_decision(event, state, turn):
        assert list(draft.sources["source"].options["columns"].items()) == [("a", 1), ("c", 3), ("b", 2)]
        node = draft.nodes[1]
        assert type(node.branches) is MappingProxyType
        assert list(node.branches.items()) == [("a", "a_in"), ("c", "c_in"), ("b", "b_in")]


def test_part_removed_since_the_saved_draft_does_not_come_back(event: InterpretationEventRecord) -> None:
    state = _stage1_valid_preview_state()
    saved, decided = _record(state, version=3), _record(_source_with(state, decided=True), version=4)

    after = HeldDraft(replace(state, sources={}), str(saved.id)).after(_decision(event, saved, decided))

    assert dict(after.state.sources) == {}


def test_decision_on_another_head_ends_as_stale(event: InterpretationEventRecord) -> None:
    state = _stage1_valid_preview_state()
    foreign, decided = _record(state, version=4), _record(_source_with(state, decided=True), version=5)

    with pytest.raises(StaleComposeStateError):
        HeldDraft(state, str(uuid4())).after(_decision(event, foreign, decided))


@pytest.mark.parametrize("missing", ["produced_state", "decided_on"])
def test_written_state_and_its_base_come_together(event: InterpretationEventRecord, missing: str) -> None:
    record = _record(_stage1_valid_preview_state(), version=1)
    parts: dict[str, CompositionStateRecord | None] = {"produced_state": record, "decided_on": record, missing: None}
    with pytest.raises(AuditIntegrityError):
        PendingInterpretationCreationResult(event=event, **parts)


def test_head_ids_are_compared_as_ids(event: InterpretationEventRecord) -> None:
    state = _stage1_valid_preview_state()
    saved, decided = _record(state, version=3), _record(_source_with(state, decided=True), version=4)
    assert UUID(HeldDraft(state, str(saved.id).upper()).after(_decision(event, saved, decided)).state_id) == decided.id
