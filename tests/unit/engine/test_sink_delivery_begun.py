"""The durable COMMIT intent separates a plan from a possible publication."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import MetaData, create_engine, event

from elspeth.contracts import CallType, NodeType
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effect_http import SinkEffectHTTPEnvironment, SinkEffectHTTPPostRequest, SinkEffectHTTPPostResponse
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptRequest, SinkEffectAttemptState, SinkEffectState
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.sink_effect_diagnostics import recover_uncertain_writes
from elspeth.engine.executors.sink import DiversionCounts
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.sinks.database_sink import database_effect_ledger_table
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from elspeth.testing import make_token_info
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, expire_sink_effect_lease, make_recorder_with_run, register_test_node
from tests.unit.engine import test_sink_effect_fresh_member as members
from tests.unit.engine import test_sink_effect_second_look as look
from tests.unit.engine.orchestrator import test_pending_sink_grouping as grouping
from tests.unit.plugins.sinks import test_power_automate_sink as power
from tests.unit.plugins.sinks import test_remote_object_sink_effects as remote


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RecorderSetup]:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield make_recorder_with_run(db=db)


def _commits(setup: RecorderSetup) -> list[tuple[int | None, SinkEffectAttemptState]]:
    return [
        (a.member_ordinal, a.state)
        for a in setup.execution.sink_effects.get_attempts_for_run(setup.run_id)
        if a.action is SinkEffectAttemptAction.COMMIT
    ]


def _cut_before_member_intent(*args: object, **kwargs: object) -> None:
    raise SinkEffectInjectedFault(SinkEffectExecutionSeam.BEFORE_EFFECT)


def test_reopened_replacement_binds_only_the_latest_claims_inspection(setup: RecorderSetup, tmp_path: Path) -> None:
    output = look._csv(tmp_path, "write")
    request = members._request(setup, output.sink.name, output.row, replacing_target=True)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=SinkEffectExecutionSeam.BEFORE_EFFECT)
    output.contradict()
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=SinkEffectExecutionSeam.AFTER_INSPECTION)
    repo = setup.execution.sink_effects
    (reopened,) = repo.get_open_pipeline_effects(setup.run_id)
    assert (reopened.state, reopened.plan_hash, reopened.inspection_attempt_id) == (SinkEffectState.RESERVED, None, None)
    assert _commits(setup) == [(None, SinkEffectAttemptState.RESPONSE_LOST)]
    output.restore()
    result = look._execute(setup, output, request)
    inspections = [a for a in repo.get_attempts(reopened.effect_id) if a.action is SinkEffectAttemptAction.INSPECT]
    assert [a.generation for a in inspections] == [1, reopened.generation, reopened.generation + 1]
    assert result.effect.inspection_attempt_id == inspections[-1].attempt_id
    assert output.writes() == 1


@pytest.mark.parametrize("again", [False, True])
def test_unattempted_append_after_unknown(setup: RecorderSetup, tmp_path: Path, again: bool) -> None:
    output = look._csv(tmp_path, "append")
    request = members._request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=look._CUT_BEFORE_THE_COMMIT)
    (planned,) = setup.execution.sink_effects.get_open_pipeline_effects(setup.run_id)
    output.contradict()
    for _ in range(2):
        with pytest.raises(SinkEffectUnknownError):
            look._execute(setup, output, request)
    output.restore()
    if again:
        with pytest.raises(SinkEffectInjectedFault):
            look._execute(setup, output, request, cut=look._CUT_BEFORE_THE_COMMIT)
    assert _commits(setup) == []
    for _ in range(2):
        effect = look._execute(setup, output, request).effect
        assert (effect.state, effect.plan_hash) == (SinkEffectState.FINALIZED, planned.plan_hash)
        assert (tmp_path / "out.csv").read_text().splitlines() == ["name", "old", "ann"]
    assert _commits(setup) == [(None, SinkEffectAttemptState.RETURNED)]


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("sibling", [False, True])
def test_two_dataverse_matches_then_no_record(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, again: bool, sibling: bool) -> None:
    client = members._AmbiguousDataverseClient()
    client.records["a"] = {"emailaddress1": "a", "fullname": "Ann"}
    sink = members._dataverse_sink(monkeypatch, client)
    node = register_test_node(setup.data_flow, setup.run_id, "sink", node_type=NodeType.SINK, plugin_name=sink.name)
    rows: list[dict[str, object]] = [{"email": "a", "name": "Ann"}]
    if sibling:
        rows.append({"email": "b", "name": "Bob"})
    request = members._batch_request(setup, node, rows)
    token = setup.coordination_token
    coordinator = SinkEffectCoordinator(factory=setup.factory, worker_id=token.worker_id, coordination_token=token)
    for _ in range(2):
        with pytest.raises(SinkEffectUnknownError):
            coordinator.execute(request, sink)
    (planned,) = setup.execution.sink_effects.get_open_pipeline_effects(setup.run_id)
    client.duplicates = False
    client.records["a"]["fullname"] = "Someone else"
    with pytest.raises(SinkEffectUnknownError):
        coordinator.execute(request, sink)
    del client.records["a"]
    if again:
        with monkeypatch.context() as cut:
            cut.setattr(coordinator, "_commit_member", _cut_before_member_intent)
            with pytest.raises(SinkEffectInjectedFault):
                coordinator.execute(request, sink)
    assert client.patch_count_by_key == ({"b": 1} if sibling else {})
    for _ in range(2):
        effect = coordinator.execute(request, sink).effect
        assert (effect.state, effect.plan_hash) == (SinkEffectState.FINALIZED, planned.plan_hash)
        assert client.patch_count_by_key == ({"a": 1, "b": 1} if sibling else {"a": 1})
        assert client.records["a"] == {"emailaddress1": "a", "fullname": "Ann"}


@pytest.mark.parametrize("kind", ["local", "object", "database", "dataverse"])
def test_cut_after_intent_then_contradiction_stays_held(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    output = {
        "local": lambda: look._csv(tmp_path, "append"),
        "object": look._s3,
        "database": lambda: look._database(tmp_path),
        "dataverse": lambda: look._dataverse(monkeypatch),
    }[kind]()
    ordinal = 0 if kind == "dataverse" else None
    node = register_test_node(
        setup.data_flow, setup.run_id, "sink_output_0123456789ab", node_type=NodeType.SINK, plugin_name=output.sink.name
    )
    request = members._batch_request(setup, node, [output.row], first_index=6)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=SinkEffectExecutionSeam.BEFORE_EFFECT)
    assert _commits(setup) == [(ordinal, SinkEffectAttemptState.INTENT)]
    output.contradict()
    with pytest.raises(SinkEffectUnknownError):
        look._execute(setup, output, request)
    output.restore()
    with pytest.raises(SinkEffectUnknownError):
        look._execute(setup, output, request)
    assert _commits(setup) == [(ordinal, SinkEffectAttemptState.RESPONSE_LOST)]
    assert output.writes() == 0
    if kind == "dataverse":
        repo = setup.execution.sink_effects
        (held,) = repo.get_open_pipeline_effects(setup.run_id)
        (member,) = repo.get_members(held.effect_id)
        assert member.member_state is SinkEffectState.IN_FLIGHT
        message = recover_uncertain_writes(setup.db, [held])
        assert message is not None and "Output 'output'" in message and "row 7 " in message


def test_lost_body_and_unusable_spool_leave_independent_output_free_to_finish(setup: RecorderSetup, tmp_path: Path) -> None:
    output = look._s3()
    request = members._request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=SinkEffectExecutionSeam.BEFORE_EFFECT)
    output.contradict()
    with pytest.raises(SinkEffectUnknownError):
        look._execute(setup, output, request)
    output.restore()
    spool = tmp_path / "spool"
    spool.rename(tmp_path / "lost")
    spool.write_text("not a directory")

    independent = look._csv(tmp_path, "append")
    node = register_test_node(setup.data_flow, setup.run_id, "independent", node_type=NodeType.SINK, plugin_name=independent.sink.name)
    other_request = members._batch_request(setup, node, [independent.row], first_index=1)

    def write(*, sink_name: str, **kwargs: object) -> tuple[None, DiversionCounts]:
        if sink_name == "output":
            look._execute(setup, output, request)
        else:
            look._execute(setup, independent, other_request)
        return None, DiversionCounts()

    pending = {name: [(make_token_info(token_id=name), grouping._completed_pending())] for name in ("output", "independent")}
    config = grouping._PipelineConfigFake(
        sinks={name: grouping._SinkFake() for name in pending}, sink_effect_modes=dict.fromkeys(pending, "write")
    )
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as executor:
        executor.return_value.write.side_effect = write
        with pytest.raises(SinkEffectUnknownError) as caught:
            coordinator.write_pending_to_sinks(
                factory=grouping._recorder_factory_fake((("output",),), owners=("node-output",)),
                run_id=setup.run_id,
                config=config,
                ctx=SimpleNamespace(shutdown_event=None),
                counters=ExecutionCounters(),
                pending_tokens=pending,
                sink_id_map={name: f"node-{name}" for name in pending},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )
    assert [write.output for write in caught.value.writes] == ["output"]
    assert [token.token_id for pairs in pending.values() for token, _ in pairs] == ["output"]
    assert output.writes() == 0
    assert independent.writes() == 1


def test_recreated_empty_ledger_cannot_clear_a_lost_write(setup: RecorderSetup, tmp_path: Path) -> None:
    output = look._database(tmp_path)
    request = members._request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    assert output.writes() == 1
    ledger = database_effect_ledger_table(MetaData(), "_elspeth_effects")
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    try:
        ledger.drop(engine)
        with pytest.raises(SinkEffectUnknownError):
            look._execute(setup, output, request)
        ledger.create(engine)
        with pytest.raises(SinkEffectUnknownError):
            look._execute(setup, output, request)
        with engine.connect() as conn:
            assert conn.execute(ledger.select()).first() is None
        assert _commits(setup) == [(None, SinkEffectAttemptState.RESPONSE_LOST)]
        assert output.writes() == 1
    finally:
        engine.dispose()
        output.sink.close()


def _flow_coordinator(
    setup: RecorderSetup, sink: PowerAutomateSink, flow: power._Flow, hook: Callable[[SinkEffectExecutionSeam], None] | None = None
) -> SinkEffectCoordinator:
    return SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
        http_post_factory=members._FlowPostFactory(flow, stable_hash(sink.config)),
        http_environment=SinkEffectHTTPEnvironment(lambda _event: None),
        fault_hook=hook,
    )


def test_cut_after_flow_intent_waits_for_delivery_status(setup: RecorderSetup) -> None:
    sink = inject_write_failure(PowerAutomateSink(power._config()))
    request = members._request(setup, sink.name, {"record_id": "one", "result": "approved"})
    flow = power._Flow()

    def interrupt(seam: SinkEffectExecutionSeam) -> None:
        if seam is SinkEffectExecutionSeam.BEFORE_EFFECT:
            raise SinkEffectInjectedFault(seam)

    with pytest.raises(SinkEffectInjectedFault):
        _flow_coordinator(setup, sink, flow, interrupt).execute(request, sink)
    assert _commits(setup) == [(0, SinkEffectAttemptState.INTENT)]
    flow.state = "unknown"
    for _ in range(2):
        with pytest.raises(SinkEffectUnknownError):
            _flow_coordinator(setup, sink, flow).execute(request, sink)
    assert [body["operation"] for body in flow.requests] == ["status"] * 3
    assert _commits(setup) == [(0, SinkEffectAttemptState.RESPONSE_LOST)]
    flow.state = "not_applied"
    result = _flow_coordinator(setup, sink, flow).execute(request, sink)
    assert result.effect.state is SinkEffectState.FINALIZED
    assert [body["operation"] for body in flow.requests] == ["status"] * 4 + ["write"]
    assert len({body["delivery_id"] for body in flow.requests}) == 1
    assert _commits(setup) == [(0, SinkEffectAttemptState.RESPONSE_LOST), (0, SinkEffectAttemptState.RETURNED)]


@pytest.mark.parametrize("timing", ["earlier_generation", "during_lookup", "stale_worker"])
def test_whole_attempt_covers_a_member_only_if_it_could_begin(setup: RecorderSetup, monkeypatch: pytest.MonkeyPatch, timing: str) -> None:
    client = members._AmbiguousDataverseClient()
    if timing != "stale_worker":
        client.records[members._KEY] = dict(members._EXPECTED_RECORD)
    sink = members._dataverse_sink(monkeypatch, client)
    request = members._request(setup, sink.name, dict(members._ROW))
    token = setup.coordination_token
    coordinator = SinkEffectCoordinator(factory=setup.factory, worker_id=token.worker_id, coordination_token=token)
    if timing == "stale_worker":
        with monkeypatch.context() as cut:
            cut.setattr(coordinator, "_commit_member", _cut_before_member_intent)
            with pytest.raises(SinkEffectInjectedFault):
                coordinator.execute(request, sink)
    else:
        with pytest.raises(SinkEffectUnknownError):
            coordinator.execute(request, sink)
    repo = setup.execution.sink_effects
    (effect,) = repo.get_open_pipeline_effects(setup.run_id)
    whole = SinkEffectAttemptRequest(effect.effect_id, None, effect.generation, SinkEffectAttemptAction.COMMIT, CallType.HTTP, "f" * 64)
    client.records.clear()
    if timing == "during_lookup":
        lookup = sink.reconcile_member_effect

        def concurrent_write(*args: Any, **kwargs: Any) -> Any:
            answer = lookup(*args, **kwargs)
            repo.begin_attempt(whole, coordination_token=token)
            return answer

        monkeypatch.setattr(sink, "reconcile_member_effect", concurrent_write)
        with pytest.raises(SinkEffectUnknownError):
            coordinator.execute(request, sink)
        assert _commits(setup) == [(None, SinkEffectAttemptState.INTENT)]
        assert client.patch_count_by_key == {}
        return
    if timing == "earlier_generation":
        repo.begin_attempt(whole, coordination_token=token)
    expire_sink_effect_lease(setup.db.engine, effect.effect_id)
    lease = repo.takeover_expired(effect.effect_id, owner="next", ttl=timedelta(minutes=5), coordination_token=token)
    assert lease.generation > whole.generation
    resumed = SinkEffectCoordinator(factory=setup.factory, worker_id="next", coordination_token=token)
    if timing == "stale_worker":
        commit = resumed._commit_member

        def race(*args: Any, **kwargs: Any) -> Any:
            with pytest.raises(LandscapeRecordError, match="stale generation"):
                repo.begin_attempt(whole, coordination_token=token)
            return commit(*args, **kwargs)

        monkeypatch.setattr(resumed, "_commit_member", race)
        assert resumed.execute(request, sink).effect.state is SinkEffectState.FINALIZED
        assert _commits(setup) == [(0, SinkEffectAttemptState.RETURNED)]
    else:
        with pytest.raises(SinkEffectUnknownError):
            resumed.execute(request, sink)
        assert _commits(setup) == [(None, SinkEffectAttemptState.RESPONSE_LOST)]
        assert client.patch_count_by_key == {}


def _publication_driver(
    name: str, root: Path, monkeypatch: pytest.MonkeyPatch, observe: Callable[[], None]
) -> tuple[Any, dict[str, object], power._Flow | None]:
    """Observe the destination operation itself. Reads and staging do not publish rows."""
    from elspeth.plugins.sinks.csv_sink import CSVSink
    from elspeth.plugins.sinks.document_sink import DocumentSink
    from elspeth.plugins.sinks.json_sink import JSONSink
    from elspeth.plugins.sinks.text_sink import TextSink

    local = {"csv": CSVSink, "json": JSONSink, "text": TextSink, "document": DocumentSink}
    if name in local:
        target = root / "out.txt"
        options: dict[str, object] = {"path": str(target), "schema": {"mode": "observed"}}
        if name in {"text", "document"}:
            options["field"] = "name"
        replace = os.replace

        def swap(source: Path, dest: Path) -> None:
            if Path(dest) == target:
                observe()
            replace(source, dest)

        monkeypatch.setattr(os, "replace", swap)
        return inject_write_failure(local[name](options)), {"name": "Ann"}, None

    if name == "database":
        output = look._database(root)

        def before_sql(conn: Any, cursor: Any, statement: str, *args: object) -> None:
            if conn.engine.url.database == str(root / "target.db") and statement.startswith("INSERT INTO deals"):
                observe()

        output.sink._ensure_engine_and_metadata_initialized()
        event.listen(output.sink._engine, "before_cursor_execute", before_sql)
        return output.sink, output.row, None

    if name == "aws_s3":
        s3 = remote._S3Store()
        put = s3.put_object

        def send(**kwargs: object) -> dict[str, object]:
            observe()
            return put(**kwargs)

        monkeypatch.setattr(s3, "put_object", send)
        return remote._s3(s3), {"id": 1}, None

    if name == "azure_blob":
        azure = remote._AzureStore()
        upload = azure.blob.upload_blob

        def send_blob(data: object, **kwargs: object) -> dict[str, object]:
            observe()
            return upload(data, **kwargs)

        monkeypatch.setattr(azure.blob, "upload_blob", send_blob)
        return remote._azure(azure), {"id": 1}, None

    if name == "dataverse":
        client = members._TracingDataverseClient()
        upsert = client.upsert

        def send_row(url: str, body: dict[str, object], *, before_send: Callable[[], None]) -> Any:
            def admitted() -> None:
                before_send()
                observe()

            return upsert(url, body, before_send=admitted)

        monkeypatch.setattr(client, "upsert", send_row)
        return members._dataverse_sink(monkeypatch, client), dict(members._ROW), None

    if name == "power_automate":

        class ObservedFlow(power._Flow):
            def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
                if request.json_body["operation"] == "write":
                    observe()
                return super().post_json(request)

        return inject_write_failure(PowerAutomateSink(power._config())), {"record_id": "one", "result": "approved"}, ObservedFlow()
    raise AssertionError(f"Missing publication driver for registered sink {name}")


def test_a_whole_write_begun_during_the_check_stays_uncertain(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check before a commit cannot see a write that another worker begins meanwhile."""
    output = look._csv(tmp_path, "append")
    request = members._request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        look._execute(setup, output, request, cut=look._CUT_BEFORE_THE_COMMIT)
    output.contradict()
    with pytest.raises(SinkEffectUnknownError):
        look._execute(setup, output, request)
    output.restore()
    repo = setup.execution.sink_effects
    (effect,) = repo.get_open_pipeline_effects(setup.run_id)
    check = output.sink.reconcile_effect

    def another_worker_begins(*args: Any, **kwargs: Any) -> Any:
        answer = check(*args, **kwargs)
        (now,) = repo.get_open_pipeline_effects(setup.run_id)
        repo.begin_attempt(
            SinkEffectAttemptRequest(
                effect.effect_id, None, now.generation, SinkEffectAttemptAction.COMMIT, output.sink.effect_call_type, "f" * 64
            ),
            coordination_token=setup.coordination_token,
        )
        return answer

    monkeypatch.setattr(output.sink, "reconcile_effect", another_worker_begins)
    with pytest.raises(SinkEffectUnknownError):
        look._execute(setup, output, request)
    assert _commits(setup) == [(None, SinkEffectAttemptState.INTENT)]
    assert output.writes() == 0


@pytest.mark.parametrize("registered", get_shared_plugin_manager().get_sinks(), ids=lambda cls: cls.name)
def test_commit_is_visible_at_first_publication(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: type[Any]
) -> None:
    seen: list[list[tuple[str, int | None, str]]] = []

    def observe() -> None:
        with closing(sqlite3.connect(tmp_path / "audit.db")) as conn:
            seen.append(conn.execute("SELECT effect_id, member_ordinal, state FROM sink_effect_attempts WHERE action='commit'").fetchall())

    sink, row, flow = _publication_driver(registered.name, tmp_path, monkeypatch, observe)
    assert type(sink) is registered
    request = members._request(setup, sink.name, row)
    token = setup.coordination_token
    coordinator = (
        _flow_coordinator(setup, sink, flow)
        if flow is not None
        else SinkEffectCoordinator(factory=setup.factory, worker_id=token.worker_id, coordination_token=token)
    )
    result = coordinator.execute(request, sink)
    ordinal = 0 if registered.name in {"dataverse", "power_automate"} else None
    assert seen == [[(result.effect.effect_id, ordinal, "intent")]]
    assert result.effect.state is SinkEffectState.FINALIZED
