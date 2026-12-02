"""Controls for explicit barrier cursors and inherited sink routing."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.types import NodeID
from elspeth.testing import make_token_info
from tests.fixtures.factories import make_context
from tests.unit.engine.test_journal_restore import _JOURNAL_T0, _blocked_item
from tests.unit.engine.test_journal_restore import TestCoalesceFacadeValidateBeforeMutate as _CoalesceFixture
from tests.unit.engine.test_processor import _make_factory
from tests.unit.engine.test_processor_collector_wiring import TestNestedReleaseCursor as _NestedFixture


@pytest.mark.parametrize("entry", ["coalesce", "union", "sink", "terminal-traversal"])
def test_enclosing_branch_does_not_override_explicit_scope_cursor(entry: str) -> None:
    db, factory = _make_factory()
    try:
        processor = _NestedFixture()._processor(factory)
        token = make_token_info(
            data={},
            lineage_path=(
                LineageFrame(kind=FrameKind.FORK, group_id="outer", member_key="path_a"),
                _NestedFixture.OUTER_EXPAND,
            ),
        )
        if entry == "coalesce":
            assert processor._maybe_coalesce_token(
                token,
                current_node_id=NodeID("coalesce::merge"),
                coalesce_node_id=None,
                coalesce_name=None,
                child_items=[],
            ) == (False, None)
        elif entry == "union":
            assert processor._maybe_row_union_token(
                token,
                current_node_id=NodeID("row_union::variants"),
                row_union_node_id=None,
                row_union_name=None,
            ) == (False, None)
        elif entry == "sink":
            assert processor._token_traversal.handle_terminal_token(token, "scope_output").sink_name == "scope_output"
        else:
            result, children = processor._process_single_token(
                token,
                make_context(),
                current_node_id=None,
                on_success_sink="scope_output",
                attempt_offset=0,
            )
            assert result is not None and not isinstance(result, tuple)
            assert result.sink_name == "scope_output"
            assert children == []
    finally:
        db.close()


@pytest.mark.parametrize("released", [True, False], ids=["release-provenance", "open-scope"])
def test_coalesce_restore_selects_only_its_own_fork(released: bool) -> None:
    executor = _CoalesceFixture()._make_executor()
    row = _blocked_item(token_id="member", row_id="row", blocked_at=_JOURNAL_T0, branch_name="a", coalesce_name="merge")
    row = replace(row, lineage_path=(*row.lineage_path, LineageFrame(kind=FrameKind.EXPAND, group_id="inner", member_key="member")))
    with patch.object(executor._token_manager, "is_release_group", side_effect=lambda run_id, gid: released and gid == "inner"):
        if not released:
            with pytest.raises(AuditIntegrityError, match="no innermost FORK frame"):
                executor.restore_from_journal(
                    items=[row],
                    scalars={},
                    state_ids={"member": "hold"},
                    attempt_offsets={"member": 1},
                    resume_checkpoint_id="checkpoint",
                    now=_JOURNAL_T0,
                )
        else:
            executor.restore_from_journal(
                items=[row],
                scalars={},
                state_ids={"member": "hold"},
                attempt_offsets={"member": 1},
                resume_checkpoint_id="checkpoint",
                now=_JOURNAL_T0,
            )
            assert set(executor._pending) == {("merge", "fg-journal-test")}
