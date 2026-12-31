"""A process that dies after a row's final outcome, before its claim closes, resumes to the uninterrupted result.

A claim commits a finished row's outcome first and closes the claimed work item
in a later transaction. The member loss of a bound group commits with the
outcome, and a re-claim of the item closes it with the recorded result instead
of running the row a second time.

Each case is a real ``elspeth run --execute`` in a spawned child that dies with
no cleanup, then a real ``elspeth resume --execute`` over the same database.
"""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import runs_table, token_outcomes_table, token_work_items_table
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.group_loss_facts import group_loss_facts
from tests.integration.pipeline.mint_window_crash import _lapse_dead_run, write_settings

_DEATH_EXIT = 137
_ENDS = {"error": "quarantined_at_source", "gate": "gate_discarded", "violation": "unrouted"}


def _settings(root: Path, shape: str, end: str) -> Path:
    """The end-of-source aggregation yields a (sum 30) and b (sum 12); category b ends early."""
    root.mkdir()
    path = write_settings(root, "fork", f"sqlite:///{root / 'audit.db'}")
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    source, target = ("agg_out", "out") if shape == "linear" else ("path_a", "a_done")
    if shape == "linear":
        del config["gates"], config["coalesce"]
    else:
        config["coalesce"][0]["branches"] = {"path_a": "a_done", "path_b": "path_b"}
    if end in ("error", "violation"):
        config["transforms"] = [
            {
                "name": "reject_b",
                "plugin": "value_transform",
                "input": source,
                "on_success": target,
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "operations": [{"target": "ratio", "expression": "1 / (row['sum'] - 12)"}]},
            }
        ]
    else:
        config.setdefault("gates", []).append(
            {
                "name": "reject_b",
                "input": source,
                "condition": "row['sum'] > 12",
                "on_error": "discard",
                "routes": {"true": target, "false": "discard"},
            }
        )
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def _break_the_declared_contract(patch: pytest.MonkeyPatch) -> None:
    """The transform returns category b without the field it declares, which ends the run."""
    process = ValueTransform.process

    def omit_the_declared_field(self: ValueTransform, row: Any, ctx: Any) -> TransformResult:
        if row["sum"] == 12:
            return TransformResult.success(row, success_reason={"action": "transformed"})
        return process(self, row, ctx)

    patch.setattr(ValueTransform, "process", omit_the_declared_field)


def _die_in_the_window(settings: str, path: str, cut: str) -> None:
    """Spawned child: die once the row's outcome is durable, or once its closer has also been told."""
    record = DataFlowRepository.record_token_outcome
    finished: list[str] = []

    def record_then_die(self: DataFlowRepository, *args: Any, **kwargs: Any) -> str:
        outcome_id = record(self, *args, **kwargs)
        if kwargs["path"].value == path:
            if cut == "outcome":
                os._exit(_DEATH_EXIT)
            finished.append(kwargs["ref"].token_id)
        return outcome_id

    def die_instead_of_closing(close: Callable[..., Any]) -> Callable[..., Any]:
        def closing(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
            if finished:
                os._exit(_DEATH_EXIT)
            return close(self, **kwargs)

        return closing

    patch = pytest.MonkeyPatch()
    if path == _ENDS["violation"]:
        _break_the_declared_contract(patch)
    patch.setattr(DataFlowRepository, "record_token_outcome", record_then_die)
    for name, close in (("mark_failed", TokenSchedulerRepository.mark_failed), ("mark_terminal", TokenSchedulerRepository.mark_terminal)):
        patch.setattr(TokenSchedulerRepository, name, die_instead_of_closing(close))
    app(["run", "-s", settings, "--execute"], standalone_mode=False)
    os._exit(0)


def _image(root: Path) -> dict[str, Any]:
    db = LandscapeDB(f"sqlite:///{root / 'audit.db'}")
    try:
        with db.connection() as conn:
            return {
                "status": conn.execute(select(runs_table.c.status)).scalar_one(),
                "outcomes": sorted(
                    (row.outcome, row.path)
                    for row in conn.execute(
                        select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)
                    )
                ),
                "work": sorted(conn.execute(select(token_work_items_table.c.status)).scalars()),
                "losses": group_loss_facts(conn),
                "rows": sorted((root / "out" / "out.jsonl").read_text(encoding="utf-8").splitlines()),
            }
    finally:
        db.close()


