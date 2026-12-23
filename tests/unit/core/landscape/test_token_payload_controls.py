"""Independent controls for the atomic child owner and payload publication boundary."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, event, select

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    coalesce_effect_members_table,
    coalesce_effects_table,
    group_records_table,
    payload_acquisitions_table,
    payload_associations_table,
    payload_declarations_table,
    payload_obligations_table,
    payload_publications_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    tokens_table,
)
from elspeth.core.payload_ledger.publication import PayloadPublicationDiscrepancy
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory
from tests.unit.core.landscape.test_token_payload_publication import _factory

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_TABLES = (
    tokens_table,
    token_parents_table,
    token_lineage_frames_table,
    group_records_table,
    token_outcomes_table,
    coalesce_effects_table,
    coalesce_effect_members_table,
    payload_publications_table,
    payload_declarations_table,
    payload_associations_table,
    payload_obligations_table,
)


class _Path(StrEnum):
    FORK = "fork"
    COALESCE = "coalesce"
    EXPAND = "expand"
    COLLECT = "collect"


@dataclass(frozen=True)
class _Result:
    group: str
    token_ids: tuple[str, ...]


@dataclass(frozen=True)
class _Drive:
    perform: Callable[[RecorderFactory, str], _Result]
    factory: RecorderFactory
    resume: Callable[[], RecorderFactory]
    digest: str
    other: str


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def _prepare(db: LandscapeDB, tmp_path: Path, path: _Path) -> _Drive:
    factory, store, leader = _factory(db, tmp_path)

    def resume() -> RecorderFactory:
        fresh = RunPayloadStore.resume(db, binding=store.binding, token=leader, dependencies=store.dependencies)
        return make_factory(db, payload_store=fresh)

    original = store.store(b"source")
    digest = store.store(b"routed")
    other = store.store(b"different")
    data = {"blob_ref": original}
    row, token, item = factory.scheduler.ingest_row_with_initial_claim(
        coordination_token=leader,
        source=SourceIngestSpec("source", 0, 0, 0, "row", "first", data),
        data_flow=factory.data_flow,
        execution=factory.execution,
        node_id="gate",
        step_index=1,
        row_payload_json=factory.scheduler.serialize_row_payload(PipelineRow(data, _CONTRACT)),
        lease_owner=leader.worker_id,
        lease_seconds=120,
    )
    parent = TokenRef(token_id=token.token_id, run_id=leader.run_id)

    def fork(recorder: RecorderFactory, ref: str) -> _Result:
        children, group = recorder.data_flow.fork_token(
            parent,
            row.row_id,
            ["left", "right"],
            member_token=leader.membership,
            work_item=item,
            node_id="gate",
            row_data=PipelineRow({"blob_ref": ref}, _CONTRACT),
            step_in_pipeline=1,
        )
        return _Result(group, tuple(child.token_id for child in children))

    def expand(recorder: RecorderFactory, ref: str) -> _Result:
        children, group = recorder.data_flow.expand_token(
            parent,
            row.row_id,
            [{"blob_ref": original}, {"blob_ref": ref}],
            member_token=leader.membership,
            work_item=item,
            node_id="expand",
            output_contract=_CONTRACT,
            step_in_pipeline=2,
        )
        return _Result(group, tuple(child.token_id for child in children))

    if path == _Path.FORK:
        return _Drive(fork, factory, resume, digest, other)
    if path == _Path.EXPAND:
        return _Drive(expand, factory, resume, digest, other)

    opened = fork(factory, original) if path == _Path.COALESCE else expand(factory, original)
    parents = [TokenRef(token_id=key, run_id=leader.run_id) for key in opened.token_ids]

    def join(recorder: RecorderFactory, ref: str) -> _Result:
        if path == _Path.COALESCE:
            merged = recorder.data_flow.coalesce_tokens(
                parents,
                row.row_id,
                {"blob_ref": ref},
                coordination_token=leader,
                coalesce_node_id="coalesce",
                merged_contract=_CONTRACT,
                step_in_pipeline=3,
            )
            assert merged.join_group_id is not None
            return _Result(merged.join_group_id, (merged.token_id,))
        assert path == _Path.COLLECT
        released = recorder.data_flow.collect_tokens(
            parents,
            opened.group,
            "collect",
            [{"blob_ref": original}, {"blob_ref": ref}],
            [_CONTRACT, _CONTRACT],
            coordination_token=leader,
            step_in_pipeline=3,
        )
        return _Result(released.release_group_id, tuple(child.token_id for child in released.children))

    return _Drive(join, factory, resume, digest, other)


def _evidence(db: LandscapeDB) -> dict[str, tuple[tuple[object, ...], ...]]:
    """Include the immutable attempt links, excluding separately committed acquisition work."""
    with db.read_only_connection() as conn:
        return {table.name: tuple(tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key))) for table in _TABLES}


def _supplied(db: LandscapeDB) -> set[tuple[str, str]]:
    """Read actual durable submissions, allowing cold retries to adopt the prior bytes."""
    cols = payload_acquisitions_table.c
    with db.read_only_connection() as conn:
        return {(attempt, digest) for attempt, digest in conn.execute(select(cols.attempt_id, cols.sha256).where(cols.supplied.is_(True)))}


def _publication_ids(db: LandscapeDB, path: _Path, result: _Result) -> tuple[str, ...]:
    """Derive each publication identity from independently observed owner rows."""
    owners = [("tokens", key) for key in result.token_ids]
    with db.read_only_connection() as conn:
        tokens = tokens_table.c
        run_id = conn.execute(select(tokens.run_id).where(tokens.token_id.in_(result.token_ids)).distinct()).scalar_one()
        if path == _Path.COALESCE:
            effects = coalesce_effects_table.c
            effect = conn.execute(
                select(effects.effect_id).where(
                    effects.result_token_id == result.token_ids[0], effects.result_join_group_id == result.group
                )
            ).scalar_one()
            owners.append(("coalesce_effects", effect))
        assert len(owners) == 2
        identities = tuple(stable_hash((run_id, table, key)) for table, key in owners)
        p, d = payload_publications_table.c, payload_declarations_table.c
        actual = conn.execute(
            select(p.owner_table, p.owner_key, p.publication_id, p.operation_id, d.operation_id, d.edge_count)
            .join_from(payload_publications_table, payload_declarations_table, d.publication_id == p.publication_id)
            .where(p.publication_id.in_(identities))
        )
        assert set(actual) == {
            (table, key, identity, f"{table}:{identity}", f"{table}:{identity}", 0)
            for (table, key), identity in zip(owners, identities, strict=True)
        }
        return identities


class _StopPublication(Exception):
    """Fail after both declarations and the operation's final owner writes have executed."""


