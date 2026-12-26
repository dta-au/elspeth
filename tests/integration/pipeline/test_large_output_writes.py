"""One output write holds every row that waits for it, however many rows that is.

A run hands an output all its rows of one outcome and path in one write. The
audit evidence of that write names each row, so its size follows the row
count. These tests lower the byte limit of the other evidence instead of
writing tens of thousands of rows, and run the real sink executor, the real
sinks and the audit database.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text, create_engine, select, update

from elspeth.contracts import NodeType, PendingOutcome, TerminalOutcome, TerminalPath, TokenInfo
from elspeth.contracts import sink_effects as contract
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.sink_effect_http import SinkEffectHTTPPostRequest, SinkEffectHTTPPostResponse
from elspeth.contracts.sink_effects import (
    SinkEffectAttemptAction,
    SinkEffectAttemptState,
    SinkEffectExecutionPurpose,
    SinkEffectRuntimeBinding,
    SinkEffectState,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.engine.executors.sink import DiversionCounts, SinkExecutor
from elspeth.engine.executors.sink_effects import SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClientError, DataversePageResponse
from elspeth.plugins.infrastructure.power_automate import PROTOCOL
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from elspeth.plugins.sinks.dataverse import DataverseSink
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sinks.power_automate import PowerAutomateSink
from elspeth.plugins.sinks.text_sink import TextSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, expire_sink_effect_lease, register_test_node
from tests.fixtures.sink_effects import required_fields_promised_to
from tests.integration.pipeline.test_csv_audit_context import _new_run, _reopen
from tests.integration.pipeline.test_csv_required_row_retention import _context, _tokens
from tests.unit.engine.test_sink_effect_fresh_member import _FlowPostFactory
from tests.unit.plugins.sinks import test_dataverse_sink as dataverse
from tests.unit.plugins.sinks import test_power_automate_sink as power_automate

_ACCEPTED = PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW)
_GATED = PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.GATE_ROUTED)
# Above every other piece of evidence of these sinks, below the lists of
# _MANY_ACCEPTED accepted rows and below the lists of _MANY_REFUSED refused ones.
_LOWERED_LIMIT = 1_024
_MANY_ACCEPTED = 300
_MANY_REFUSED = 20


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[RecorderSetup]:
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield _new_run(db, tmp_path / "payloads", "worker-a")


@pytest.fixture
def lowered_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract, "_SINK_EFFECT_EVIDENCE_MAX_BYTES", _LOWERED_LIMIT)


def _write(
    setup: RecorderSetup,
    sink: BaseSink,
    tokens: list[TokenInfo],
    *,
    pending: PendingOutcome = _ACCEPTED,
    effect_mode: str = "write",
    worker: str = "worker-a",
    fault: Callable[[SinkEffectExecutionSeam], None] | None = None,
    bindings: Mapping[str, Any] | None = None,
) -> DiversionCounts:
    executor = SinkExecutor(
        setup.execution,
        setup.data_flow,
        SpanFactory(),
        setup.run_id,
        factory=setup.factory,
        worker_id=worker,
        coordination_token=setup.coordination_token,
        sink_effect_fault_hook=fault,
        sink_effect_bindings=bindings,
        declared_input_proof=required_fields_promised_to(sink),
    )
    _, counts = executor.write(
        sink,
        tokens,
        _context(setup, sink),
        1,
        sink_name="out",
        pending_outcome=pending,
        effect_mode=effect_mode,
        join_group_id_by_token={token.token_id: None for token in tokens},
        error_hash_by_token={token.token_id: pending.error_hash for token in tokens},
    )
    return counts


def _registered(setup: RecorderSetup, sink: BaseSink) -> BaseSink:
    inject_write_failure(sink)
    sink.node_id = register_test_node(setup.data_flow, setup.run_id, "out", node_type=NodeType.SINK, plugin_name=sink.name)
    return sink


def _cut_at(seam: SinkEffectExecutionSeam, *, occurrence: int = 1) -> Callable[[SinkEffectExecutionSeam], None]:
    seen = 0

    def fault(actual: SinkEffectExecutionSeam) -> None:
        nonlocal seen
        if actual is seam:
            seen += 1
            if seen == occurrence:
                raise SinkEffectInjectedFault(actual)

    return fault


def _after_the_process_died(setup: RecorderSetup, root: Path) -> RecorderSetup:
    """The run as its next process finds it, with the dead process's lease run out."""
    with setup.db.engine.begin() as connection:
        leased = tuple(
            connection.execute(select(sink_effects_table.c.effect_id).where(sink_effects_table.c.lease_expires_at.is_not(None))).scalars()
        )
    for effect_id in leased:
        expire_sink_effect_lease(setup.db.engine, effect_id)
    return _reopen(setup, root)


