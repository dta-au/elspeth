"""A row whose worker died after its gate had decided is still kept with that gate's reason.

The gate's decision is recorded before the row is handed to its output. A
process that dies in between leaves the decision, and the resumed run asks the
gate again. The decision of the attempt that handed the row over counts, also
where that attempt belongs to a later work item of the row, behind a batch.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

import elspeth
from elspeth.cli import app
from elspeth.contracts import PipelineRow
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, nodes_table, routing_events_table, runs_table, token_work_items_table
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.delivered_rows import assert_delivered_rows_are_in_the_files_once
from tests.fixtures.landscape import expire_leader_seat, expire_lease

runner = CliRunner()

# The child dies hard when it hands over its ``nth`` row, after the gate's decision is recorded.
# With ``retried`` the first call of the transform before the gate fails, so that row takes one try more.
_CHILD = """
import os
import sys

nth, retried, args = int(sys.argv[1]), sys.argv[2] == "retried", sys.argv[3:]
from elspeth.contracts.errors import PluginRetryableError
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.plugins.transforms.passthrough import PassThrough

calls = 0
copy_row = PassThrough.process


def _fail_once(self, row, ctx):
    global calls
    calls += 1
    if calls == 1:
        raise PluginRetryableError("busy", retryable=True)
    return copy_row(self, row, ctx)


if retried:
    PassThrough.process = _fail_once

seen = 0
hand_over = TokenSchedulerRepository.mark_pending_sink


def _hand_over(self, **named):
    global seen
    seen += 1
    if seen == nth:
        os._exit(137)
    return hand_over(self, **named)


TokenSchedulerRepository.mark_pending_sink = _hand_over
from elspeth.cli import app

app(args)
"""

# The step before the gates sends the row straight on. The child dies inside that step, or when it hands the row over.
_CHILD_THAT_SENDS_THE_ROW_STRAIGHT_ON = """
import os
import sys

place, args = sys.argv[1], sys.argv[2:]
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.plugins.transforms.value_transform import ValueTransform


def _die(self, *args, **named):
    os._exit(137)


if place == "in_the_step":
    ValueTransform.process = _die
else:
    TokenSchedulerRepository.mark_pending_sink = _die
from elspeth.cli import app

app(args)
"""

_NAMES = {"first": "no", "second": "yes", "third": "no"}


def _settings(root: Path) -> Path:
    root.mkdir()
    (root / "in.csv").write_text("name,accepted\n" + "".join(f"{name},{word}\n" for name, word in _NAMES.items()), encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: read
    options:
      path: {root / "in.csv"}
      schema: {{mode: observed}}
      on_validation_failure: discard
      snapshot_for_resume: true
transforms:
  - name: copy
    plugin: passthrough
    input: read
    on_success: checked
    on_error: discard
    options: {{schema: {{mode: observed}}}}
retry: {{initial_delay_seconds: 0.01}}
gates:
  - name: quality_check
    input: checked
    condition: "row['accepted'] == 'yes'"
    routes: {{"true": out, "false": kept}}
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "out.csv"}, schema: {{mode: observed}}}}
  kept:
    plugin: csv
    on_write_failure: discard
    options:
      path: {root / "kept.csv"}
      schema: {{mode: observed}}
      require_all_rows: true
      include_audit_context: true
      include_disposition_reason: true
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""",
        encoding="utf-8",
    )
    return settings


def _settings_with_a_way_through_a_batch(root: Path) -> Path:
    """One row, and two ways to the last gate: straight on, or through a batch that keeps its rows."""
    root.mkdir()
    (root / "in.csv").write_text("name,accepted,way,score\nfirst,no,straight,1\n", encoding="utf-8")
    settings = root / "settings.yaml"
    settings.write_text(
        f"""
sources:
  rows:
    plugin: csv
    on_success: read
    options:
      path: {root / "in.csv"}
      schema: {{mode: fixed, fields: ["name: str", "accepted: str", "way: str", "score: int"]}}
      on_validation_failure: discard
      snapshot_for_resume: true
transforms:
  - name: answer
    plugin: value_transform
    input: read
    on_success: answered
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: answer, expression: "row['way']"}}]
aggregations:
  - name: rank
    plugin: batch_rank
    input: held
    on_success: ready
    on_error: discard
    trigger: {{count: 1}}
    output_mode: passthrough
    options: {{schema: {{mode: observed}}, value_field: score, output_prefix: score}}
queues:
  ready: {{}}
gates:
  - name: which_way
    input: answered
    condition: "row['answer'] == 'straight'"
    routes: {{"true": ready, "false": held}}
  - name: quality_check
    input: ready
    condition: "row['accepted'] == 'yes'"
    routes: {{"true": out, "false": kept}}
sinks:
  out:
    plugin: csv
    on_write_failure: discard
    options: {{path: {root / "out.csv"}, schema: {{mode: observed}}}}
  kept:
    plugin: csv
    on_write_failure: discard
    options:
      path: {root / "kept.csv"}
      schema: {{mode: observed}}
      require_all_rows: true
      include_audit_context: true
      include_disposition_reason: true
landscape:
  url: sqlite:///{root / "audit.db"}
payload_store:
  base_path: {root / "payloads"}
""",
        encoding="utf-8",
    )
    return settings


