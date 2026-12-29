"""Looking at a target again never writes a row twice. Exact proof can settle a contradiction."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text, create_engine, func, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.sink_effects import SinkEffectState
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionRequest,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.database_sink import DatabaseSink, database_effect_ledger_table
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, make_landscape_db, make_recorder_with_run
from tests.integration.cli.test_an_earlier_file_never_blocks_a_replacement import _attempts, _die, _release_leases
from tests.unit.engine.test_sink_effect_fresh_member import _dataverse_sink, _request, _TracingDataverseClient
from tests.unit.plugins.sinks import test_remote_object_sink_effects as remote

_CUT_BEFORE_THE_COMMIT = "before the commit is begun"
_CUTS = [_CUT_BEFORE_THE_COMMIT, SinkEffectExecutionSeam.BEFORE_EFFECT, SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN]
_KINDS = ["csv_append", "csv_write", "database", "s3", "dataverse"]


@dataclass
class _Output:
    row: dict[str, object]
    sink: Any
    contradict: Callable[[], object]
    restore: Callable[[], object]
    writes: Callable[[], int]


@pytest.fixture
def setup() -> Iterator[RecorderSetup]:
    with closing(make_landscape_db()) as db:
        yield make_recorder_with_run(db=db)


def _csv(tmp_path: Path, mode: str, *, encoding: str = "utf-8") -> _Output:
    target, aside = tmp_path / "out.csv", tmp_path / "aside.csv"
    target.write_text("name\nold\n", encoding="utf-8")

    def contradict() -> None:
        target.rename(aside)
        target.write_text("name\nother\n", encoding="utf-8")

    policy = "append_or_create" if mode == "append" else None
    options = {"path": str(target), "mode": mode, "encoding": encoding, "schema": {"mode": "observed"}}
    options |= {"collision_policy": policy} if policy else {}
    return _Output(
        {"name": "ann"},
        inject_write_failure(CSVSink(options)),
        contradict,
        lambda: aside.rename(target),
        lambda: target.read_text(encoding="utf-8").split().count("ann"),
    )


def _database(tmp_path: Path) -> _Output:
    path = tmp_path / "target.db"
    metadata = MetaData()
    Table("deals", metadata, Column("id", Integer), Column("customer", Text))
    ledger = database_effect_ledger_table(metadata, "_elspeth_effects")
    engine = create_engine(f"sqlite:///{path}")
    metadata.create_all(engine)
    engine.dispose()

    def run(statement: str) -> list[Any]:
        with closing(sqlite3.connect(path)) as conn, conn:
            return conn.execute(statement).fetchall()

    sink = DatabaseSink(
        {
            "url": f"sqlite:///{path}",
            "table": "deals",
            "if_exists": "append",
            "schema": {"mode": "fixed", "fields": ["id: int", "customer: str"]},
            "effect_ledger": {"table": ledger.name, "schema_version": 1, "permissions": ["select", "insert"]},
        }
    )
    return _Output(
        {"id": 1, "customer": "ann"},
        inject_write_failure(sink),
        lambda: run("ALTER TABLE _elspeth_effects RENAME TO aside"),
        lambda: run("ALTER TABLE aside RENAME TO _elspeth_effects"),
        lambda: int(run("SELECT count(*) FROM deals")[0][0]),
    )


def _s3() -> _Output:
    store = remote._S3Store()
    kept: list[remote._Object | None] = []

    def contradict() -> None:
        kept.append(store.value)
        store.value = remote._Object(b"other", '"other"', {})

    def restore() -> None:
        store.value = kept.pop()

    return _Output({"id": 1}, remote._s3(store), contradict, restore, lambda: sum(r["operation"] == "put" for r in store.requests))


def _dataverse(monkeypatch: pytest.MonkeyPatch) -> _Output:
    client = _TracingDataverseClient()
    key = "a@example.com"
    kept: list[dict[str, dict[str, object]]] = []

    def contradict() -> None:
        kept.append(dict(client.records))
        client.records[key] = {"emailaddress1": key, "fullname": "Somebody Else"}

    def restore() -> None:
        client.records.clear()
        client.records.update(kept.pop())

    return _Output(
        {"email": key, "name": "Ann"},
        _dataverse_sink(monkeypatch, client),
        contradict,
        restore,
        lambda: sum(client.patch_count_by_key.values()),
    )


@pytest.fixture
def output(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Output:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))
    return {
        "csv_append": lambda: _csv(tmp_path, "append"),
        "csv_write": lambda: _csv(tmp_path, "write"),
        "database": lambda: _database(tmp_path),
        "s3": _s3,
        "dataverse": lambda: _dataverse(monkeypatch),
    }[request.param]()


def _execute(setup: RecorderSetup, output: _Output, request: SinkEffectExecutionRequest, *, cut: object = None) -> Any:
    def lose(seam: SinkEffectExecutionSeam) -> None:
        if seam is cut:
            raise SinkEffectInjectedFault(seam)

    coordinator = SinkEffectCoordinator(
        factory=setup.factory,
        worker_id=setup.coordination_token.worker_id,
        coordination_token=setup.coordination_token,
        fault_hook=lose,
    )
    with pytest.MonkeyPatch.context() as patch:
        if cut == _CUT_BEFORE_THE_COMMIT:

            def refuse(*_args: object, **_kwargs: object) -> None:
                raise SinkEffectInjectedFault(SinkEffectExecutionSeam.BEFORE_EFFECT)

            patch.setattr(coordinator, "_commit", refuse)
            patch.setattr(coordinator, "_commit_member", refuse)
        return coordinator.execute(request, output.sink)


@pytest.mark.parametrize("output", _KINDS, indirect=True)
@pytest.mark.parametrize("cut", _CUTS, ids=str)
def test_the_rows_are_written_once_however_often_the_target_is_looked_at(setup: RecorderSetup, output: _Output, cut: object) -> None:
    request = _request(setup, output.sink.name, output.row)
    for _ in range(2):
        with pytest.raises(SinkEffectInjectedFault):
            _execute(setup, output, request, cut=cut)
        if cut is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
            break

    for _ in range(2):
        assert _execute(setup, output, request).effect.state is SinkEffectState.FINALIZED
        assert output.writes() == 1


@pytest.mark.parametrize("output", _KINDS, indirect=True)
def test_a_written_target_needs_exact_proof_after_a_contradiction(setup: RecorderSetup, output: _Output) -> None:
    request = _request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, request, cut=SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
    assert output.writes() == 1

    output.contradict()
    with pytest.raises(SinkEffectUnknownError):
        _execute(setup, output, request)
    with pytest.raises(SinkEffectUnknownError):
        _execute(setup, output, request)
    output.restore()
    assert _execute(setup, output, request).effect.state is SinkEffectState.FINALIZED
    assert output.writes() == 1


@pytest.mark.parametrize("output", [kind for kind in _KINDS if kind != "csv_write"], indirect=True)
def test_an_unwritten_target_that_contradicted_once_stays_refused(setup: RecorderSetup, output: _Output) -> None:
    """Only a file output that replaces whatever it finds goes on; see the tests of the earlier file."""
    request = _request(setup, output.sink.name, output.row)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, request, cut=SinkEffectExecutionSeam.BEFORE_EFFECT)

    output.contradict()
    with pytest.raises(SinkEffectUnknownError):
        _execute(setup, output, request)
    output.restore()
    with pytest.raises(SinkEffectUnknownError):
        _execute(setup, output, request)

    assert output.writes() == 0


# Byte for byte what the later write stages.
_BOB_IS_THERE = b"name\r\nann\r\nbob\r\n"


@pytest.mark.parametrize(
    ("cut", "found", "bobs"),
    [
        (_CUT_BEFORE_THE_COMMIT, _BOB_IS_THERE, 1),
        (SinkEffectExecutionSeam.BEFORE_EFFECT, _BOB_IS_THERE, 1),
        (SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN, _BOB_IS_THERE, 1),
        (_CUT_BEFORE_THE_COMMIT, b"name\nother\n", 0),
        (_CUT_BEFORE_THE_COMMIT, None, 0),
    ],
    ids=["planned-has_its_row", "begun-has_its_row", "swapped_in-has_its_row", "planned-other_rows", "planned-gone"],
)
def test_a_later_write_of_a_replacing_output_is_never_planned_again(
    setup: RecorderSetup, tmp_path: Path, cut: object, found: bytes | None, bobs: int
) -> None:
    """Its plan holds the rows of the write before it, so another target is no longer the file of this run.

    Only the first write may look at a changed target again. A new plan of a
    later one would add its row to whatever the target holds by now.
    """
    target, output = tmp_path / "out.csv", _csv(tmp_path, "write")
    first = _request(setup, output.sink.name, output.row, replacing_target=True)
    assert _execute(setup, output, first).effect.state is SinkEffectState.FINALIZED
    later = _request(setup, output.sink.name, {"name": "bob"}, replacing_target=True, after=first)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, later, cut=cut)
    written, unfinished = setup.factory.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert unfinished.predecessor_effect_id == written.effect_id

    if cut is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
        assert target.read_bytes() == found
    # The new file has the same bytes as the staged one or others, but it is not the file that this run wrote.
    target.rename(tmp_path / "aside.csv")
    if found is not None:
        target.write_bytes(found)
    for _ in range(2):
        with pytest.raises(SinkEffectUnknownError):
            _execute(setup, output, later)
        held = target.read_bytes() if target.exists() else None
        assert held == found
        assert (held or b"").split().count(b"bob") == bobs


def test_a_target_that_changes_after_every_look_is_looked_at_twice_and_then_refused(setup: RecorderSetup, tmp_path: Path) -> None:
    """One new look is the most, so another writer of the same file cannot keep the run busy. The next try goes on."""
    target, output = tmp_path / "out.csv", _csv(tmp_path, "write")
    request = _request(setup, output.sink.name, output.row, replacing_target=True)
    looks = 0

    def interfere(seam: SinkEffectExecutionSeam) -> None:
        nonlocal looks
        if seam is SinkEffectExecutionSeam.AFTER_PLAN_CAS:
            looks += 1
            target.unlink()
            target.write_text(f"name\nother{looks}\n", encoding="utf-8")

    token = setup.coordination_token
    coordinator = SinkEffectCoordinator(factory=setup.factory, worker_id=token.worker_id, coordination_token=token, fault_hook=interfere)
    with pytest.raises(SinkEffectUnknownError):
        coordinator.execute(request, output.sink)
    assert looks == 2
    assert target.read_text(encoding="utf-8").split() == ["name", "other2"]

    assert _execute(setup, output, request).effect.state is SinkEffectState.FINALIZED
    assert target.read_text(encoding="utf-8").split() == ["name", "ann"]


_EARLIER_ROWS = {"refused": "caf\u00e9", "written": "ann"}


def test_a_contradiction_only_calls_for_reinspection_of_its_own_plan(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = _csv(tmp_path, "write")
    request = _request(setup, output.sink.name, output.row, replacing_target=True)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, request, cut=SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    (prior,) = setup.execution.sink_effects.get_open_pipeline_effects(setup.run_id)
    output.contradict()
    checked = []
    inspect = output.sink.effect_needs_new_plan

    def only_old_plan(plan, *, commit_started):
        checked.append(plan.plan_hash)
        return inspect(plan, commit_started=commit_started)

    monkeypatch.setattr(output.sink, "effect_needs_new_plan", only_old_plan)
    finished = _execute(setup, output, request).effect
    assert finished.plan_hash != prior.plan_hash
    assert checked == [prior.plan_hash]
    assert output.writes() == 1


def _cut_behind(setup: RecorderSetup, output: _Output, earlier: tuple[str, ...]) -> SinkEffectExecutionRequest:
    """Finalize one effect for each of ``earlier``, then plan the write of ``bob`` and cut the run there."""
    before = None
    for kind in earlier:
        before = _request(setup, output.sink.name, {"name": _EARLIER_ROWS[kind]}, replacing_target=True, after=before)
        effect = _execute(setup, output, before).effect
        assert effect.state is SinkEffectState.FINALIZED
        (member,) = setup.factory.execution.sink_effects.get_members(effect.effect_id)
        assert member.prepared_disposition == ("diverted" if kind == "refused" else "accepted")
    later = _request(setup, output.sink.name, {"name": "bob"}, replacing_target=True, after=before)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, later, cut=SinkEffectExecutionSeam.AFTER_PLAN_CAS)
    effects = setup.factory.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert [effect.predecessor_effect_id for effect in effects] == [None, *(effect.effect_id for effect in effects[:-1])]
    return later


@pytest.mark.parametrize("found", ["name\nother\n", None], ids=["other_rows", "gone"])
@pytest.mark.parametrize("earlier", [("refused",), ("refused", "refused")], ids="-".join)
def test_a_write_behind_refused_rows_only_is_planned_again(
    setup: RecorderSetup, tmp_path: Path, earlier: tuple[str, ...], found: str | None
) -> None:
    """Refused rows left the target as it was, so this is the first write to it."""
    target, output = tmp_path / "out.csv", _csv(tmp_path, "write", encoding="ascii")
    later = _cut_behind(setup, output, earlier)
    target.unlink()
    if found is not None:
        target.write_text(found, encoding="utf-8")

    for _ in range(2):
        assert _execute(setup, output, later).effect.state is SinkEffectState.FINALIZED
        assert target.read_text(encoding="utf-8").split() == ["name", "bob"]


@pytest.mark.parametrize("found", ["name\nother\n", None], ids=["other_rows", "gone"])
@pytest.mark.parametrize("cut", [SinkEffectExecutionSeam.AFTER_PLAN_CAS, SinkEffectExecutionSeam.BEFORE_EFFECT], ids=str)
def test_a_write_behind_one_that_found_its_own_bytes_is_planned_again(
    setup: RecorderSetup, tmp_path: Path, cut: SinkEffectExecutionSeam, found: str | None
) -> None:
    """This run never wrote the file it found, so it replaces another one too, with the rows of both writes."""
    target, output = tmp_path / "out.csv", _csv(tmp_path, "write")
    # Byte for byte what the first write would write.
    target.write_bytes(b"name\r\nann\r\n")
    first = _request(setup, output.sink.name, output.row, replacing_target=True)
    effect = _execute(setup, output, first).effect
    (member,) = setup.factory.execution.sink_effects.get_members(effect.effect_id)
    (artifact,) = setup.factory.execution.get_artifacts(setup.run_id)
    assert (effect.state, member.prepared_disposition, artifact.publication_performed) == (SinkEffectState.FINALIZED, "accepted", False)
    later = _request(setup, output.sink.name, {"name": "bob"}, replacing_target=True, after=first)
    with pytest.raises(SinkEffectInjectedFault):
        _execute(setup, output, later, cut=cut)
    target.unlink()
    if found is not None:
        target.write_text(found, encoding="utf-8")

    for _ in range(2):
        assert _execute(setup, output, later).effect.state is SinkEffectState.FINALIZED
        assert target.read_text(encoding="utf-8").split() == ["name", "ann", "bob"]


@pytest.mark.parametrize("found", ["name\nother\n", None], ids=["other_rows", "gone"])
@pytest.mark.parametrize("asked", ["coordinator", "repository"])
@pytest.mark.parametrize(
    "earlier",
    [("written",), ("refused", "written"), ("written", "refused"), ("refused", "written", "refused")],
    ids="-".join,
)
def test_a_write_behind_a_written_one_is_never_planned_again(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: tuple[str, ...], asked: str, found: str | None
) -> None:
    """Wherever the refused rows of the output stand. The coordinator does not ask, and the repository refuses."""
    target, output = tmp_path / "out.csv", _csv(tmp_path, "write", encoding="ascii")
    later = _cut_behind(setup, output, earlier)
    target.unlink()
    if found is not None:
        target.write_text(found, encoding="utf-8")
    refusal: tuple[type[Exception], str] = (SinkEffectUnknownError, "It is uncertain whether")
    if asked == "repository":
        monkeypatch.setattr(SinkEffectCoordinator, "_needs_new_plan", lambda *_args: True)
        refusal = (LandscapeRecordError, "only the first pipeline write of a chain")

    for _ in range(2):
        with pytest.raises(refusal[0], match=refusal[1]):
            _execute(setup, output, later)
        assert (target.read_text(encoding="utf-8") if target.exists() else None) == found


def test_an_empty_ledger_after_a_lost_one_does_not_write_the_rows_again(tmp_path: Path) -> None:
    """Command line: the rows are in the table, the ledger that says so is lost, and later an empty one stands in its place."""
    root = tmp_path / "run"
    root.mkdir()
    (root / "in.csv").write_text("id,customer\n1,ann\n2,bob\n", encoding="utf-8")
    metadata = MetaData()
    deals = Table("deals", metadata, Column("id", Integer), Column("customer", Text))
    ledger = database_effect_ledger_table(metadata, "_elspeth_effects")
    target = create_engine(f"sqlite:///{root / 'target.db'}")
    metadata.create_all(target)
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: out
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["id: int", "customer: str"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
sinks:
  out:
    plugin: database
    on_write_failure: discard
    options:
      url: sqlite:///{root / "target.db"}
      table: deals
      schema: {{mode: fixed, fields: ["id: int", "customer: str"]}}
      if_exists: append
      effect_ledger: {{table: _elspeth_effects, schema_version: 1, permissions: [select, insert]}}
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""",
        encoding="utf-8",
    )

    def rows() -> list[tuple[int, str]]:
        with target.connect() as conn:
            return [(row.id, row.customer) for row in conn.execute(select(deals).order_by(deals.c.id))]

    def resume() -> str:
        result = CliRunner().invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])
        _release_leases(root)
        return result.output

    written = [(1, "ann"), (2, "bob")]
    try:
        run_id = _die(root, settings, SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN)
        assert rows() == written
        ledger.drop(target)
        assert "It is uncertain whether" in resume()
        assert _attempts(root)[-1] == ("reconcile", "returned")
        ledger.create(target)

        again = resume()

        assert rows() == written
        assert "It is uncertain whether" in again
        assert "deals" in again and "_elspeth_effects" in again and "rows 1-2" in again
        with target.connect() as conn:
            assert conn.execute(select(func.count()).select_from(ledger)).scalar_one() == 0
    finally:
        target.dispose()
