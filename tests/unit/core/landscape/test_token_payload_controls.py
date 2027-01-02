"""Independent controls for the atomic child owner and payload publication boundary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, event, select

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.engine import CoalesceParentCompletion
from elspeth.contracts.errors import AuditIntegrityError, SchedulerLeaseLostError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    coalesce_effect_members_table,
    coalesce_effects_table,
    group_records_table,
    payload_uses_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.landscape import make_factory, recorded_read_ordinal
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.unit.core.landscape.test_token_payload_publication import _READER, _envelope, _factory

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_TABLES = (
    tokens_table,
    token_parents_table,
    token_lineage_frames_table,
    group_records_table,
    token_outcomes_table,
    coalesce_effects_table,
    coalesce_effect_members_table,
    payload_uses_table,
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


def _prepare(db: LandscapeDB, tmp_path: Path, path: _Path, *, finalize_coalesce: bool = False) -> _Drive:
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
        source=SourceIngestSpec("source", recorded_read_ordinal(), 0, 0, 0, "row", "first", data),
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
    completions: list[CoalesceParentCompletion] = []
    if finalize_coalesce:
        assert path is _Path.COALESCE
        for parent_ref in parents:
            state = factory.execution.begin_node_state(parent_ref.token_id, "coalesce", 3, data, member_token=leader.membership)
            completions.append(
                CoalesceParentCompletion(parent_ref=parent_ref, state_id=state.state_id, duration_ms=1.0, context_after=None)
            )

    def join(recorder: RecorderFactory, ref: str) -> _Result:
        if path == _Path.COALESCE:
            merged = recorder.data_flow.coalesce_tokens(
                parents,
                row.row_id,
                {"blob_ref": ref},
                coordination_token=leader,
                coalesce_node_id="coalesce",
                parent_state_ids=[completion.state_id for completion in completions] if completions else None,
                merged_contract=_CONTRACT,
                step_in_pipeline=3,
            )
            if finalize_coalesce:
                recorder.data_flow.finalize_coalesce_effect(coordination_token=leader, merged=merged, parent_completions=completions)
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
    """Capture all child and payload records, including the original parent."""
    with db.read_only_connection() as conn:
        return {table.name: tuple(tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key))) for table in _TABLES}


def _check_group(db: LandscapeDB, path: _Path, result: _Result, digest: str) -> str:
    with db.read_only_connection() as conn:
        t = tokens_table.c
        run_id = conn.execute(select(t.run_id).where(t.token_id.in_(result.token_ids)).distinct()).scalar_one()
        assert len(result.token_ids) == (1 if path == _Path.COALESCE else 2)
        if path == _Path.COALESCE:
            effect = conn.execute(select(coalesce_effects_table)).one()
            assert (effect.result_token_id, effect.result_join_group_id, effect.expected_token_data_ref) == (
                result.token_ids[0],
                result.group,
                _envelope(digest),
            )
        prefixes = [stable_hash((run_id, "tokens", key)) for key in result.token_ids]
        reader = stable_hash(_READER)
        if path == _Path.FORK:
            expected = {(prefixes[0] + reader, digest)}
        else:
            blobs = [digest] if path == _Path.COALESCE else [sha256(b"source").hexdigest(), digest]
            expected = {
                (prefix + role, ref)
                for prefix, blob in zip(prefixes, blobs, strict=True)
                for role, ref in ((reader, blob), (stable_hash("token_data_ref"), _envelope(blob)))
            }
        u = payload_uses_table.c
        actual = {
            (site, ref)
            for site, ref in conn.execute(select(u.site, u.digest).where(u.owner_id == run_id, u.purpose == "CONTENT"))
            if site[:64] in prefixes
        }
        assert actual == expected
        return prefixes[0 if path == _Path.FORK else -1] + reader


class _StopPublication(Exception):
    """Fail after the exact uses and the operation's final owner writes have executed."""