def _die(root: Path, *how: str, args: tuple[str, ...], script: str = _CHILD) -> str:
    """Run or resume until the child dies as ``how`` says, and lapse what the dead worker held; return the run."""
    child = root / "child.py"
    child.write_text(script)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(elspeth.__file__).resolve().parents[1]), *filter(None, [env.get("PYTHONPATH")])])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [sys.executable, str(child), *how, *args]
    died = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
    assert died.returncode == 137, f"the child did not die as asked ({how}):\n{died.stdout}\n{died.stderr}"
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            # A row that was handed over keeps the name of its owner, but it is no longer leased.
            leased = token_work_items_table.c.status == TokenWorkStatus.LEASED.value
            claimed = conn.execute(select(token_work_items_table.c.work_item_id).where(leased)).scalars().all()
        expire_leader_seat(db, run_id)
        for work_item_id in claimed:
            expire_lease(db.engine, work_item_id)
    finally:
        db.close()
    return run_id


def _attempts_at_the_gate(root: Path) -> list[int]:
    """Return the attempts with a decision for the row that has most of them, in the order they were begun."""
    db = LandscapeDB.from_url(f"sqlite:///{root / 'audit.db'}", create_tables=False)
    try:
        with db.connection() as conn:
            attempts: dict[str, list[int]] = {}
            for token_id, attempt in conn.execute(
                select(node_states_table.c.token_id, node_states_table.c.attempt)
                .select_from(routing_events_table)
                .join(node_states_table, node_states_table.c.state_id == routing_events_table.c.state_id)
                .join(nodes_table, nodes_table.c.node_id == node_states_table.c.node_id)
                .where(nodes_table.c.plugin_name == "config_gate:quality_check")
                .order_by(node_states_table.c.started_at, node_states_table.c.attempt)
            ):
                attempts.setdefault(token_id, []).append(attempt)
            return max(attempts.values(), key=len, default=[])
    finally:
        db.close()


@pytest.mark.parametrize(
    ("deaths", "retried"),
    [((1,), False), ((3,), False), ((1, 1), False), ((1, 1), True)],
    ids=["first_row", "last_row", "twice", "twice-retried_before_the_gate"],
)
def test_a_row_whose_gate_was_asked_again_is_kept_with_its_reason(tmp_path: Path, deaths: tuple[int, ...], retried: bool) -> None:
    root = tmp_path / "run"
    settings = str(_settings(root))
    first_call = "retried" if retried else "straight"
    run_id = _die(root, str(deaths[0]), first_call, args=("run", "--settings", settings, "--execute"))
    for nth in deaths[1:]:
        assert _die(root, str(nth), first_call, args=("resume", run_id, "--settings", settings, "--execute")) == run_id

    resumed = runner.invoke(app, ["resume", run_id, "--settings", settings, "--execute"])

    # Without this the test would not have reached the case it is about.
    attempts = _attempts_at_the_gate(root)
    assert len(attempts) == len(deaths) + 1, resumed.output
    # Where the transform before the gate was tried again, the attempts at the gate are not simply 0, 1, 2.
    assert (attempts != list(range(len(attempts)))) is retried, attempts
    assert resumed.exit_code == 0, resumed.output
    with (root / "kept.csv").open(encoding="utf-8", newline="") as stream:
        kept = list(csv.DictReader(stream))
    assert [record["disposition_kind"] for record in kept] == ["gate_route", "gate_route"]
    assert {record["disposition_reason"] for record in kept} == {"Gate quality_check selected false and routed this row to kept."}
    with (root / "out.csv").open(encoding="utf-8", newline="") as stream:
        accepted = [row["name"] for row in csv.DictReader(stream)]
    assert accepted == ["second"]
    held = {"out": accepted, "kept": [json.loads(record["row_json"])["name"] for record in kept]}
    assert_delivered_rows_are_in_the_files_once(root / "audit.db", row_names=tuple(_NAMES), held=held)


def test_a_row_that_reaches_the_gate_again_behind_a_batch_is_kept_with_its_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second claim of the row is lost after the gate's decision; the third sends the row through the batch.

    Behind the batch the row is a new piece of work, claimed for the first
    time. Its decision must still stand above the lost one: the row it saw is
    the row that is written, and the lost claim's row had no rank.
    """
    root = tmp_path / "run"
    settings = str(_settings_with_a_way_through_a_batch(root))
    script = _CHILD_THAT_SENDS_THE_ROW_STRAIGHT_ON
    run_id = _die(root, "in_the_step", args=("run", "--settings", settings, "--execute"), script=script)
    assert _attempts_at_the_gate(root) == []
    assert _die(root, "at_the_hand_over", args=("resume", run_id, "--settings", settings, "--execute"), script=script) == run_id
    lost = _attempts_at_the_gate(root)
    # The lost decision does not have the first number: a later claim that began at 0 again would stand below it.
    assert len(lost) == 1 and lost[0] > 0, lost

    answer = ValueTransform.process

    def _answer_the_other_way(self: ValueTransform, row: PipelineRow, ctx: Any) -> Any:
        return answer(self, PipelineRow({**row.to_dict(), "way": "through the batch"}, row.contract), ctx)

    monkeypatch.setattr(ValueTransform, "process", _answer_the_other_way)
    resumed = runner.invoke(app, ["resume", run_id, "--settings", settings, "--execute"])

    attempts = _attempts_at_the_gate(root)
    assert len(attempts) == 2 and attempts[0] == lost[0], (attempts, resumed.output)
    assert resumed.exit_code == 0, (attempts, resumed.output)
    assert attempts[1] > attempts[0], attempts
    with (root / "kept.csv").open(encoding="utf-8", newline="") as stream:
        kept = list(csv.DictReader(stream))
    assert [record["disposition_kind"] for record in kept] == ["gate_route"]
    assert [record["disposition_reason"] for record in kept] == ["Gate quality_check selected false and routed this row to kept."]
    row = json.loads(kept[0]["row_json"])
    assert row["answer"] == "through the batch" and row["score_rank"] == 1, row
    assert_delivered_rows_are_in_the_files_once(root / "audit.db", row_names=("first",), held={"kept": [row["name"]]})
