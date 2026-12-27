"""A real JSONL source quarantines one rejected row and delivers its neighbours."""

import csv
import json
import threading
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus, SourceRow
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError, VerificationMismatchError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    node_states_table,
    routing_events_table,
    rows_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.source_replay import AuditedSource, _verified_reading, prepare_audited_sources
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline import quarantine_resume_matrix as matrix
from tests.integration.pipeline.orchestrator.test_quarantine_routing import QuarantineSource
from tests.integration.pipeline.test_file_source_midstream_resume import _StopAfterTwo

_GOOD = [{"id": 1, "line": "a"}, {"id": 2, "line": "b"}]
_KEY = "__quarantine_substitutions"
_SURROGATE = r"'\ud800'"
_FIXED = {"mode": "fixed", "fields": ["id: int", "line: str"]}


def test_M3_bad_header_quarantine(tmp_path):
    _assert_quarantined_row(tmp_path, {"id": "bad", "\ud800": "x"}, {"_raw": None}, "", "dict", r"invalid keys: #2 '\ud800'")


def _lines(rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


@pytest.mark.parametrize(
    ("raw", "stored", "path", "name", "description"),
    [
        ({"id": "\ud800", "line": "x"}, {"id": None, "line": "x"}, "/id", "str", _SURROGATE),
        ({"id": "bad", "n": 2**60}, {"id": "bad", "n": None}, "/n", "int", str(2**60)),
        # The empty header makes JSONSource yield the original object before header normalization.
        ({"": 0, _KEY: [{"path": "/fake"}], "n": 2**60}, {"": 0, _KEY: [{"path": "/fake"}], "n": None}, "/n", "int", str(2**60)),
        ("\ud800", {"_raw": None}, "", "str", _SURROGATE),
    ],
    ids=["M1", "M5", "collision", "scalar"],
)
def test_quarantined_row(tmp_path: Path, raw, stored, path, name, description):
    _assert_quarantined_row(tmp_path, raw, stored, path, name, description)


def _quarantine_reasons(conn, payloads):
    stmt = (
        select(rows_table.c.source_row_index, routing_events_table.c.reason_ref)
        .join(tokens_table, tokens_table.c.row_id == rows_table.c.row_id)
        .join(node_states_table, node_states_table.c.token_id == tokens_table.c.token_id)
        .join(routing_events_table, routing_events_table.c.state_id == node_states_table.c.state_id)
        .where(node_states_table.c.step_index == 0)
        .order_by(rows_table.c.source_row_index)
    )
    return [(index, json.loads(payloads.retrieve(ref))) for index, ref in conn.execute(stmt)]


def _assert_quarantined_row(tmp_path, raw, stored, path, name, description):
    input_path = tmp_path / "rows.jsonl"
    input_path.write_text(_lines([_GOOD[0], raw, _GOOD[1]]), encoding="utf-8")
    source = JSONSource({"path": str(input_path), "format": "jsonl", "schema": _FIXED, "on_validation_failure": "bad"})
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    payloads = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=payloads)
        assert run.status is RunStatus.COMPLETED_WITH_FAILURES
        assert good.results == _GOOD
        assert bad.results == [stored]
        with db.connection() as conn:
            (decision,) = _quarantine_reasons(conn, payloads)
            assert decision[0] == 1
            assert decision[1]["substitutions"] == [{"path": path, "type": "builtins." + name, "repr": description}]
            ref = conn.execute(select(rows_table.c.source_data_ref).where(rows_table.c.source_row_index == 1)).scalar_one()
            statuses = list(conn.execute(select(token_work_items_table.c.status)).scalars())
        assert json.loads(payloads.retrieve(ref)) == stored
        assert statuses and set(statuses) == {TokenWorkStatus.TERMINAL.value}
        if path == "/id":
            with pytest.raises(AuditIntegrityError, match="noncanonical evidence"):
                prepare_audited_sources(RecorderFactory(db, payload_store=payloads), run.run_id, config.sources)


@pytest.mark.parametrize("substituted", [False, True], ids=["clean", "M1"])
def test_replay(tmp_path: Path, substituted: bool):
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    rows = [_GOOD[0], {"id": "\ud800", "line": "x"}, _GOOD[1]] if substituted else _GOOD
    kind = matrix.QuarantineKind("input.jsonl", _lines(rows), "json", {"format": "jsonl", "schema": _FIXED})
    settings = matrix.write_settings(tmp_path, kind, url)
    config = yaml.safe_load(settings.read_text())
    config["concurrency"] = {"max_workers": 1}
    settings.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    live = runner.invoke(app, ["run", "-s", str(settings), "--execute"])
    assert live.exit_code == (1 if substituted else 0), live.output
    with LandscapeDB.from_url(url, create_tables=False) as db:
        run_id = matrix.run_id_of(db)
    config = yaml.safe_load(settings.read_text())
    config.update(run_mode="replay", replay_from=run_id)
    settings.write_text(yaml.safe_dump(config))
    replay = runner.invoke(app, ["run", "-s", str(settings), "--execute"])
    if substituted:
        assert replay.exit_code != 0
        assert "noncanonical evidence" in replay.output
    else:
        assert replay.exit_code == 0, replay.output
    assert [json.loads(line) for line in (tmp_path / "out/out.jsonl").read_text().splitlines()] == _GOOD


