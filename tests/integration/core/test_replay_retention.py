"""Refused maintenance leaves offline replay and its source evidence intact."""

from contextlib import ExitStack
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import NodeType, RunMode, RunStatus
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_identity import PayloadAssociation
from elspeth.core.landscape.schema import rows_table
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from elspeth.core.replay_payload_store import SourceBoundPayloadStore
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.public_purge import enrolled_deployment
from tests.fixtures.retention import RetentionLandscape, RetentionRun
from tests.fixtures.run_payload_admission import promoted
from tests.helpers.payload_writes import expected_sites, owner_uses
from tests.helpers.postgres_target import postgres_test_target


def _start_replay(source: RetentionRun) -> RetentionRun:
    db = source.store.db
    origin = source.leader.run_id
    stage = RunPayloadContext.stage(db, root=source.store.binding.root, run_id="reader", source_run_id=origin)
    token = promoted(stage, mode=RunMode.REPLAY)
    store = stage.activate(token=token, dependencies=source.store.dependencies)
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, stage.run_id, "source", node_type=NodeType.SOURCE, plugin_name="loader")
    return RetentionRun(store, factory, token)


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.testcontainer)])
@pytest.mark.parametrize("owner", ["inherited", "shared-row"])
def test_purge_respects_live_replay_reader(tmp_path: Path, backend: str, owner: str) -> None:
    with ExitStack() as clients:
        url = f"sqlite:///{tmp_path / 'audit.db'}" if backend == "sqlite" else clients.enter_context(postgres_test_target(driver="psycopg"))
        case = clients.enter_context(enrolled_deployment(url, tmp_path))
        deployment = RetentionLandscape(case.db, case.store, case.target, clients)
        source = deployment.start("origin")
        data = {"input": "replay"}
        first = data if owner == "shared-row" else {"input": "other"}
        first_ref = source.row(0, first)
        ref = first_ref if owner == "shared-row" else source.row(1, data)
        assert first_ref == stable_hash(first) and ref == stable_hash(data)
        source.finish()
        assert case.header("origin").status == RunStatus.COMPLETED
        replay = _start_replay(source)
        assert owner_uses(case.db, "RUN", "reader") == {
            (case.binding.namespace, "RUN", "reader", "CONTENT", "", digest) for digest in (first_ref, ref)
        }
        assert replay.row(0, first) == first_ref
        assert (first_ref == ref) == (owner == "shared-row")
        with case.db.read_only_connection() as conn:
            r = rows_table.c
            rows = conn.execute(select(r.row_id, r.source_data_ref).where(r.run_id == "origin").order_by(r.source_row_index)).all()
        digests = [ref] if owner == "shared-row" else [first_ref, ref]
        assert [row.source_data_ref for row in rows] == digests
        assert owner_uses(case.db, "RUN", "origin") == set().union(
            *(
                expected_sites(source.store, "rows", row.row_id, [PayloadAssociation("source_data_ref", digest, True)])
                for row, digest in zip(rows, digests, strict=True)
            )
        )
        reader = SourceBoundPayloadStore(mode=RunMode.REPLAY, source_store=replay.store, current_store=replay.store, source_refs=(ref,))
        assert reader.retrieve(ref) == canonical_json(data).encode()
        case.assert_unchanged("purge", "--yes")
        assert case.store.exists(ref)
        assert reader.retrieve(ref) == canonical_json(data).encode()
        header = case.header("reader")
        assert (header.status, header.run_mode, header.replay_from_run_id) == (RunStatus.RUNNING, RunMode.REPLAY, "origin")