def _database_sink(tmp_path: Path) -> DatabaseSink:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    engine = create_engine(url)
    metadata = MetaData()
    Table("output", metadata, Column("id", Integer), Column("text", Text))
    database_effect_ledger_table(metadata, "_elspeth_sink_effects")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "create trigger refuse_odd before insert on output when new.text = 'refuse' begin select raise(abort, 'refused'); end"
        )
    engine.dispose()
    return DatabaseSink(
        {
            "url": url,
            "table": "output",
            "schema": {"mode": "observed"},
            "if_exists": "append",
            "effect_ledger": {"table": "_elspeth_sink_effects", "schema_version": 1, "permissions": ["select", "insert"]},
        }
    )


def _file_options(target: Path) -> dict[str, Any]:
    return {"path": str(target), "schema": {"mode": "observed"}, "collision_policy": "auto_increment"}


def _database_ids(tmp_path: Path) -> list[int]:
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    with engine.connect() as connection:
        ids = [row[0] for row in connection.exec_driver_sql("select id from output order by rowid")]
    engine.dispose()
    return ids


def _file_ids(tmp_path: Path, name: str) -> list[int]:
    text = (tmp_path / name).read_text()
    if name.endswith(".jsonl"):
        return [json.loads(line)["id"] for line in text.splitlines()]
    if name.endswith(".csv"):
        return [int(line.split(",")[0]) for line in text.splitlines()[1:]]
    return [int(line) for line in text.splitlines()]


_OUTPUTS: dict[str, tuple[Callable[[Path], BaseSink], Callable[[Path], list[int]]]] = {
    "csv": (lambda root: CSVSink(_file_options(root / "out.csv")), lambda root: _file_ids(root, "out.csv")),
    "jsonl": (
        lambda root: JSONSink({**_file_options(root / "out.jsonl"), "format": "jsonl"}),
        lambda root: _file_ids(root, "out.jsonl"),
    ),
    "text": (lambda root: TextSink({**_file_options(root / "out.txt"), "field": "text"}), lambda root: _file_ids(root, "out.txt")),
    "database": (_database_sink, _database_ids),
}


def _rows_for(output: str, count: int, *, refused: frozenset[int] = frozenset()) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(count):
        if index not in refused:
            rows.append({"id": index, "text": str(index)})
        elif output == "csv":
            rows.append({"id": index, "text": str(index), "extra": 1})
        elif output == "text":
            rows.append({"id": index, "text": "two\nlines"})
        else:
            rows.append({"id": index, "text": "refuse"})
    return rows


@pytest.mark.parametrize("output", _OUTPUTS)
def test_accepted_rows_of_one_write_are_not_limited_by_evidence_bytes(
    setup: RecorderSetup, tmp_path: Path, lowered_limit: None, output: str
) -> None:
    make, written = _OUTPUTS[output]
    tokens = _tokens(setup, _rows_for(output, _MANY_ACCEPTED))
    assert len(canonical_json(list(range(_MANY_ACCEPTED)))) > _LOWERED_LIMIT

    counts = _write(setup, _registered(setup, make(tmp_path)), tokens)

    assert counts.total == 0
    assert written(tmp_path) == list(range(_MANY_ACCEPTED))
    (effect,) = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert effect.state is SinkEffectState.FINALIZED
    assert len(setup.execution.sink_effects.get_members(effect.effect_id)) == _MANY_ACCEPTED