class ChildPublicationCases:
    @pytest.mark.parametrize("path", list(_Path))
    def test_late_failure_rolls_back_owner_group_lineage_and_both_publications(
        self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path
    ) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        before = _evidence(ledger_db)
        inserts: list[str] = []
        transactions = set()
        terminal = {
            _Path.FORK: token_outcomes_table,
            _Path.EXPAND: token_outcomes_table,
            _Path.COALESCE: coalesce_effect_members_table,
            _Path.COLLECT: group_records_table,
        }[path]

        def fail_after_insert(
            conn: Connection, statement: object, multiparams: object, params: object, options: object, result: object
        ) -> None:
            if not isinstance(statement, Insert) or statement.table not in _TABLES:
                return
            transactions.add(conn.get_transaction())
            inserts.append(statement.table.name)
            if terminal.name in inserts and inserts.count(payload_declarations_table.name) == 2:
                raise _StopPublication

        event.listen(ledger_db.engine, "after_execute", fail_after_insert)
        try:
            with pytest.raises(_StopPublication):
                drive.perform(drive.factory, drive.digest)
        finally:
            event.remove(ledger_db.engine, "after_execute", fail_after_insert)
        assert len(transactions) == 1 and None not in transactions
        assert tokens_table.name in inserts and token_parents_table.name in inserts
        assert inserts.count(payload_publications_table.name) == 2
        assert _evidence(ledger_db) == before
        committed = drive.perform(drive.resume(), drive.digest)
        after = _evidence(ledger_db)
        assert len(after[tokens_table.name]) == len(before[tokens_table.name]) + len(committed.token_ids)
        for table in (payload_publications_table, payload_declarations_table):
            assert len(after[table.name]) == len(before[table.name]) + 2
        _publication_ids(ledger_db, path, committed)

    @pytest.mark.parametrize("path", list(_Path))
    def test_exact_warm_and_cold_retry_preserves_prior_receipts_and_rejects_changed_dependency(
        self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path
    ) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        staged = _supplied(ledger_db)
        committed = drive.perform(drive.factory, drive.digest)
        _publication_ids(ledger_db, path, committed)
        supplied = _supplied(ledger_db)
        # The publication that records a payload is what registers it, so the dependency appears with the first commit.
        assert drive.digest not in {digest for _, digest in staged}
        assert drive.digest in {digest for _, digest in supplied}
        assert staged < supplied
        before = _evidence(ledger_db)
        assert drive.perform(drive.factory, drive.digest) == committed
        assert _evidence(ledger_db) == before
        assert drive.perform(drive.resume(), drive.digest) == committed
        assert _evidence(ledger_db) == before
        assert _supplied(ledger_db) == supplied
        if path == _Path.FORK:
            # The roster is identical. Only the typed reference on the left route changed.
            with pytest.raises(PayloadPublicationDiscrepancy, match="prior publication"):
                drive.perform(drive.resume(), drive.other)
        else:
            with pytest.raises(AuditIntegrityError, match="divergent"):
                drive.perform(drive.resume(), drive.other)
        assert _evidence(ledger_db) == before
        # The fork retry adopted the other payload before it was refused, which registers the bytes staged for it.
        assert {digest for _, digest in _supplied(ledger_db) - supplied} == ({drive.other} if path == _Path.FORK else set())

    @pytest.mark.parametrize("path", list(_Path))
    def test_retry_refuses_to_rebuild_missing_second_declaration(self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        committed = drive.perform(drive.factory, drive.digest)
        first, second = _publication_ids(ledger_db, path, committed)
        # Test-only damage to the private schema. The other publication, all
        # owner rows and the exact original seal and association rows survive.
        with ledger_db.write_connection() as conn:
            if conn.dialect.name == "postgresql":
                conn.exec_driver_sql("DROP TRIGGER trg_payload_declarations_delete ON payload_declarations")
            else:
                conn.exec_driver_sql("DROP TRIGGER trg_payload_declarations_delete")
            key = payload_declarations_table.c.publication_id
            assert conn.execute(payload_declarations_table.delete().where(key == second)).rowcount == 1
            assert conn.scalars(select(key).where(key.in_((first, second)))).all() == [first]
        damaged = _evidence(ledger_db)
        with pytest.raises(PayloadPublicationDiscrepancy, match="prior publication"):
            drive.perform(drive.resume(), drive.digest)
        assert _evidence(ledger_db) == damaged


class TestSQLiteChildPublications(ChildPublicationCases):
    """Use file-backed SQLite and a fresh registered root for each operation."""
