"""A run started from the Web gives what the command line gives for the same pipeline.

The names in this pipeline stand in reverse alphabetical order, and their order
decides the output: which source is read first, and which branch a union merge
keeps. Through the real routes, execution service, engine and both stores; also
after another server took the run over, in the middle or before it started.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app as command_line
from elspeth.contracts.hashing import declared_json
from elspeth.core.config import ElspethSettings
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.sessions.models import run_execution_inputs_table, runs_table
from tests.helpers.declared_order import AS_DECLARED, OTHER_SCRIPTS, PLUGINS, ZETA_AS_DECLARED, lost_orders, reversed_names, written_rows
from tests.integration.web.test_a_stopping_server_leaves_its_runs import _next_server, _queue_a_second_run, _stop_the_server, _stored
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write

ONE_SOURCE = partial(reversed_names, sources=("zeta",))
_Pipeline = Callable[[Path, Path], CompositionState]


@pytest.fixture
def deployment(tmp_path: Path) -> ActivationTarget:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    return ActivationTarget(control / "record", "web", 1)


@pytest.fixture
def at_the_engine(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """How the engine was entered, and the settings it was given."""
    entered: list[tuple[str, dict[str, Any]]] = []
    for entry, real in (("run", Orchestrator.run), ("resume", Orchestrator.resume)):

        def recorded(*args: Any, _entry: str = entry, _real: Any = real, **kwargs: Any) -> Any:
            (settings,) = (value for value in (*args, *kwargs.values()) if isinstance(value, ElspethSettings))
            entered.append((_entry, settings.model_dump(mode="json")))
            return _real(*args, **kwargs)

        monkeypatch.setattr(Orchestrator, entry, recorded)
    return entered


def _by_command_line(folder: Path, pipeline: _Pipeline, at_the_engine: list[tuple[str, dict[str, Any]]]) -> tuple[dict[str, Any], Any]:
    """Run ``pipeline`` with ``elspeth run``: the settings its engine was given, and the rows it wrote."""
    inputs, outputs = folder / "in", folder / "out"
    inputs.mkdir(parents=True)
    outputs.mkdir()
    text = generate_yaml(pipeline(inputs, outputs))
    text += f"landscape:\n  url: sqlite:///{folder}/audit.db\npayload_store:\n  base_path: {folder}/payloads\n"
    (folder / "settings.yaml").write_text(text)
    done = CliRunner().invoke(command_line, ["run", "--settings", str(folder / "settings.yaml"), "--execute"])
    assert done.exit_code == 0, done.output
    entry, settings = at_the_engine.pop()
    assert entry == "run"
    return settings, written_rows(outputs / "main.jsonl")


def _stored_orders_lost(run: _HeldRun, run_id: str, declared: dict[str, Any]) -> list[str]:
    """Lost orders in every stored text of the run that is read back as a pipeline."""
    with run.session_engine.connect() as connection:
        text = connection.execute(select(runs_table.c.pipeline_yaml).where(runs_table.c.id == run_id)).scalar_one()
    document, _ = _stored_run_document(run, run_id)
    return [
        *lost_orders(declared, yaml.safe_load(text)),
        *lost_orders(declared, document["executable_config"]),
        *lost_orders(declared, document["audit_safe_config"]),
    ]


def _stored_run_document(run: _HeldRun, run_id: str) -> tuple[dict[str, Any], str]:
    columns = select(run_execution_inputs_table.c.envelope, run_execution_inputs_table.c.canonical_input_digest)
    with run.session_engine.connect() as connection:
        document, digest = connection.execute(columns.where(run_execution_inputs_table.c.run_id == run_id)).one()
    return document, digest


def _audited_branch_order(run: _HeldRun, run_id: str) -> list[str]:
    with sqlite3.connect(run.settings.data_dir / "runs" / "audit.db") as audit:
        ((config,),) = audit.execute("SELECT config_json FROM nodes WHERE run_id = ? AND node_type = 'coalesce'", (run_id,)).fetchall()
    return list(json.loads(config)["branch_order"])


@pytest.mark.integration
@_bounded
async def test_a_started_run_gives_the_output_of_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at_the_engine: list[tuple[str, dict[str, Any]]]
) -> None:
    by_command_line, rows = _by_command_line(tmp_path / "command_line", reversed_names, at_the_engine)
    assert rows == AS_DECLARED

    (tmp_path / "data").mkdir()
    async with _run_with_a_held_write(tmp_path / "data", monkeypatch, pipeline=reversed_names, plugins=PLUGINS) as run:
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])
        assert run.stored_terminal_events() == ["completed"]
        ((entry, settings),) = at_the_engine
        assert entry == "run"
        assert written_rows(run.output_file) == rows
        assert lost_orders(by_command_line, settings) == []
        assert _audited_branch_order(run, run.run_id) == ["b", "a"]
        outputs = run.output_file.parent
        declared = yaml.safe_load(generate_yaml(reversed_names(run.settings.data_dir / "blobs" / run.session_id, outputs)))
        assert _stored_orders_lost(run, run.run_id, declared) == []
        document, digest = _stored_run_document(run, run.run_id)
        assert OTHER_SCRIPTS in declared_json(document)
        assert hashlib.sha256(declared_json(document).encode("utf-8")).hexdigest() == digest


@pytest.mark.integration
@_bounded
async def test_a_run_taken_over_in_the_middle_goes_on_with_the_declared_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, at_the_engine: list[tuple[str, dict[str, Any]]]
) -> None:
    by_command_line, rows = _by_command_line(tmp_path / "command_line", ONE_SOURCE, at_the_engine)
    assert rows == ZETA_AS_DECLARED

    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, pipeline=ONE_SOURCE, plugins=PLUGINS
    ) as run:
        await _stop_the_server(run)
        written = written_rows(run.output_file)
        assert 0 < len(written) < len(rows)
        async with _next_server(run.settings, deployment) as app:
            await run.until(lambda: _stored(app.state.session_engine, run.run_id)[1] != [])
            assert _stored(app.state.session_engine, run.run_id) == ("completed", ["completed"])
        assert [entry for entry, _ in at_the_engine] == ["run", "resume"]
        assert written_rows(run.output_file) == rows
        assert lost_orders(by_command_line, at_the_engine[1][1]) == []


@pytest.mark.integration
@_bounded
async def test_a_run_taken_over_before_it_started_gives_the_output_of_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, at_the_engine: list[tuple[str, dict[str, Any]]]
) -> None:
    by_command_line, rows = _by_command_line(tmp_path / "command_line", reversed_names, at_the_engine)
    assert rows == AS_DECLARED

    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, pipeline=ONE_SOURCE, plugins=PLUGINS
    ) as run:
        waiting, output_file = await _queue_a_second_run(run, reversed_names)
        await _stop_the_server(run)
        assert not output_file.exists()
        async with _next_server(run.settings, deployment) as app:
            await run.until(lambda: _stored(app.state.session_engine, waiting)[1] != [])
            assert _stored(app.state.session_engine, waiting) == ("completed", ["completed"])
        (settings,) = (given for _, given in at_the_engine if len(given["sources"]) == 2)
        assert written_rows(output_file) == rows
        assert lost_orders(by_command_line, settings) == []
        assert _audited_branch_order(run, waiting) == ["b", "a"]