@pytest.mark.parametrize(
    ("shape", "end", "cut"),
    [
        ("linear", "error", "outcome"),
        ("linear", "gate", "outcome"),
        ("fork", "error", "outcome"),
        ("fork", "gate", "outcome"),
        ("fork", "error", "close"),
    ],
)
def test_death_after_a_rows_final_outcome_resumes_to_the_uninterrupted_result(tmp_path: Path, shape: str, end: str, cut: str) -> None:
    runner = CliRunner()
    control = _settings(tmp_path / "control", shape, end)
    ran = runner.invoke(app, ["run", "-s", str(control), "--execute"])
    expected = _image(control.parent)
    assert (len(expected["losses"]) == 1) is (shape == "fork")

    settings = _settings(tmp_path / "crash", shape, end)
    child = multiprocessing.get_context("spawn").Process(target=_die_in_the_window, args=(str(settings), _ENDS[end], cut))
    child.start()
    child.join(timeout=300)
    assert child.exitcode == _DEATH_EXIT

    db = LandscapeDB(f"sqlite:///{settings.parent / 'audit.db'}")
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            finished = conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.path == _ENDS[end])).scalar_one()
            held = conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.token_id == finished)).scalar_one()
        assert held == TokenWorkStatus.LEASED.value, "the death must fall between the outcome and the claim's close"
        _lapse_dead_run(db, run_id)
    finally:
        db.close()

    resumed = runner.invoke(app, ["resume", run_id, "-s", str(settings), "--execute"])
    assert _image(settings.parent) == expected, resumed.output
    assert resumed.exit_code == ran.exit_code, resumed.output


@pytest.mark.parametrize("died", (False, True), ids=("failed", "died"))
@pytest.mark.parametrize("shape", ("linear", "fork"))
def test_a_run_ended_by_a_broken_contract_resumes_past_the_failed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, died: bool
) -> None:
    """The row that ended the run stays failed, and resume finishes the rest as if that row had been discarded."""
    runner = CliRunner()
    control = _settings(tmp_path / "control", shape, "error")
    discarded = runner.invoke(app, ["run", "-s", str(control), "--execute"])
    expected = _image(control.parent)

    _break_the_declared_contract(monkeypatch)
    settings = _settings(tmp_path / "ended", shape, "violation")
    if died:
        child = multiprocessing.get_context("spawn").Process(target=_die_in_the_window, args=(str(settings), _ENDS["violation"], "outcome"))
        child.start()
        child.join(timeout=300)
        assert child.exitcode == _DEATH_EXIT
    else:
        assert runner.invoke(app, ["run", "-s", str(settings), "--execute"]).exit_code != 0
    db = LandscapeDB(f"sqlite:///{settings.parent / 'audit.db'}")
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            assert (len(group_loss_facts(conn)) == 1) is (shape == "fork")
        if died:
            _lapse_dead_run(db, run_id)
    finally:
        db.close()

    resumed = runner.invoke(app, ["resume", run_id, "-s", str(settings), "--execute"])
    assert resumed.exit_code == discarded.exit_code, resumed.output
    image = _image(settings.parent)
    assert {key: image[key] for key in ("status", "work", "rows")} == {key: expected[key] for key in ("status", "work", "rows")}
    assert len(image["losses"]) == len(expected["losses"])
    assert ("failure", _ENDS["violation"]) in image["outcomes"]
    assert None not in [outcome for outcome, _path in image["outcomes"]]
