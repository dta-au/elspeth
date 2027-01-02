"""Payload cut regressions across real owner transactions and filesystem reads."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import Pool

from elspeth.cli_payload import payload_policy
from elspeth.contracts import Determinism, NodeType
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import CallEffect, RunMode, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError as PayloadIntegrityError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.sink_effects import SinkEffectMemberCandidate
from elspeth.core.config import PayloadStoreSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.data_flow.tokens import _TokenEnvelope
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.result_payloads import prepare_aggregation
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import payload_refusals_table, payload_uses_table, token_work_items_table
from elspeth.core.landscape.schema import run_coordination_events_table as events
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import for_claim, for_member
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import PayloadUse, recorded_on, sites_on, write_uses_on
from tests.fixtures.landscape import recorded_read_ordinal
from tests.fixtures.run_payload_admission import WEB_POLICY, finish_run, promoted, staged

_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)
_BLOB = b"borrowed"
_KEY = sha256(_BLOB).hexdigest()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as database:
        yield database


def _graph() -> ExecutionGraph:
    graph = ExecutionGraph()
    for node, kind, plugin in (
        ("src", NodeType.SOURCE, "csv"),
        ("plain", NodeType.SOURCE, "csv"),
        ("read", NodeType.TRANSFORM, "blob_text_expand"),
        ("out", NodeType.TRANSFORM, "identity"),
    ):
        graph.add_node(node, node_type=kind, plugin_name=plugin)
    graph.add_edge("src", "read", label="continue")
    graph.add_edge("out", "read", label="continue")
    from elspeth.contracts.types import NodeID

    graph.set_node_step_map({NodeID("out"): 1})
    return graph


def _start(
    db: LandscapeDB, path: Path, name: str = "run", *, policy: RunPayloadPolicy | None = None, parent: str | None = None
) -> RunPayloadStore:
    stage = staged(db, path, run_id=name, policy=policy, source_run_id=parent)
    leader = promoted(stage, mode=RunMode.REPLAY if parent else RunMode.LIVE)
    store = stage.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(_graph()))
    f = RecorderFactory(db, payload_store=store)
    for node, kind in (("src", NodeType.SOURCE), ("plain", NodeType.SOURCE), ("read", NodeType.TRANSFORM), ("out", NodeType.TRANSFORM)):
        f.data_flow.register_node(
            "csv" if kind == NodeType.SOURCE else "identity",
            kind,
            "1",
            {},
            node_id=node,
            determinism=Determinism.DETERMINISTIC,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=leader,
        )
    return store


def _source(store: RunPayloadStore, i: int = 0, key: str | None = None) -> SourceIngestSpec:
    node = "src" if key else "plain"
    return SourceIngestSpec(
        node,
        recorded_read_ordinal(),
        i,
        i,
        i,
        stable_hash((store.run_id, node, i))[:32],
        f"{store.run_id}-{i}",
        {"blob_ref": key} if key else {"i": i},
    )


def _create(store: RunPayloadStore, i: int = 0, key: str | None = None) -> SourceIngestSpec:
    src = _source(store, i, key)
    leader = store.authority.token
    assert leader
    f = RecorderFactory(store.db, payload_store=store)
    f.data_flow.create_row_with_token(
        src.source_node_id,
        i,
        src.data,
        row_id=src.row_id,
        token_id=src.token_id,
        source_row_index=i,
        ingest_sequence=i,
        coordination_token=leader,
    )
    return src


def _enqueue(store: RunPayloadStore, i: int, key: str | None = None) -> str:
    leader = store.authority.token
    assert leader
    src = _create(store, i)
    scheduler = RecorderFactory(store.db, payload_store=store).scheduler
    data = {"blob_ref": key} if key else {"i": i}
    item = scheduler.enqueue_ready(
        member_token=leader.membership,
        token_id=src.token_id,
        row_id=src.row_id,
        node_id="read" if key else None,
        step_index=1,
        ingest_sequence=i,
        row_payload_json=scheduler.serialize_row_payload(PipelineRow(data, _CONTRACT)),
    )
    return item.work_item_id


def test_resume_before_source_commit_preserves_refusal_and_checks_envelope(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    token = run.authority.token
    assert token
    src = _source(run, key=_KEY)
    RecorderFactory(db, payload_store=run).data_flow.prepare_source_row(coordination_token=token, source=src)
    _start(db, tmp_path, "supplier").store(_BLOB)
    resumed = RunPayloadStore.resume(db, binding=run.binding, token=token, dependencies=run.dependencies)
    repo = RecorderFactory(db, payload_store=resumed).data_flow
    prepared = repo.prepare_source_row(coordination_token=token, source=src)
    assert _KEY not in {u.digest for u in prepared.uses}
    for changed in (replace(src, data={"blob_ref": "b" * 64}), replace(src, ingest_sequence=5)):
        with pytest.raises(AuditIntegrityError):
            repo.prepare_source_row(coordination_token=token, source=changed)


def test_replay_of_replay_preserves_refusals_and_earlier_batch_reader(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    _create(run, key=_KEY)
    _finish(run)
    _start(db, tmp_path, "supplier").store(_BLOB)
    from elspeth.core.replay_payload_store import SourceBoundPayloadStore, collect_source_payload_refs, source_refusals

    for name in ("child", "grandchild"):
        parent = run.run_id
        run = _start(db, tmp_path, name, parent=parent)
        refs = collect_source_payload_refs(RecorderFactory(db, payload_store=run), parent, source_store=run, graph=_graph())
        assert _KEY not in refs.input_refs
        src = _create(run, key=_KEY)
        with db.read_only_connection() as conn:
            assert conn.scalar(select(payload_refusals_table.c.digest).where(payload_refusals_table.c.row_id == src.row_id)) == _KEY
        plugin = SourceBoundPayloadStore(
            mode=RunMode.REPLAY,
            source_store=run,
            current_store=run,
            source_refs=refs.input_refs,
            output_refs=refs.output_refs,
            existence_refs=refs.existence_refs,
            refusals=source_refusals(run, parent, refs.accepted_readers),
        )
        with plugin.reading_rows((src.row_id,), node_id="read"), pytest.raises(PayloadNotFoundError):
            plugin.retrieve(_KEY)
        _finish(run)


def test_cli_continues_abandoned_web_run_with_original_attribution(
    db: LandscapeDB, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from elspeth.core.landscape.schema import runs_table
    from elspeth.core.payload_ledger.member import member_payload_store
    from tests.fixtures.landscape import expire_leader_seat

    supplier = _start(db, tmp_path, "supplier")
    supplier.store(_BLOB)
    foreign = supplier.store(b"other")
    run = _start(db, tmp_path, policy=replace(WEB_POLICY, read_content_hashes=frozenset({_KEY})))
    item_id = _enqueue(run, 0, _KEY)
    expire_leader_seat(db, run.run_id)
    policy = payload_policy(PayloadStoreSettings(), continuation=(db, run.run_id))
    coordination = RecorderFactory(db, payload_store=run).run_coordination
    leader = coordination.acquire_run_leadership(
        run_id=run.run_id, worker_id="new", entry_point="resume", window_seconds=60, payload_binding=run.binding
    )
    resumed = RunPayloadStore.resume(db, binding=run.binding, token=leader, policy=policy, dependencies=run.dependencies)
    with db.read_only_connection() as conn:
        config = conn.execute(select(runs_table.c.config_hash).where(runs_table.c.run_id == run.run_id)).scalar_one()
    member = coordination.admit_follower(
        run_id=run.run_id, worker_id="follower", config_hash=config, window_seconds=60, payload_binding=run.binding
    )
    follower = member_payload_store(db, binding=run.binding, member_token=member, policy=policy, dependencies=run.dependencies)
    scheduler = RecorderFactory(db, payload_store=follower).scheduler
    item = scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=60)
    assert item and item.work_item_id == item_id
    assert PluginPayloadStore(resumed).retrieve(_KEY) == _BLOB
    reader = PluginPayloadStore(follower)
    assert reader.retrieve(_KEY) == _BLOB
    denied = _create(resumed, 1, foreign)
    with reader.reading_rows((denied.row_id,), node_id="read"), pytest.raises(PayloadNotFoundError, match="web interface"):
        reader.retrieve(foreign)
    assert "web interface" in caplog.text
    with pytest.raises(PayloadNotFoundError, match="web interface"):
        reader.retrieve(foreign)
    with pytest.raises(PayloadNotFoundError):
        PluginPayloadStore(RunPayloadStore.resume(db, binding=run.binding, token=leader, policy=WEB_POLICY)).retrieve(_KEY)


def test_rolled_back_supply_is_invisible_until_orderly_settlement(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    leader = run.authority.token
    assert leader
    run.verify([_KEY], content={_KEY: _BLOB})
    with pytest.raises(RuntimeError, match="rollback"), db.write_connection() as conn:
        write_uses_on(conn, run._facts((_KEY,), ()))
        raise RuntimeError("rollback")
    for handle in (run, for_member(run, member_token=leader.membership)):
        with pytest.raises(PayloadNotFoundError):
            PluginPayloadStore(handle).retrieve(_KEY)
    run.settle_staged()
    assert PluginPayloadStore(run).retrieve(_KEY) == _BLOB


@pytest.mark.parametrize("reverse", [False, True])
def test_sibling_outputs_share_only_preparation_supply(db: LandscapeDB, tmp_path: Path, reverse: bool) -> None:
    run = _start(db, tmp_path)
    leader = run.authority.token
    assert leader
    src = _create(run)
    a = _TokenEnvelope.encode({"blob_ref": run.store(_BLOB)}, _CONTRACT)
    b = _TokenEnvelope.encode({"blob_ref": a.digest}, _CONTRACT)
    outputs = (b, a) if reverse else (a, b)
    prepared = prepare_aggregation(
        db,
        run,
        leader,
        batch_id="batch",
        node_id="out",
        token_ids=(src.token_id, src.token_id),
        batch_token_ids=(),
        rows=tuple(o.row for o in outputs),
        payloads=tuple(o.content for o in outputs),
        refs=tuple(o.digest for o in outputs),
    )
    uses = [u for group in prepared.values() for u in group]
    assert sum(u.digest == a.digest for u in uses) == 2
    with pytest.raises(PayloadNotFoundError):
        PluginPayloadStore(run).retrieve(a.digest)
    with db.write_connection() as conn:
        write_uses_on(conn, uses)
    assert PluginPayloadStore(run).retrieve(a.digest) == a.content


@pytest.mark.parametrize("change", [{"ingest_sequence": 7}, {"lineage_path_json": '[["expand", "group", "0"]]'}])
def test_claim_and_restore_reject_changed_ingest_sequence_and_routing(db: LandscapeDB, tmp_path: Path, change: dict[str, object]) -> None:
    run = _start(db, tmp_path)
    first = _enqueue(run, 0)
    second = _enqueue(run, 1)
    leader = run.authority.token
    assert leader
    with db.write_connection() as conn:
        conn.execute(token_work_items_table.update().where(token_work_items_table.c.work_item_id == first).values(**change))
    scheduler = RecorderFactory(db, payload_store=run).scheduler
    if "ingest_sequence" in change:
        # The index now puts the intact item first. Only the chosen item is checked.
        item = scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)
        assert item and item.work_item_id == second
    with pytest.raises(AuditIntegrityError):
        scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)
    from elspeth.core.landscape.scheduler.payloads import SchedulerPayloads

    with db.read_only_connection() as conn:
        rows = conn.execute(select(token_work_items_table).where(token_work_items_table.c.work_item_id == first)).mappings().all()
        assert [r["status"] for r in rows] == ["ready"]
        with pytest.raises(AuditIntegrityError):
            SchedulerPayloads(run).existing_on(conn, rows)


def test_diagnostic_absence_is_missing_but_corruption_and_visibility_are_not(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    src = _create(run)
    repo = RecorderFactory(db, payload_store=run).query
    row = repo.get_row(src.row_id)
    assert row and row.source_data_ref
    ref = row.source_data_ref
    path = run.binding.root / ref[:2] / ref
    assert repo.get_row_data(src.row_id).state == "available"
    path.write_bytes(b"bad")
    with pytest.raises(AuditIntegrityError):
        repo.get_row_data(src.row_id)
    path.unlink()
    assert repo.get_row_data(src.row_id).state == "missing"
    from elspeth.core.payload_ledger.files import PayloadUnavailableError

    leader = run.authority.token
    assert leader
    shared = RunPayloadStore.resume(db, binding=run.binding, token=leader, policy=RunPayloadPolicy.for_storage(shared=True))
    with pytest.raises(PayloadUnavailableError):
        RecorderFactory(db, payload_store=shared).query.get_row_data(src.row_id)


def test_sink_identity_accepts_factory_query(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    src = _create(run)
    members = resolve_sink_effect_members(RecorderFactory(db, payload_store=run), [SinkEffectMemberCandidate(src.token_id, src.data)])
    assert len(members) == 1


def _finish(run: RunPayloadStore) -> None:
    leader = run.authority.token
    assert leader
    factory = RecorderFactory(run.db, payload_store=run)
    for token in factory.query.get_all_tokens_for_run(run.run_id):
        factory.data_flow.record_token_outcome_leader(
            TokenRef(token_id=token.token_id, run_id=run.run_id),
            TerminalOutcome.SUCCESS,
            TerminalPath.FILTER_DROPPED,
            coordination_token=leader,
        )
    finish_run(run)


@contextmanager
def _statements(db: LandscapeDB) -> Iterator[list[str]]:
    statements: list[str] = []

    def watch(conn: object, cursor: object, sql: str, *args: object) -> None:
        statements.append(sql)

    event.listen(db.engine, "before_cursor_execute", watch)
    try:
        yield statements
    finally:
        event.remove(db.engine, "before_cursor_execute", watch)


@pytest.mark.parametrize("key", [None, _KEY])
def test_source_and_initial_claim_sql_budget(db: LandscapeDB, tmp_path: Path, key: str | None) -> None:
    run = _start(db, tmp_path)
    if key:
        run.store(_BLOB)
    leader = run.authority.token
    assert leader
    factory = RecorderFactory(db, payload_store=run)
    for i in range(2):
        src = _source(run, i, key)
        payload = factory.scheduler.serialize_row_payload(PipelineRow(dict(src.data), _CONTRACT))
        with _statements(db) as statements:
            factory.scheduler.queue.ingest_row_with_initial_claim(
                coordination_token=leader,
                source=src,
                data_flow=factory.data_flow,
                execution=factory.execution,
                node_id="read" if key else None,
                step_index=1,
                row_payload_json=payload,
                lease_owner=leader.worker_id,
                lease_seconds=60,
            )
        assert len(statements) == (44 if key else 36)


def test_payload_use_lookup_and_insert_cost_is_bounded(db: LandscapeDB, tmp_path: Path) -> None:
    from elspeth.core.payload_ledger.uses import registered_on

    run = _start(db, tmp_path)

    def use(i: int) -> PayloadUse:
        return PayloadUse(run.binding.namespace, "RUN", run.run_id, "CONTENT", stable_hash(i) + "a" * 64, _KEY)

    with db.write_connection() as conn:
        raw = conn.connection.driver_connection
        assert raw

        def cost(fn: Callable[[], object]) -> int:
            count = 0

            def step() -> int:
                nonlocal count
                count += 1
                return 0

            raw.set_progress_handler(step, 1)
            try:
                fn()
            finally:
                raw.set_progress_handler(None, 0)
            return count

        def prefix(i: int) -> set[PayloadUse]:
            return sites_on(conn, namespace=run.binding.namespace, run_id=run.run_id, prefixes=[use(i).site[:64]])

        def membership() -> None:
            assert run._ledger.plugin_registration_on(conn, "b" * 64, declared=True) == (False, False)
            assert registered_on(conn, run.binding.namespace, [_KEY, "b" * 64], run_id=run.run_id) == {_KEY}

        def measure(n: int) -> tuple[int, ...]:
            write_uses_on(conn, [use(i) for i in range(n)])
            assert prefix(0) == {use(0)} and not prefix(-1)
            assert recorded_on(conn, [use(0)]) == {use(0)}
            membership()
            return (
                cost(membership),
                cost(lambda: prefix(0)),
                cost(lambda: prefix(-1)),
                cost(lambda: recorded_on(conn, [use(0)])),
                cost(lambda: write_uses_on(conn, [use(-n)])),
            )

        assert measure(100) == measure(2500)
        with pytest.raises(IntegrityError):
            write_uses_on(conn, [use(1)._replace(digest="a" * 64)])


def test_receipts_mutex_never_spans_registration_or_eligibility_sql(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path, policy=WEB_POLICY)
    key = run.store(_BLOB)
    observed: list[bool] = []

    def watch(*args: object) -> None:
        observed.append(run._receipts.lock.locked())

    event.listen(db.engine, "before_cursor_execute", watch)
    try:
        assert PluginPayloadStore(run).retrieve(key) == _BLOB
    finally:
        event.remove(db.engine, "before_cursor_execute", watch)
    assert observed and not any(observed)


def _file_events(db: LandscapeDB) -> list[tuple[str, str, str, int | None, str]]:
    e = events.c
    with db.read_only_connection() as conn:
        query = select(e.run_id, e.event_type, e.worker_id, e.leader_epoch, e.context_json).where(e.event_type.startswith("payload_"))
        return list(conn.execute(query.order_by(e.seq)).tuples())


@pytest.mark.parametrize("reader", ["leader", "claim", "replay"])
@pytest.mark.parametrize("kind", ["missing", "damaged"])
def test_file_event_survives_retries_and_resume(db: LandscapeDB, tmp_path: Path, reader: str, kind: str) -> None:
    from elspeth.contracts.errors import RunLeadershipLostError
    from tests.fixtures.landscape import expire_leader_seat

    run = _start(db, tmp_path)
    key = run.store(_BLOB)
    if reader == "replay":
        _finish(run)
        run = _start(db, tmp_path, "child", parent=run.run_id)
    leader = run.authority.token
    assert leader
    context = {"digest": key, "kind": kind}
    if reader == "claim":
        item_id = _enqueue(run, 0, key)
        scheduler = RecorderFactory(db, payload_store=run).scheduler
        item = scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)
        assert item and item.work_item_id == item_id
        port = PluginPayloadStore(for_claim(run, member_token=leader.membership, work_item=item))
        row_id = item.row_id
        context.update(step="read", work_item_id=item_id)
    path = run.binding.root / key[:2] / key
    if kind == "missing":
        path.unlink()
    else:
        path.write_bytes(b"changed")
    error = files.MissingPayloadError if kind == "missing" else PayloadIntegrityError
    for _ in range(2):
        with pytest.raises(error) as caught:
            if reader == "claim":
                with port.reading_rows((row_id,), node_id="read"):
                    port.retrieve(key)
            elif reader == "replay":
                with run.reading_page([key]):
                    run.retrieve(key)
            else:
                run.retrieve(key)
        assert type(caught.value) is error
        ((owner, event_type, worker, epoch, encoded),) = _file_events(db)
        assert (owner, event_type, worker) == (run.run_id, f"payload_{kind}", leader.worker_id)
        assert epoch == (None if reader == "claim" else leader.leader_epoch)
        assert json.loads(encoded) == context
    with pytest.raises(RunLeadershipLostError) as stale, run.reading_page([key]):
        expire_leader_seat(db, run.run_id)
        next_leader = RecorderFactory(db, payload_store=run).run_coordination.acquire_run_leadership(
            run_id=run.run_id, worker_id="next", entry_point="resume", window_seconds=60, payload_binding=run.binding
        )
        run.retrieve(key)
    assert isinstance(stale.value.__cause__, error)
    resumed = RunPayloadStore.resume(db, binding=run.binding, token=next_leader)
    with pytest.raises(error):
        resumed.verify([key])
    assert _file_events(db) == [(owner, event_type, worker, epoch, encoded)]


def test_file_event_only_after_exhausted_shared_lookup(db: LandscapeDB, tmp_path: Path) -> None:
    from elspeth.contracts.errors import PayloadNotYetVisibleError
    from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
    from tests.fixtures.payload_files import SHARED

    run = _start(db, tmp_path, policy=RunPayloadPolicy(reopen_policy=SHARED))
    key = run.store(_BLOB)
    assert run.retrieve_bounded(key, max_bytes=1) is None
    with pytest.raises(PayloadNotFoundError):
        run.retrieve("f" * 64)
    (run.binding.root / key[:2] / key).unlink()
    with pytest.raises(files.MissingPayloadError):
        DiagnosticPayloadStore(db, run.binding.root, run_id=run.run_id).retrieve(key)
    with pytest.raises(files.MissingPayloadError):
        PluginPayloadStore(_start(db, tmp_path, "borrower")).retrieve(key)
    assert not _file_events(db)
    with pytest.raises(PayloadNotYetVisibleError):
        PluginPayloadStore(run).retrieve(key)
    assert [row[1] for row in _file_events(db)] == ["payload_missing"]


@pytest.mark.parametrize("shared", [False, True])
def test_removed_shard_records_missing_file(db: LandscapeDB, tmp_path: Path, shared: bool) -> None:
    from tests.fixtures.payload_files import LOCAL, SHARED

    run = _start(db, tmp_path, policy=RunPayloadPolicy(reopen_policy=SHARED if shared else LOCAL))
    key = run.store(_BLOB)
    shard = run.binding.root / key[:2]
    (shard / key).unlink()
    shard.rmdir()
    with pytest.raises(files.PayloadUnavailableError if shared else files.MissingPayloadError):
        run.retrieve(key)
    ((owner, event_type, _, _, encoded),) = _file_events(db)
    assert (owner, event_type, json.loads(encoded)) == (run.run_id, "payload_missing", {"digest": key, "kind": "missing"})


def test_file_event_each_kind_for_a_follower(db: LandscapeDB, tmp_path: Path) -> None:
    from tests.fixtures.payload_members import _writers

    run, follower, member = _writers(db, tmp_path)
    key = run.store(_BLOB)
    path = run.binding.root / key[:2] / key
    path.unlink()
    with pytest.raises(files.MissingPayloadError):
        follower.verify([key])
    path.mkdir()
    with pytest.raises(PayloadIntegrityError):
        follower.retrieve(key)
    assert [row[1:4] for row in _file_events(db)] == [
        ("payload_missing", member.worker_id, None),
        ("payload_damaged", member.worker_id, None),
    ]


def test_file_event_failure_chains_the_read_error(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    key = run.store(_BLOB)
    (run.binding.root / key[:2] / key).unlink()
    with db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER reject_event BEFORE INSERT ON run_coordination_events BEGIN SELECT RAISE(ABORT, 'failed'); END"
        )
    with pytest.raises(IntegrityError, match="failed") as caught:
        run.retrieve(key)
    assert isinstance(caught.value.__cause__, files.MissingPayloadError)


def test_plugin_read_sql_budget(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    key = run.store(_BLOB)
    other = _start(db, tmp_path, "supplier").store(b"other")
    plugin = PluginPayloadStore(run)
    src = _create(run, key=key)
    with (
        plugin.reading_rows((src.row_id,), node_id="read", state=("state", PipelineRow(dict(src.data), _CONTRACT))),
        _statements(db) as declared,
    ):
        assert plugin.retrieve(key) == _BLOB
    with _statements(db) as first:
        assert plugin.retrieve(other) == b"other"
    with _statements(db) as again:
        assert plugin.retrieve(other) == b"other"
    assert (len(declared), len(first), len(again)) == (9, 21, 8)
    assert not _file_events(db)


@pytest.mark.parametrize("count", [16, 64, 128, 256])
def test_multipart_reads_check_each_part_once_per_scope(
    db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    from elspeth.contracts.call_data import MultipartPart, encode_multipart_form, multipart_min_body_size
    from elspeth.plugins.transforms.web_scrape import _parse_multipart_parts

    graph = _graph()
    graph.add_node(
        "upload", node_type=NodeType.TRANSFORM, plugin_name="web_scrape", config={"method": "POST", "request_multipart_field": "files"}
    )
    graph.add_edge("plain", "upload", label="continue")
    supplier = _start(db, tmp_path, "supplier")
    run = replace(_start(db, tmp_path), dependencies=PayloadDependencyPlan.from_graph(graph))
    leader = run.authority.token
    assert leader
    bodies = [str(i).encode() for i in range(count)]
    data = {
        "files": [
            {"name": "file", "filename": f"{i}.txt", "content_type": "text/plain", "blob_ref": supplier.store(body)}
            for i, body in enumerate(bodies)
        ]
    }
    row, _ = RecorderFactory(db, payload_store=run).data_flow.create_row_with_token(
        "plain", 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    reader = PluginPayloadStore(run)
    payload = PipelineRow(data, _CONTRACT)
    parts = _parse_multipart_parts(payload.to_dict()["files"])
    limit = 1024 * 1024
    remaining = limit - multipart_min_body_size(parts, max_body_bytes=limit)
    blobs = {}
    checked = 0
    validate = MultipartPart.__post_init__

    def counted(part: MultipartPart) -> None:
        nonlocal checked
        checked += 1
        validate(part)

    # Count only the reader's validation, after ingestion and parsing the request.
    with monkeypatch.context() as patch, _statements(db) as sql:
        patch.setattr(MultipartPart, "__post_init__", counted)
        with reader.reading_rows((row.row_id,), node_id="upload", state=("state", payload)):
            for part, body in zip(parts, bodies, strict=True):
                assert part.blob_ref
                result = reader.retrieve_bounded(part.blob_ref, max_bytes=remaining)
                assert result == body
                blobs[part.blob_ref] = result
                remaining -= len(body)
    encode_multipart_form(parts, blobs, max_body_bytes=limit)
    print(f"{count} files: {checked} part checks, {len(sql)} statements")
    assert checked == count
    # Declared reads reuse the row's sites without acquiring independent membership.
    with db.read_only_connection() as conn:
        assert not recorded_on(conn, [PayloadUse(run.binding.namespace, "RUN", run.run_id, "CONTENT", "", key) for key in blobs])


@pytest.mark.parametrize("change", ["row", "node", "no_state"])
def test_declared_file_does_not_carry_over_to_another_scope(db: LandscapeDB, tmp_path: Path, change: str) -> None:
    key = _start(db, tmp_path, "supplier").store(_BLOB)
    run = _start(db, tmp_path)
    src = _create(run, key=key)
    reader = PluginPayloadStore(run)
    state = ("first", PipelineRow(dict(src.data), _CONTRACT))
    membership = PayloadUse(run.binding.namespace, "RUN", run.run_id, "CONTENT", "", key)
    with reader.reading_rows((src.row_id,), node_id="read", state=state):
        assert reader.retrieve(key) == _BLOB
    with db.read_only_connection() as conn:
        assert not recorded_on(conn, [membership])

    # The second read must acquire independent membership. The upstream node
    # sees the downstream declaration in its plan but cannot use it as its own.
    node = "out" if change == "node" else "read"
    if change == "row":
        state = ("first", PipelineRow({"blob_ref": "invalid"}, _CONTRACT))
    with reader.reading_rows((src.row_id,), node_id=node, state=None if change == "no_state" else state):
        assert reader.retrieve(key) == _BLOB
    with db.read_only_connection() as conn:
        assert recorded_on(conn, [membership]) == {membership}


@pytest.mark.parametrize("purpose", ["resume", "export", "reconciliation"])
def test_postgres_takeover_during_member_registration_has_no_lock_cycle(db: LandscapeDB, tmp_path: Path, purpose: str) -> None:
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository

    run = _start(db, tmp_path)
    repo = RunCoordinationRepository(db.engine)
    locks: list[str] = []

    def trace(conn: object, clause: object, *args: object) -> None:
        sql = str(clause)
        if "FOR UPDATE" in sql:
            locks.append(sql.split("FROM ")[1].split()[0])

    event.listen(db.engine, "before_execute", trace)
    try:
        with pytest.raises(NonResumableRunError):
            if purpose == "resume":
                repo.acquire_run_leadership(
                    run_id=run.run_id, worker_id="next", window_seconds=60, entry_point="resume", payload_binding=run.binding
                )
            elif purpose == "export":
                repo.acquire_export_leadership(run_id=run.run_id, worker_id="next", window_seconds=60, payload_binding=run.binding)
            else:
                repo.acquire_reconciliation_leadership(
                    run_id=run.run_id, worker_id="next", window_seconds=60, expected_status=RunStatus.COMPLETED, payload_binding=run.binding
                )
    finally:
        event.remove(db.engine, "before_execute", trace)
    assert locks[:3] == ["run_coordination", "run_workers", "runs"]


@pytest.mark.parametrize("damage", ["hash", "missing", "order", "batch"])
def test_replay_rejects_divergent_coalesce_effect_and_parent_order(db: LandscapeDB, tmp_path: Path, damage: str) -> None:
    from datetime import UTC, datetime

    from elspeth.core.landscape.schema import coalesce_effect_members_table as members
    from elspeth.core.landscape.schema import coalesce_effects_table as effects
    from elspeth.core.landscape.schema import tokens_table as tokens
    from elspeth.core.payload_ledger.uses import site_prefix, site_uses
    from elspeth.core.replay_payload_store import collect_source_payload_refs

    run = _start(db, tmp_path)
    parents = tuple(_create(run, i).token_id for i in range(2))
    row = _TokenEnvelope.encode({"blob_ref": run.store(_BLOB)}, _CONTRACT)
    assert run.dependencies
    manifest = run.dependencies.classify(row.row, node_id="out", after_node=True)
    ref = run.store(row.content)
    now = datetime.now(UTC)
    for i in (2, 3):
        src = _create(run, i)
        name = src.token_id
        prefix = site_prefix(run_id=run.run_id, table="tokens", durable_key=name)
        with db.write_connection() as conn:
            conn.execute(
                tokens.update().where(tokens.c.token_id == name).values(join_group_id=name, token_data_ref=ref, step_in_pipeline=1)
            )
            conn.execute(
                effects.insert().values(
                    effect_id=name,
                    run_id=run.run_id,
                    coalesce_node_id="out",
                    row_id=src.row_id,
                    group_id=name,
                    parent_set_hash=stable_hash(parents),
                    effect_hash=stable_hash({"ordered_parent_ids": parents, "step_in_pipeline": 1, "token_data_ref": ref}),
                    expected_token_data_ref=ref,
                    step_in_pipeline=1,
                    status="completed",
                    result_token_id=name,
                    result_join_group_id=name,
                    created_at=now,
                    completed_at=now,
                )
            )
            for j, parent in enumerate(parents):
                conn.execute(members.insert().values(effect_id=name, run_id=run.run_id, ordinal=j, parent_token_id=parent))
            write_uses_on(
                conn,
                site_uses(
                    namespace=run.binding.namespace, run_id=run.run_id, prefix=prefix, direct=(("token_data_ref", ref),), manifest=manifest
                ),
            )
    _finish(run)
    child = _start(db, tmp_path, "child", parent=run.run_id)
    factory = RecorderFactory(db, payload_store=child)

    def replay() -> None:
        collect_source_payload_refs(factory, run.run_id, source_store=child, graph=_graph())

    with _statements(db) as statements:
        replay()
    if damage == "batch":
        assert sum("FROM coalesce_effects" in sql for sql in statements) == 1
        return
    with db.write_connection() as conn:
        if damage == "hash":
            conn.execute(effects.update().values(effect_hash="0" * 64))
        elif damage == "missing":
            conn.execute(tokens.update().where(tokens.c.token_id == name).values(token_data_ref=None))
        else:
            conn.execute(members.update().where(members.c.ordinal == 1).values(ordinal=4))
    with pytest.raises(AuditIntegrityError):
        replay()


def test_missing_call_files(db: LandscapeDB, tmp_path: Path) -> None:
    from elspeth.contracts.call_data import RawCallPayload
    from elspeth.contracts.enums import CallStatus, CallType

    run = _start(db, tmp_path)
    leader = run.authority.token
    assert leader
    repo = RecorderFactory(db, payload_store=run).execution
    op = repo.begin_operation("plain", "source_load", coordination_token=leader)
    call = repo.record_operation_call(
        op.operation_id,
        CallType.HTTP,
        CallStatus.SUCCESS,
        RawCallPayload({"request": 1}),
        RawCallPayload({"response": 2}),
        effect_class=CallEffect.READS,
        coordination_token=leader,
    )
    for ref, read in ((call.request_ref, repo.get_call_request_data), (call.response_ref, repo.get_call_response_data)):
        assert ref and read(call.call_id).state == "available"
        (run.binding.root / ref[:2] / ref).unlink()
        assert read(call.call_id).state == "missing"


def test_expansion_sibling_output(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    leader = run.authority.token
    assert leader
    src = _create(run)
    first = {"blob_ref": run.store(_BLOB)}
    ref = _TokenEnvelope.encode(first, _CONTRACT).digest
    repo = RecorderFactory(db, payload_store=run).data_flow
    repo.expand_token(
        TokenRef(run_id=run.run_id, token_id=src.token_id),
        src.row_id,
        [{"blob_ref": ref}, first],
        member_token=leader.membership,
        output_contract=_CONTRACT,
        node_id="out",
        step_in_pipeline=1,
    )
    plugin = PluginPayloadStore(run)
    with plugin.reading_rows((src.row_id,), node_id="read"):
        assert plugin.retrieve(ref) == _TokenEnvelope.encode(first, _CONTRACT).content


def test_replay_retains_earlier_batch_site(db: LandscapeDB, tmp_path: Path) -> None:
    from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
    from elspeth.core.payload_ledger.rejections import record_refused_references
    from elspeth.core.replay_payload_store import collect_source_payload_refs

    run = _start(db, tmp_path)
    run.store(_BLOB)
    row = _create(run, key=_KEY)
    late = DependencyRejection("later", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
    record_refused_references(
        run._ledger,
        row_id=row.row_id,
        unreadable={_KEY: (late,)},
        owner_table="aggregation_result_outputs",
        owner_key="batch",
        envelope_sha256="0" * 64,
    )
    _finish(run)
    child = _start(db, tmp_path, "child", parent=run.run_id)
    factory = RecorderFactory(db, payload_store=child)
    collect_source_payload_refs(factory, run.run_id, source_store=child, graph=_graph())
    src = _create(child, key=_KEY)
    plugin = PluginPayloadStore(child)
    with plugin.reading_rows((src.row_id,), node_id="read"):
        assert plugin.retrieve(_KEY) == _BLOB
    with plugin.reading_rows((src.row_id,), node_id=None), pytest.raises(PayloadNotFoundError):
        plugin.retrieve(_KEY)


@pytest.mark.parametrize("status", ["ready", "pending_sink"])
def test_claim_plan(tmp_path: Path, status: str) -> None:
    from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
    from elspeth.core.landscape.scheduler.events import SchedulerEventRecord, SchedulerEventStore
    from tests.fixtures.landscape import RecorderSetup
    from tests.helpers.claim_queue import CLAIM_INDEX, candidate_plan, claimer, seed_waiting_items
    from tests.helpers.sqlite_steps import sqlite_steps

    phase = TokenWorkStatus(status)

    def measure(count: int) -> int:
        with LandscapeDB.in_memory() as database:
            run = _start(database, tmp_path / str(count))
            leader = run.authority.token
            assert leader
            graph = _graph()
            graph.add_node("transform-claim-order", node_type=NodeType.TRANSFORM, plugin_name="identity")
            run = replace(run, dependencies=PayloadDependencyPlan.from_graph(graph))
            setup = RecorderSetup(database, RecorderFactory(database, payload_store=run), run.run_id, "plain", leader)
            # Eight items share sequence zero. Measure beyond that special case.
            expected = seed_waiting_items(setup, count=count + 8, status=phase)
            if phase is TokenWorkStatus.READY:
                # The bulk fixture emits park events but leaves enqueue events to its caller.
                with database.write_connection() as conn:
                    records = [
                        SchedulerEventRecord(
                            event_type=SchedulerEventType.ENQUEUE,
                            run_id=run.run_id,
                            token_id=row.token_id,
                            work_item_id=row.work_item_id,
                            node_id=row.node_id,
                            from_status=None,
                            to_status=phase,
                            from_lease_owner=None,
                            to_lease_owner=None,
                            from_attempt=None,
                            to_attempt=row.attempt,
                            recorded_at=row.created_at,
                        )
                        for row in conn.execute(select(token_work_items_table))
                    ]
                    SchedulerEventStore().record_many(conn, records=records)
            claim = claimer(setup, phase)
            plan = candidate_plan(setup, phase, "EXPLAIN QUERY PLAN")
            assert CLAIM_INDEX[phase] + " " in plan and "TEMP B-TREE" not in plan, plan
            for item_id in expected[1:8]:
                item = claim()
                assert item and item.work_item_id == item_id

            def take_one() -> None:
                item = claim()
                assert item and item.work_item_id == expected[8]

            cost = sqlite_steps(database.engine, take_one)
            print(status, count, cost, plan)
            return cost

    costs = [measure(count) for count in (40, 800, 5000)]
    assert max(costs) <= min(costs) * 1.01, costs


def test_claim_checks_sequence_after_an_earlier_row_has_finished(db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(db, tmp_path)
    done = _create(run)
    earlier = _enqueue(run, 1)
    later = _enqueue(run, 2)
    leader = run.authority.token
    assert leader
    RecorderFactory(db, payload_store=run).data_flow.record_token_outcome_leader(
        TokenRef(token_id=done.token_id, run_id=run.run_id), TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED, coordination_token=leader
    )
    with db.write_connection() as conn:
        conn.execute(token_work_items_table.update().where(token_work_items_table.c.work_item_id == earlier).values(ingest_sequence=7))
    scheduler = RecorderFactory(db, payload_store=run).scheduler
    item = scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)
    assert item and item.work_item_id == later
    with pytest.raises(AuditIntegrityError, match="claim order"):
        scheduler.claim_ready(member_token=leader.membership, lease_owner=leader.worker_id, lease_seconds=60)


def test_a_run_start_records_many_inputs_within_the_bind_budget(tmp_path: Path) -> None:
    def lower(connection: sqlite3.Connection, _record: object) -> None:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

    event.listen(Pool, "connect", lower)
    try:
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
            stage = staged(db, tmp_path)
            digests = {stage.store.store(b"%d" % i) for i in range(200)}
            promoted(stage)
            with db.read_only_connection() as conn:
                recorded = set(conn.scalars(select(payload_uses_table.c.digest).where(payload_uses_table.c.owner_id == stage.run_id)))
        assert recorded == digests
    finally:
        event.remove(Pool, "connect", lower)
