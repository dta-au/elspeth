"""Contract tests for the crafted group-record helpers."""

import pytest
from tests.fixtures.group_lineage import RUN_ID, ensure_expand_group_record, ensure_fork_group_record, seed_run
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.identity import LineageFrame


@pytest.mark.parametrize("kind", [FrameKind.FORK, FrameKind.EXPAND])
def test_group_record_requires_parent_opener(kind: FrameKind) -> None:
    group_id = "crafted-group"
    member_id = "tok-member"
    ensure_record = ensure_fork_group_record if kind == FrameKind.FORK else ensure_expand_group_record
    with make_landscape_db() as db:
        seed_run(db)
        factory = make_factory(db)
        leader = leader_token_for(db, RUN_ID)
        parent = factory.data_flow.create_token("row-1", token_id="tok-parent", coordination_token=leader)
        factory.data_flow.create_token(
            "row-1",
            token_id=member_id,
            lineage_path=(LineageFrame(kind=kind, group_id=group_id, member_key=member_id),),
            coordination_token=leader,
        )

        with pytest.raises(ValueError, match=rf"{group_id}.*{member_id}"):
            ensure_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=member_id)
        assert factory.execution.get_group_record(run_id=RUN_ID, group_id=group_id) is None

        ensure_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=parent.token_id)
        ensure_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=parent.token_id)
        with pytest.raises(ValueError, match=rf"{group_id}.*{member_id}"):
            ensure_record(factory, run_id=RUN_ID, group_id=group_id, opener_token_id=member_id)
        record = factory.execution.get_group_record(run_id=RUN_ID, group_id=group_id)
        assert record is not None
        assert record.opener_token_id == parent.token_id
        assert record.kind == kind