@pytest.mark.parametrize("output", ["csv", "text", "database"])
def test_refused_rows_of_one_write_are_not_limited_by_evidence_bytes(
    setup: RecorderSetup, tmp_path: Path, lowered_limit: None, output: str
) -> None:
    make, written = _OUTPUTS[output]
    refused = frozenset(range(1, 1 + _MANY_REFUSED))
    total = _MANY_REFUSED + 5
    tokens = _tokens(setup, _rows_for(output, total, refused=refused))

    counts = _write(setup, _registered(setup, make(tmp_path)), tokens)

    assert counts.total == len(refused)
    assert written(tmp_path) == [index for index in range(total) if index not in refused]
    for index, token in enumerate(tokens):
        recorded = setup.data_flow.get_token_outcome(token.token_id)
        assert recorded is not None and recorded.completed
        assert (recorded.path is TerminalPath.SINK_DISCARDED) is (index in refused)


_SEAMS = [
    SinkEffectExecutionSeam.AFTER_RESERVATION,
    SinkEffectExecutionSeam.AFTER_PLAN_CAS,
    SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN,
    SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE,
    SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE,
]


@pytest.mark.parametrize("seam", _SEAMS, ids=[seam.value for seam in _SEAMS])
@pytest.mark.parametrize("output", ["csv", "database"])
def test_a_large_write_cut_in_the_second_of_two_writes_resumes_with_each_row_once(
    setup: RecorderSetup, tmp_path: Path, lowered_limit: None, output: str, seam: SinkEffectExecutionSeam
) -> None:
    """The output's first write is complete, its second is cut; then the run resumes with every row."""
    make, written = _OUTPUTS[output]
    before = 4
    refused = frozenset(range(before + 1, before + 1 + _MANY_REFUSED))
    total = before + _MANY_REFUSED + 4
    tokens = _tokens(setup, _rows_for(output, total, refused=refused))
    first, second = tokens[:before], tokens[before:]
    sink = _registered(setup, make(tmp_path))
    _write(setup, sink, first)

    with pytest.raises(SinkEffectInjectedFault):
        _write(setup, sink, second, pending=_GATED, fault=_cut_at(seam))

    recovered = _after_the_process_died(setup, tmp_path / "payloads")
    fresh = inject_write_failure(type(sink)(dict(sink.config)))
    fresh.node_id = sink.node_id
    mode = type(fresh)._resolve_sink_effect_mode(dict(fresh.config), purpose=SinkEffectExecutionPurpose.RESUME)
    assert mode is not None
    fresh.configure_for_resume()
    _write(recovered, fresh, first, effect_mode=mode.value, worker="worker-b")
    counts = _write(recovered, fresh, second, pending=_GATED, effect_mode=mode.value, worker="worker-b")

    assert counts.total == len(refused)
    assert written(tmp_path) == [index for index in range(total) if index not in refused]
    effects = recovered.execution.sink_effects.get_effects_for_run(recovered.run_id)
    assert [effect.state for effect in effects] == [SinkEffectState.FINALIZED] * 2


def test_a_finished_write_can_be_revisited_for_its_refused_rows_alone(setup: RecorderSetup, tmp_path: Path) -> None:
    """A resume may hold only the refused rows of a finished write: the others need no more work."""
    refused = frozenset({1, 3, 4})
    tokens = _tokens(setup, _rows_for("csv", 6, refused=refused))
    sink = _registered(setup, CSVSink(_file_options(tmp_path / "out.csv")))
    with pytest.raises(SinkEffectInjectedFault):
        _write(setup, sink, tokens, fault=_cut_at(SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE))

    recovered = _after_the_process_died(setup, tmp_path / "payloads")
    counts = _write(recovered, sink, [tokens[index] for index in sorted(refused)], worker="worker-b")

    assert counts.total == len(refused)
    assert _file_ids(tmp_path, "out.csv") == [0, 2, 5]


