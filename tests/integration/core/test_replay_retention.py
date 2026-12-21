"""Managed purge must preserve source bytes inherited by a running replay."""

from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import NodeType, RunMode, RunStatus
from elspeth.contracts.hashing import CANONICAL_VERSION, canonical_json
from elspeth.core.landscape.schema import payload_permits_table, rows_table
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.replay_payload_store import SourceBoundPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node
from tests.fixtures.public_purge import enrolled_deployment
from tests.fixtures.retention import RetentionLandscape, RetentionRun
from tests.helpers.postgres_target import postgres_test_target


def _start_replay(source: RetentionRun) -> RetentionRun:
    db = source.store.db
    origin = source.leader.run_id
    stage = RunPayloadContext.stage(db, root=source.store.binding.root, run_id="reader")
    pin = prepare_source_pin(db, admission=stage.admission, source_run_id=origin, mode=RunMode.REPLAY)
    assert pin is not None
    child = stage.inherit(pin)
    make_factory(db).run_lifecycle.begin_run(
        {},
        CANONICAL_VERSION,
        run_id=stage.run_id,
        run_mode=RunMode.REPLAY,
        replay_from_run_id=origin,
        payload_admission=child.admission,
        payload_associations=child.associations,
    )
    token = leader_token_for(db, stage.run_id)
    store = child.activate(token=token, dependencies=source.store.dependencies)
    release_source_pin(db, admission=stage.admission, pin=pin)
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, stage.run_id, "source", node_type=NodeType.SOURCE, plugin_name="loader")
    return RetentionRun(store, factory, token)


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.testcontainer)])
@pytest.mark.parametrize("owner", ["expired-only", "inherited", "shared-row"])
def test_purge_respects_live_replay_reader(tmp_path: Path, backend: str, owner: str) -> None:
    with ExitStack() as clients:
        url = f"sqlite:///{tmp_path / 'audit.db'}" if backend == "sqlite" else clients.enter_context(postgres_test_target(driver="psycopg"))
        case = clients.enter_context(enrolled_deployment(url, tmp_path))
        deployment = RetentionLandscape(case.db, case.store, case.target, clients)
        source = deployment.start("origin")
        data = {"input": "replay"}
        ref = source.row(0, data)
        source.finish()
        deployment.age("origin", timedelta(days=100))
        assert case.header("origin").status == RunStatus.COMPLETED

        reader = None
        if owner != "expired-only":
            replay = _start_replay(source)
            own_ref = replay.row(0, data if owner == "shared-row" else {"input": "other"})
            assert (own_ref == ref) == (owner == "shared-row")
            with case.db.read_only_connection() as conn:
                rows = rows_table.c
                assert conn.execute(select(rows.source_data_ref).where(rows.run_id == "origin")).scalar_one() == ref
            reader = SourceBoundPayloadStore(mode=RunMode.REPLAY, source_store=replay.store, current_store=replay.store, source_refs=(ref,))
            assert reader.retrieve(ref) == canonical_json(data).encode()

        result = deployment.purge(90)
        # Check committed effects even if the pass later reported incomplete closure.
        with case.db.read_only_connection() as conn:
            permits = payload_permits_table.c
            issued = conn.scalars(select(permits.state).where(permits.sha256 == ref)).all()
        if reader is not None:
            assert not issued, "purge issued a removal permit for a live replay input"
        assert result.complete and result.exit_code == 0
        assert case.header("origin").payloads_purged_at is not None
        if reader is None:
            assert issued == ["REMOVED"]
            assert result.physical_removals == 1 and not case.store.exists(ref)
            return

        assert result.physical_removals == 0 and case.store.exists(ref)
        assert reader.retrieve(ref) == canonical_json(data).encode()
        header = case.header("reader")
        assert (header.status, header.run_mode, header.replay_from_run_id) == (RunStatus.RUNNING, RunMode.REPLAY, "origin")
        assert header.payloads_purged_at is None