def test_M4_valid_row_with_invalid_text(tmp_path):
    _assert_quarantined_row(tmp_path, {"id": 3, "line": "\ud800"}, {"id": 3, "line": None}, "/line", "str", _SURROGATE)


def test_snapshot_resume_with_substituted_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    raw = {"id": "\ud800", "line": "x"}
    kind = matrix.QuarantineKind(
        "input.jsonl",
        _lines([*_GOOD, raw, {"id": 3, "line": "c"}]),
        "json",
        {"format": "jsonl", "schema": _FIXED, "snapshot_for_resume": True},
    )
    settings = matrix.write_settings(tmp_path, kind, url)
    window = matrix.WINDOWS["W1"]
    matrix.crash_run(settings, url, window, process_death=False, monkeypatch=monkeypatch)
    with LandscapeDB.from_url(url, create_tables=False) as db:
        image = matrix.assert_crash_image(tmp_path, db, window)
        matrix.lapse_crashed_leases(db, image.run_id, seat=False)
        (tmp_path / "input.jsonl").write_text(_lines([{"id": 999, "line": "replacement"}]))
        result = matrix.resume(settings, image.run_id)
        matrix.assert_resumed_correctly(tmp_path, db, kind, image, result)
    assert json.loads((tmp_path / "bad/bad.jsonl").read_text()) == {
        "id": None,
        "line": "x",
    }


@pytest.mark.parametrize(
    "line,stored,path_in_row,kind,description",
    [
        pytest.param(json.dumps({"id": "\ud800", "line": "x"}), {"id": None, "line": "x"}, "/id", "str", _SURROGATE, id="surrogate"),
        pytest.param('{"id":1e999,"line":"x"}', {"id": None, "line": "x"}, "/id", "float", "inf", id="overflow"),
        pytest.param("-1e999", {"_raw": None}, "", "float", "-inf", id="scalar"),
        pytest.param("[1e999]", {"_raw": [None]}, "/0", "float", "inf", id="array"),
    ],
)
def test_resume_ingests_rejected_row_from_unread_snapshot_suffix(tmp_path: Path, line, stored, path_in_row, kind, description):
    path = tmp_path / "input.jsonl"
    path.write_text(_lines(_GOOD[:1]) + line + "\n" + _lines(_GOOD[1:]))
    options = {"path": str(path), "schema": _FIXED, "format": "jsonl", "on_validation_failure": "bad", "snapshot_for_resume": True}
    good, bad = CollectSink("good"), CollectSink("bad")
    stopped = threading.Event()

    def pipeline(stop_at: int) -> PipelineConfig:
        return PipelineConfig(
            sources={"primary": as_source(JSONSource(options))},
            transforms=[as_transform(_StopAfterTwo(stopped, stop_at=stop_at))],
            sinks={"good": as_sink(good), "bad": as_sink(bad)},
        )

    store = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        checkpoints = CheckpointManager(db)
        orchestrator = Orchestrator(
            db,
            checkpoint_manager=checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )
        config = pipeline(1)
        graph = build_production_graph(config)
        with pytest.raises(GracefulShutdownError) as stop:
            orchestrator.run(config, graph=graph, payload_store=store, shutdown_event=stopped)
        assert good.results == _GOOD[:1]
        assert bad.results == []
        path.unlink()
        stopped.clear()
        config = pipeline(10)
        graph = build_production_graph(config)
        point = RecoveryManager(db, checkpoints).get_resume_point(stop.value.run_id, graph)
        result = orchestrator.resume(resume_point=point, config=config, graph=graph, payload_store=store, shutdown_event=stopped)
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert good.results == _GOOD
        assert bad.results == [stored]
        with db.connection() as conn:
            (decision,) = _quarantine_reasons(conn, store)
        assert decision[0] == 1
        assert decision[1]["substitutions"] == [{"path": path_in_row, "type": "builtins." + kind, "repr": description}]


