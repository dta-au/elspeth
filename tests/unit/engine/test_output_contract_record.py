"""A worker records each output contract of a transform once, and the run's record is what it was before.

Recording it for every row cost a write transaction per row that changed
nothing. The checks run on any Landscape database; the PostgreSQL twin is
``tests/testcontainer/core/test_output_contract_record_postgres.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select

from elspeth.contracts import TokenInfo, TransformResult
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import NodeStateStatus
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, RunMembershipLostError
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, nodes_table, run_workers_table
from elspeth.engine.executors import TransformExecutor
from elspeth.engine.executors import transform as transform_module
from elspeth.testing import make_row
from tests.fixtures.executors import _make_span_factory, _make_transform
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import (
    RecorderSetup,
    make_landscape_db,
    make_recorder_with_run,
    member_token_for,
    register_test_node,
    register_test_worker,
)
from tests.unit.engine.conftest import make_test_step_resolver

_NODE = "xfm"
_INPUT = SchemaContract(mode="OBSERVED", fields=(FieldContract("id", "id", int, True, "inferred"),), locked=True)


def _emits(name: str, python_type: type) -> SchemaContract:
    # A new object for every row, as a transform makes one.
    return SchemaContract(mode="OBSERVED", fields=(*_INPUT.fields, FieldContract(name, name, python_type, True, "declared")), locked=True)


class _Worker:
    """One worker of the run with its own transform executor."""

    def __init__(self, setup: RecorderSetup, member: WorkerMembershipToken, *, leader: CoordinationToken | None) -> None:
        self.setup = setup
        self.member = member
        self.leader = leader
        factory = setup.factory
        self.calls: list[SchemaContract] = []
        data_flow = MagicMock(wraps=factory.data_flow, spec=DataFlowRepository)
        update = factory.data_flow.update_node_output_contract

        def recording(
            *,
            node_id: str,
            contract: SchemaContract,
            member_token: WorkerMembershipToken,
            rendered_headers: Mapping[str, str] | None = None,
            generated_keys: frozenset[str] = frozenset(),
        ) -> SchemaContract:
            assert rendered_headers is None and not generated_keys
            self.calls.append(contract)
            return update(node_id, contract, member_token=member_token, rendered_headers=rendered_headers, generated_keys=generated_keys)

        data_flow.update_node_output_contract = recording
        self.executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            make_test_step_resolver(),
            data_flow=data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

    def row(self, index: int, field: str, value: Any, *, during: Callable[[], None] = lambda: None) -> None:
        """Run one row through the transform, which adds ``field``."""
        _row, token = self.setup.factory.data_flow.create_row_with_token(
            self.setup.source_node_id,
            index,
            {"id": index},
            source_row_index=index,
            ingest_sequence=index,
            coordination_token=self.setup.coordination_token,
        )
        transform = _make_transform(node_id=_NODE, declared_output_fields=frozenset({field}))

        def process(*_args: Any) -> TransformResult:
            during()
            return TransformResult.success(
                make_row({"id": index, field: value}, contract=_emits(field, type(value))), success_reason={"action": "tested"}
            )

        transform.process.side_effect = process
        self.executor.execute_transform(
            transform,
            TokenInfo(row_id=token.row_id, token_id=token.token_id, row_data=make_row({"id": index}, contract=_INPUT)),
            make_context(run_id=self.setup.run_id, coordination_token=self.leader, member_token=self.member),
            attempt=FIRST_NODE_ATTEMPT,
        )


def _run(db: LandscapeDB) -> tuple[RecorderSetup, _Worker, _Worker]:
    setup = make_recorder_with_run(db=db, run_id="run-contract")
    register_test_node(setup.factory.data_flow, setup.run_id, _NODE)
    register_test_worker(db, run_id=setup.run_id, worker_id="joined")
    leader = _Worker(setup, setup.coordination_token.membership, leader=setup.coordination_token)
    return setup, leader, _Worker(setup, member_token_for(db.engine, worker_id="joined", run_id=setup.run_id), leader=None)


def _record(setup: RecorderSetup) -> dict[str, tuple[type, bool]]:
    _, stored = setup.factory.data_flow.get_node_contracts(setup.run_id, _NODE)
    assert stored is not None
    return {field.normalized_name: (field.python_type, field.required) for field in stored.fields}


def _states(setup: RecorderSetup) -> list[str]:
    with setup.db.read_only_connection() as conn:
        return list(conn.scalars(select(node_states_table.c.status).order_by(node_states_table.c.started_at, node_states_table.c.state_id)))


def check_each_worker_records_each_of_its_contracts_once(db: LandscapeDB) -> None:
    setup, leader, joined = _run(db)
    for index in range(3):
        leader.row(index, "a", index)
    assert leader.calls == [_emits("a", int)]
    assert _record(setup) == {"id": (int, True), "a": (int, True)}
    # The joined worker has recorded nothing, so its first emission goes to the record, although it is the same.
    joined.row(3, "a", 3)
    joined.row(4, "b", "text")
    assert joined.calls == [_emits("a", int), _emits("b", str)]
    both = {"id": (int, True), "a": (int, False), "b": (str, False)}
    assert _record(setup) == both
    # What the leader has recorded is part of the record that the other worker has changed since.
    leader.row(5, "a", 5)
    leader.row(6, "b", "text")
    leader.row(7, "a", 7)
    assert leader.calls == [_emits("a", int), _emits("b", str)]
    assert _record(setup) == both
    assert _states(setup) == [NodeStateStatus.COMPLETED.value] * 8


def check_a_joined_worker_with_another_type_is_refused_at_its_first_row(db: LandscapeDB) -> None:
    setup, leader, joined = _run(db)
    leader.row(0, "a", 0)
    with pytest.raises(FrameworkBugError, match=r"field 'a' different types \('int' and 'str'\)"):
        joined.row(1, "a", "text")
    # Refused, so not remembered: the next row meets the record again.
    with pytest.raises(FrameworkBugError, match=r"field 'a' different types \('int' and 'str'\)"):
        joined.row(2, "a", "text")
    leader.row(3, "a", 3)
    assert (len(leader.calls), len(joined.calls)) == (1, 2)
    assert _record(setup) == {"id": (int, True), "a": (int, True)}
    assert sorted(_states(setup)) == [NodeStateStatus.COMPLETED.value] * 2 + [NodeStateStatus.FAILED.value] * 2


def check_another_type_from_the_same_worker_is_not_taken_for_recorded(db: LandscapeDB) -> None:
    setup, leader, _joined = _run(db)
    leader.row(0, "a", 927113)
    # Same field names, another type: it goes to the record, which refuses it.
    with pytest.raises(FrameworkBugError, match=r"field 'a' different types \('int' and 'str'\)") as raised:
        leader.row(1, "a", "row-marker")
    assert "927113" not in str(raised.value)
    assert "row-marker" not in str(raised.value)
    assert leader.calls == [_emits("a", int), _emits("a", str)]
    assert _record(setup) == {"id": (int, True), "a": (int, True)}


def check_a_worker_that_lost_its_membership_is_refused_when_nothing_is_recorded(db: LandscapeDB) -> None:
    setup, _leader, joined = _run(db)
    joined.row(0, "a", 0)

    def evict() -> None:
        with db.write_connection() as conn:
            conn.execute(
                run_workers_table.update().where(run_workers_table.c.worker_id == "joined").values(status="evicted", evicted_at=func.now())
            )

    with pytest.raises(RunMembershipLostError) as refused:
        joined.row(1, "a", 1, during=evict)
    # The check that finds it is the completion of the node state, in the same row and with the same error.
    assert refused.value.verb == "complete_node_state"
    assert len(joined.calls) == 1
    assert sorted(_states(setup)) == sorted([NodeStateStatus.COMPLETED.value, NodeStateStatus.OPEN.value])


_CHECKS = [
    check_each_worker_records_each_of_its_contracts_once,
    check_a_joined_worker_with_another_type_is_refused_at_its_first_row,
    check_another_type_from_the_same_worker_is_not_taken_for_recorded,
    check_a_worker_that_lost_its_membership_is_refused_when_nothing_is_recorded,
]


@pytest.mark.parametrize("check", _CHECKS, ids=lambda check: check.__name__.removeprefix("check_"))
def test_record_of_output_contracts(check: Callable[[LandscapeDB], None]) -> None:
    check(make_landscape_db())


def test_contracts_past_the_bound_are_recorded_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transform_module, "_MAX_RECORDED_CONTRACTS", 1)
    setup, leader, _joined = _run(make_landscape_db())
    for index, field in enumerate("abab"):
        leader.row(index, field, index)
    assert leader.calls == [_emits("a", int), _emits("b", int), _emits("b", int)]
    assert set(_record(setup)) == {"id", "a", "b"}


def test_a_failed_record_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    setup, leader, _joined = _run(make_landscape_db())
    with setup.db.write_connection() as conn:
        conn.execute(
            nodes_table.update().where(nodes_table.c.node_id == _NODE).values(output_contract_json="{}", output_contract_hash="0" * 32)
        )
    for index in range(2):
        with pytest.raises(AuditIntegrityError, match="Contract audit record missing"):
            leader.row(index, "a", index)
    assert len(leader.calls) == 2