class ChildPublicationCases:
    @pytest.mark.parametrize("path", [_Path.FORK, _Path.EXPAND])
    def test_stale_claim_cannot_publish_any_child(self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        with ledger_db.write_connection() as conn:
            assert conn.execute(token_work_items_table.update().values(attempt=2)).rowcount == 1
        before = _evidence(ledger_db)
        with pytest.raises(SchedulerLeaseLostError):
            drive.perform(drive.factory, drive.digest)
        assert _evidence(ledger_db) == before

    @pytest.mark.parametrize("fault", ["missing", "changed"])
    def test_publication_rechecks_both_inserted_children(self, ledger_db: LandscapeDB, tmp_path: Path, fault: str) -> None:
        drive = _prepare(ledger_db, tmp_path, _Path.EXPAND)
        before = _evidence(ledger_db)

        def damage(conn: Connection, statement: object, *args: object) -> None:
            if not isinstance(statement, Insert) or statement.table is not token_lineage_frames_table:
                return
            links = token_parents_table.c
            key = conn.execute(select(links.token_id).where(links.ordinal == 1)).scalar_one()
            if fault == "missing":
                for table in (token_lineage_frames_table, token_parents_table, tokens_table):
                    assert conn.execute(table.delete().where(table.c.token_id == key)).rowcount == 1
            else:
                assert (
                    conn.execute(
                        tokens_table.update()
                        .where(tokens_table.c.token_id == key)
                        .values(token_data_ref=_envelope(sha256(b"source").hexdigest()))
                    ).rowcount
                    == 1
                )

        event.listen(ledger_db.engine, "after_execute", damage)
        try:
            with pytest.raises(AuditIntegrityError, match="Missing child token" if fault == "missing" else "Stored child reference"):
                drive.perform(drive.factory, drive.digest)
        finally:
            event.remove(ledger_db.engine, "after_execute", damage)
        assert _evidence(ledger_db) == before

    @pytest.mark.parametrize("path", list(_Path))
    def test_late_failure_rolls_back_owner_group_lineage_and_sites(self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path) -> None:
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
            if terminal.name in inserts and payload_uses_table.name in inserts:
                raise _StopPublication

        event.listen(ledger_db.engine, "after_execute", fail_after_insert)
        try:
            with pytest.raises(_StopPublication):
                drive.perform(drive.factory, drive.digest)
        finally:
            event.remove(ledger_db.engine, "after_execute", fail_after_insert)
        assert len(transactions) == 1 and None not in transactions
        assert tokens_table.name in inserts and token_parents_table.name in inserts
        assert payload_uses_table.name in inserts
        assert _evidence(ledger_db) == before
        committed = drive.perform(drive.resume(), drive.digest)
        after = _evidence(ledger_db)
        assert len(after[tokens_table.name]) == len(before[tokens_table.name]) + len(committed.token_ids)
        _check_group(ledger_db, path, committed, drive.digest)

    @pytest.mark.parametrize("path", list(_Path))
    def test_exact_warm_and_cold_retry_preserves_sites_and_rejects_changed_dependency(
        self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path
    ) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        committed = drive.perform(drive.factory, drive.digest)
        _check_group(ledger_db, path, committed, drive.digest)
        before = _evidence(ledger_db)
        assert drive.perform(drive.factory, drive.digest) == committed
        assert _evidence(ledger_db) == before
        assert drive.perform(drive.resume(), drive.digest) == committed
        assert _evidence(ledger_db) == before
        with pytest.raises(AuditIntegrityError, match="site" if path == _Path.FORK else "divergent"):
            drive.perform(drive.resume(), drive.other)
        assert _evidence(ledger_db) == before

    @pytest.mark.parametrize("path", list(_Path))
    def test_retry_refuses_to_rebuild_missing_child_site(self, ledger_db: LandscapeDB, tmp_path: Path, path: _Path) -> None:
        drive = _prepare(ledger_db, tmp_path, path)
        committed = drive.perform(drive.factory, drive.digest)
        site = _check_group(ledger_db, path, committed, drive.digest)
        with ledger_db.write_connection() as conn:
            conn.exec_driver_sql("DROP TRIGGER trg_payload_uses_delete" + (" ON payload_uses" if conn.dialect.name == "postgresql" else ""))
            assert conn.execute(payload_uses_table.delete().where(payload_uses_table.c.site == site)).rowcount == 1
        damaged = _evidence(ledger_db)
        with pytest.raises(AuditIntegrityError, match="site"):
            drive.perform(drive.resume(), drive.digest)
        assert _evidence(ledger_db) == damaged


class TestSQLiteChildPublications(ChildPublicationCases):
    """Use file-backed SQLite and a fresh registered root for each operation."""