@pytest.mark.parametrize(
    ("ordinals", "message"),
    [([0, 1], "does not name exactly the effect's members"), ([0, 1, 1], "incomplete or divergent")],
    ids=["fewer-members", "a-repeated-row"],
)
def test_a_stored_plan_that_does_not_name_its_own_members_is_refused(
    setup: RecorderSetup, tmp_path: Path, ordinals: list[int], message: str
) -> None:
    tokens = _tokens(setup, _rows_for("csv", 3))
    sink = _registered(setup, CSVSink(_file_options(tmp_path / "out.csv")))
    _write(setup, sink, tokens)
    (effect,) = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert effect.plan_json is not None
    plan = json.loads(effect.plan_json)
    assert plan["safe_evidence"]["accepted_ordinals"] == [0, 1, 2]
    plan["safe_evidence"]["accepted_ordinals"] = ordinals
    with setup.db.engine.begin() as connection:
        connection.execute(
            update(sink_effects_table).where(sink_effects_table.c.effect_id == effect.effect_id).values(plan_json=canonical_json(plan))
        )

    with pytest.raises(LandscapeRecordError, match=message):
        _write(setup, sink, tokens)


class _DataverseTable(dataverse._RecoverableDataverseClient):
    """The Dataverse table in memory; it rejects the keys in ``rejected``."""

    def __init__(self, rejected: frozenset[str] = frozenset()) -> None:
        super().__init__()
        self.rejected = rejected

    def upsert(self, url: str, body: dict[str, object], *, before_send: Callable[[], None]) -> DataversePageResponse:
        if self._key(url) in self.rejected:
            before_send()
            raise DataverseClientError("rejected", retryable=False, status_code=400, error_category="row_data_error")
        return super().upsert(url, body, before_send=before_send)


@pytest.mark.parametrize("cut_after", [1, 4])
@pytest.mark.parametrize("last", ["f", "bad"], ids=["last-row-accepted", "last-row-rejected"])
def test_a_dataverse_write_cut_after_some_rows_sends_each_row_once(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut_after: int, last: str
) -> None:
    keys = ["a", "b", "a", "c", "d", "b", "e", *(("bad", "f") if last == "f" else ("f", "bad"))]
    repeated = [2, 5]
    rejected = keys.index("bad")
    tokens = _tokens(setup, [{"email": key, "name": f"row {index}"} for index, key in enumerate(keys)])
    table = _DataverseTable(frozenset({"bad"}))
    sink = _registered(setup, DataverseSink(dataverse._config(auth={"method": "managed_identity"})))
    monkeypatch.setattr(sink, "_client", table)
    with pytest.raises(SinkEffectInjectedFault):
        _write(
            setup,
            sink,
            tokens,
            effect_mode="upsert",
            fault=_cut_at(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, occurrence=cut_after),
        )
    assert sum(table.patch_count_by_key.values()) == cut_after
    (cut,) = setup.execution.sink_effects.get_effects_for_run(setup.run_id)

    recovered = _after_the_process_died(setup, tmp_path / "payloads")
    fresh = inject_write_failure(DataverseSink(dataverse._config(auth={"method": "managed_identity"})))
    fresh.node_id = sink.node_id
    monkeypatch.setattr(fresh, "_client", table)
    counts = _write(recovered, fresh, tokens, effect_mode="upsert", worker="worker-b")

    # The first row of each key was sent, once; the refused rows are those the first process refused.
    assert table.patch_count_by_key == dict.fromkeys(("a", "b", "c", "d", "e", "f"), 1)
    assert {key: record["fullname"] for key, record in table.records.items()} == {
        "a": "row 0",
        "b": "row 1",
        "c": "row 3",
        "d": "row 4",
        "e": "row 6",
        "f": f"row {keys.index('f')}",
    }
    assert counts.total == len(repeated) + 1
    (effect,) = recovered.execution.sink_effects.get_effects_for_run(recovered.run_id)
    assert effect.effect_id == cut.effect_id and effect.plan_json == cut.plan_json
    assert effect.state is SinkEffectState.FINALIZED
    members = recovered.execution.sink_effects.get_members(effect.effect_id)
    assert [member.ordinal for member in members if member.prepared_disposition == "diverted"] == [*repeated, rejected]
    _assert_each_record_names_its_own_row(recovered, effect.effect_id, sent=[0, 1, 3, 4, 6, 7, 8])