@pytest.mark.parametrize("substituted_first", [False, True], ids=["ordinary-first", "substituted-first"])
def test_observed_csv_quarantine_preserves_both_rows(tmp_path, substituted_first):
    raw = [{"id": "ordinary", "n": 2.5}, {"id": "substituted", "n": 2**60}]
    if substituted_first:
        raw.reverse()
    path = tmp_path / "input.jsonl"
    path.write_text(_lines(raw))
    source = JSONSource(
        {
            "path": str(path),
            "format": "jsonl",
            "schema": {"mode": "fixed", "fields": ["id: int", "n: float"]},
            "on_validation_failure": "bad",
        }
    )
    sink = CSVSink({"path": str(tmp_path / "bad.csv"), "schema": {"mode": "observed"}})
    sink._on_write_failure = "discard"
    config = PipelineConfig(
        sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(CollectSink("good")), "bad": as_sink(sink)}
    )
    store = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        result = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=store)
        assert result.rows_quarantined == 2
        with (tmp_path / "bad.csv").open(newline="") as output:
            reader = csv.DictReader(output)
            assert reader.fieldnames == ["id", "n"]
            assert list(reader) == [{"id": row["id"], "n": "" if row["id"] == "substituted" else "2.5"} for row in raw]
        with db.connection() as conn:
            assert conn.execute(select(token_outcomes_table.c.path)).scalars().all() == ["quarantined_at_source"] * 2
            decisions = _quarantine_reasons(conn, store)
        assert [index for index, _ in decisions] == [0, 1]
        for index, reason in decisions:
            if raw[index]["id"] == "substituted":
                assert reason["substitutions"] == [{"path": "/n", "type": "builtins.int", "repr": str(2**60)}]
            else:
                assert set(reason) == {"quarantine_error"}


@pytest.mark.parametrize("value", [None, 2**60], ids=["unchanged", "substitution"])
def test_replay_quarantine_without_validation_evidence(tmp_path, value):
    source = QuarantineSource([], [({"n": value}, "bad")])
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[],
        sinks={"default": as_sink(CollectSink("default")), "quarantine": as_sink(CollectSink("quarantine"))},
    )
    store = FilesystemPayloadStore(tmp_path / "payloads")
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        run = Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=store)
        factory = RecorderFactory.read_only(db, payload_store=store)
        if value is None:
            rows = prepare_audited_sources(factory, run.run_id, config.sources)["primary"].rows
            assert [row.row for row in rows] == [{"n": None}]
            # A valid reference and matching digest do not authenticate an unknown shape.
            ref = store.store(b'{"extra":0,"quarantine_error":"bad"}')
            with db.write_connection() as conn:
                conn.execute(update(routing_events_table).values(reason_ref=ref, reason_hash=ref))
            with pytest.raises(AuditIntegrityError, match="quarantine reason disagrees"):
                prepare_audited_sources(factory, run.run_id, config.sources)
        else:
            with pytest.raises(AuditIntegrityError, match="replay cannot reproduce a row whose values were replaced for storage"):
                prepare_audited_sources(factory, run.run_id, config.sources)


def test_mixed_header_quarantine(tmp_path):
    _assert_quarantined_row(
        tmp_path, {"id": 3, "line": "x", "plain\ud800header": "y"}, {"_raw": None}, "", "dict", r"invalid keys: #3 'plain\ud800header'"
    )


def test_verify_compares_substituted_live_row():
    source = QuarantineSource([], [({"n": 2**60, "other": 1}, "bad")])
    row = SourceRow.quarantined({"n": None, "other": 1}, "bad", "quarantine", source_row_index=0)
    audited = AuditedSource("primary", "source", (row,), None, "{}", None, None)
    with pytest.raises(VerificationMismatchError, match="row 0 substitutions differ from audited run"):
        _verified_reading(as_source(source), None, audited)


def test_refused_row_hash_leaves_no_row_or_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "input.jsonl"
    path.write_text(_lines([{"id": "\ud800", "line": "x"}]))
    source = JSONSource({"path": str(path), "format": "jsonl", "schema": _FIXED, "on_validation_failure": "bad"})
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[],
        sinks={"good": as_sink(CollectSink("good")), "bad": as_sink(CollectSink("bad"))},
    )

    def refuse_hash(row):
        assert row == {"id": None, "line": "x"}
        raise ValueError("hash refused")

    monkeypatch.setattr("elspeth.engine.orchestrator.quarantine_router.stable_hash", refuse_hash)
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        with pytest.raises(ValueError, match="hash refused"):
            Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
        with db.connection() as conn:
            assert conn.execute(select(rows_table.c.row_id)).all() == []
            assert conn.execute(select(tokens_table.c.token_id)).all() == []
            assert conn.execute(select(token_work_items_table.c.work_item_id)).all() == []