class _FlowTable(power_automate._Flow):
    """A flow that remembers each delivery, as the documented flow does."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: Counter[object] = Counter()

    def post_json(self, request: SinkEffectHTTPPostRequest) -> SinkEffectHTTPPostResponse:
        body = deep_thaw(request.json_body)
        assert isinstance(body, dict) and body["protocol"] == PROTOCOL
        self.state = "applied" if self.writes[body["delivery_id"]] else "not_applied"
        if body["operation"] == "write":
            self.writes[body["delivery_id"]] += 1
        return super().post_json(request)


@pytest.mark.parametrize("cut_after", [1, 4])
def test_a_power_automate_write_cut_after_some_rows_sends_each_row_once(setup: RecorderSetup, tmp_path: Path, cut_after: int) -> None:
    count = 7
    tokens = _tokens(setup, [{"record_id": str(index), "result": "approved"} for index in range(count)])
    flow = _FlowTable()

    def bound(sink: BaseSink) -> dict[str, SinkEffectRuntimeBinding]:
        fingerprint = stable_hash(sink.config)
        return {
            "out": SinkEffectRuntimeBinding(
                sink_name="out",
                sink=sink,
                sink_type=type(sink),
                config_fingerprint=fingerprint,
                purpose=SinkEffectExecutionPurpose.FRESH,
                effect_mode=None,
                http_post_factory=_FlowPostFactory(flow, fingerprint),
            )
        }

    sink = _registered(setup, PowerAutomateSink(power_automate._config()))
    with pytest.raises(SinkEffectInjectedFault):
        _write(
            setup,
            sink,
            tokens,
            bindings=bound(sink),
            fault=_cut_at(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, occurrence=cut_after),
        )
    assert sum(flow.writes.values()) == cut_after

    recovered = _after_the_process_died(setup, tmp_path / "payloads")
    fresh = inject_write_failure(PowerAutomateSink(power_automate._config()))
    fresh.node_id = sink.node_id
    counts = _write(recovered, fresh, tokens, bindings=bound(fresh), worker="worker-b")

    assert counts.total == 0
    assert len(flow.writes) == count and set(flow.writes.values()) == {1}
    (effect,) = recovered.execution.sink_effects.get_effects_for_run(recovered.run_id)
    assert effect.state is SinkEffectState.FINALIZED
    _assert_each_record_names_its_own_row(recovered, effect.effect_id, sent=list(range(count)))


def _assert_each_record_names_its_own_row(setup: RecorderSetup, effect_id: str, *, sent: list[int]) -> None:
    """A per-row commit record names one row, whatever the write's size is."""
    records = [
        attempt
        for attempt in setup.execution.sink_effects.get_attempts(effect_id)
        if attempt.action is SinkEffectAttemptAction.COMMIT and attempt.state is SinkEffectAttemptState.RETURNED
    ]
    named = []
    for attempt in records:
        assert attempt.evidence_json is not None
        result = json.loads(attempt.evidence_json)
        assert [*result["accepted_ordinals"], *result["diverted_ordinals"]] == [attempt.member_ordinal]
        named.append(attempt.member_ordinal)
    assert set(named) <= set(sent) and len(named) == len(set(named))
