"""A real joiner can finish every continuation between two leader claims."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import select

from elspeth import cli
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import RowResult, RunStatus
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler.read_model import SchedulerReadModel
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import run_workers_table, scheduler_events_table, token_outcomes_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id

_Schedule = Literal["both_arrived", "both_quarantined", "nested_fork", "batch_count", "batch_eof", "late_producer"]


def _await_marker(path: Path) -> None:
    deadline = time.monotonic() + 45
    while not path.exists():
        assert time.monotonic() < deadline, path
        time.sleep(0.02)


def _late_producer() -> None:
    """CLI joiner whose children are claimed by the leader before its empty claim."""
    root = Path(os.environ["TEST_JOIN_MARKERS"])
    publish = TokenSchedulerRepository.mark_terminal_with_ready_children
    handoff = SchedulerReadModel.can_relinquish_pending

    def after_publish(repo: TokenSchedulerRepository, **kwargs: Any) -> Any:
        result = publish(repo, **kwargs)
        (root / "published").touch()
        _await_marker(root / "writing")
        return result

    def after_empty_claim(reads: SchedulerReadModel, **kwargs: Any) -> bool:
        (root / "checking").touch()
        _await_marker(root / "written")
        accepted = handoff(reads, **kwargs)
        (root / "checked").touch()
        return accepted

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(TokenSchedulerRepository, "mark_terminal_with_ready_children", after_publish)
        patch.setattr(SchedulerReadModel, "can_relinquish_pending", after_empty_claim)
        cli.app()


def _pipeline(root: Path, schedule: _Schedule) -> str:
    common = f"""
sources:
  docs:
    plugin: json
    on_success: source_rows
    options:
      path: {root / "docs.jsonl"}
      format: jsonl
      on_validation_failure: discard
      schema: {{mode: observed}}
concurrency:
  max_workers: 2
payload_store:
  base_path: {root / "payloads"}
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {root / "out.jsonl"}
      format: jsonl
      schema: {{mode: observed}}
"""
    if schedule in ("batch_count", "batch_eof"):
        count = 2 if schedule == "batch_count" else 3
        return (
            common
            + f"""
aggregations:
  - name: rank
    plugin: batch_rank
    input: source_rows
    on_success: ranked
    on_error: discard
    trigger: {{count: {count}}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
      value_field: value
gates:
  - name: best
    input: ranked
    condition: "row['rank_rank'] == 1"
    routes: {{"true": out, "false": discard}}
"""
        )
    common += """
gates:
  - name: split
    input: source_rows
    condition: "True"
    routes: {"true": fork, "false": discard}
    fork_to: [left, right]
"""
    if schedule in ("nested_fork", "late_producer"):
        routed = "right" if schedule == "nested_fork" else "alpha"
        discarded = "alpha" if schedule == "nested_fork" else "right"
        return (
            common
            + f"""
  - name: inner
    input: left
    condition: "True"
    routes: {{"true": fork, "false": discard}}
    fork_to: [alpha, beta]
  - name: route
    input: {routed}
    condition: "True"
    routes: {{"true": out, "false": discard}}
  - name: drop_alpha
    input: {discarded}
    condition: "True"
    routes: {{"true": discard, "false": out}}
  - name: drop_beta
    input: beta
    condition: "True"
    routes: {{"true": discard, "false": out}}
"""
        )
    divisor = 2 if schedule == "both_arrived" else 0
    branches = "".join(
        f"""
  - name: mark_{branch}
    plugin: value_transform
    input: {branch}
    on_success: in_{branch}
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: mark_{branch}, expression: "row['value'] / {divisor}"}}]
"""
        for branch in ("left", "right")
    )
    return (
        common
        + f"""
transforms:{branches}
coalesce:
  - name: merge
    branches: {{left: in_left, right: in_right}}
    policy: require_all
    merge: nested
    on_success: out
"""
    )


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("schedule", ["both_arrived", "both_quarantined", "nested_fork", "batch_count", "batch_eof", "late_producer"])
def test_follower_finishes_both_children_before_next_leader_intake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: _Schedule
) -> None:
    batch = schedule in ("batch_count", "batch_eof")
    (tmp_path / "docs.jsonl").write_text('{"value":10}\n{"value":20}\n' if batch else '{"value":10}\n')
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(_pipeline(tmp_path, schedule))
    settings = load_settings_from_yaml_string(settings_path.read_text())
    plugins = cli._instantiate_plugins_for_runtime_preflight(settings)
    _, modes, admission = cli._preflight_execution_sinks(settings, plugins)
    graph = cli._build_resume_graph(settings, plugins)
    audit = tmp_path / "audit.db"
    db = LandscapeDB.from_url(f"sqlite:///{audit}")
    child: subprocess.Popen[bytes] | None = None
    log = tmp_path / "join.log"
    intake = RowProcessor._run_barrier_intake_pass
    offered: dict[str, str] = {}
    work = token_work_items_table.c

    def offer_ready(run_id: str) -> None:
        nonlocal child
        if child is None:
            with db.connection() as conn:
                ready = conn.execute(select(work.work_item_id, work.token_id).where(work.status == "ready")).tuples().all()
            if len(ready) == 2:
                offered.update(ready)
                with log.open("wb") as stream:
                    child = subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            "-m",
                            "tests.e2e.recovery.test_follower_pending_continuations" if schedule == "late_producer" else "elspeth.cli",
                            "join",
                            run_id,
                            "-s",
                            str(settings_path),
                            "-d",
                            str(audit),
                            "-f",
                            "json",
                        ],
                        stdout=stream,
                        stderr=subprocess.STDOUT,
                        env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True", "TEST_JOIN_MARKERS": str(tmp_path)},
                    )
                if schedule == "late_producer":
                    _await_marker(tmp_path / "published")
                    return
                # Wait for the committed disposition of both claims. The follower
                # remains joined until the leader finalizes the run.
                deadline = time.monotonic() + 60
                while True:
                    with db.connection() as conn:
                        if schedule == "nested_fork":
                            # Outer and inner parents and both discards must finish.
                            # Only the leader can write the routed row to the sink.
                            states = sorted(conn.execute(select(work.status)).scalars())
                            expected = ["pending_sink", "terminal", "terminal", "terminal", "terminal"]
                        elif batch:
                            states = sorted(conn.execute(select(work.status).where(work.work_item_id.in_(offered.keys()))).scalars())
                            expected = ["pending_sink", "terminal"]
                        else:
                            states = list(conn.execute(select(work.status).where(work.work_item_id.in_(offered.keys()))).scalars())
                            expected = ["blocked" if schedule == "both_arrived" else "failed"] * 2
                    if states == expected:
                        break
                    assert child.poll() is None and time.monotonic() < deadline, (states, log.read_text())
                    time.sleep(0.02)

    in_intake = False

    def before_intake(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal in_intake
        if not batch:
            offer_ready(ctx.run_id)
        in_intake = True
        try:
            return intake(processor, ctx)
        finally:
            in_intake = False

    complete = TokenSchedulerRepository.complete_barrier

    def after_release(repo: TokenSchedulerRepository, **kwargs: Any) -> int:
        count = complete(repo, **kwargs)
        if kwargs["emitted_ready"]:
            # Complete the real commit, then hold the leader until the joiner
            # has disposed both continuations. Count fires inside intake,
            # while the partial batch fires outside it at end of input.
            assert in_intake is (schedule == "batch_count")
            offer_ready(kwargs["coordination_token"].run_id)
            assert child is not None
        return count

    monkeypatch.setattr(RowProcessor, "_run_barrier_intake_pass", before_intake)
    if schedule == "late_producer":
        terminal = RowProcessor.mark_sink_bound_scheduler_terminal_many

        def finish_before_peer_check(processor: RowProcessor, token_ids: tuple[str, ...]) -> None:
            (tmp_path / "writing").touch()
            _await_marker(tmp_path / "checking")
            terminal(processor, token_ids)
            (tmp_path / "written").touch()
            _await_marker(tmp_path / "checked")

        monkeypatch.setattr(RowProcessor, "mark_sink_bound_scheduler_terminal_many", finish_before_peer_check)
    if batch:
        monkeypatch.setattr(TokenSchedulerRepository, "complete_barrier", after_release)
    try:
        with cli._orchestrator_context(
            settings, graph, plugins, db=db, output_format="none", sink_effect_modes=modes, sink_effect_admission=admission
        ) as leader:
            sha, source = read_openrouter_catalog_snapshot_id()
            result = leader.orchestrator.run(
                leader.pipeline_config,
                graph=graph,
                settings=settings,
                payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
                openrouter_catalog_sha256=sha,
                openrouter_catalog_source=source,
            )
        assert child is not None
        assert child.wait(30) == 0, log.read_text()
        workers = run_workers_table.c
        events = scheduler_events_table.c
        outcomes = token_outcomes_table.c
        with db.connection() as conn:
            follower = conn.execute(select(workers.worker_id).where(workers.role == "follower")).scalar_one()
            claims = (
                conn.execute(select(events.work_item_id).where(events.event_type == "claim_ready", events.to_lease_owner == follower))
                .scalars()
                .all()
            )
            decisions = (
                conn.execute(
                    select(outcomes.outcome, outcomes.path).where(outcomes.token_id.in_(offered.values()), outcomes.completed == 1)
                )
                .tuples()
                .all()
            )
            if schedule == "late_producer":
                assert (tmp_path / "checked").exists()
                assert sorted(decisions) == [("success", "gate_discarded"), ("transient", "fork_parent")]
                assert set(claims) <= set(offered)
                parent_facts = conn.execute(
                    select(events.context_json).where(
                        events.event_type == "mark_terminal", events.caller_owner == follower, events.work_item_id.in_(claims)
                    )
                ).scalars()
                assert {"follower_outcome": "transient", "follower_path": "fork_parent"} in [json.loads(raw) for raw in parent_facts]
                sink_events = (
                    conn.execute(
                        select(events.event_type, workers.role)
                        .join_from(scheduler_events_table, run_workers_table, events.caller_owner == workers.worker_id)
                        .join(token_outcomes_table, events.token_id == outcomes.token_id)
                        .where(events.run_id == workers.run_id, events.run_id == outcomes.run_id, outcomes.path == "gate_routed")
                        .order_by(events.seq)
                    )
                    .tuples()
                    .all()
                )
                assert sink_events == [
                    ("claim_ready", "leader"),
                    ("mark_pending_sink", "leader"),
                    ("mark_pending_sink_terminal", "leader"),
                ]
                assert result.status is RunStatus.COMPLETED
                assert (result.rows_processed, result.rows_forked, result.rows_succeeded, result.rows_routed_success) == (1, 2, 3, 1)
                assert [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()] == [{"value": 10}]
                return
            if schedule == "nested_fork":
                assert len(set(claims)) == len(claims) == 4 and set(offered) < set(claims)
                assert sorted(decisions) == [("success", "gate_routed"), ("transient", "fork_parent")]
                rows = conn.execute(
                    select(events.work_item_id, events.event_type, events.context_json, outcomes.outcome, outcomes.path)
                    .join_from(scheduler_events_table, token_outcomes_table, events.token_id == outcomes.token_id)
                    .where(
                        events.caller_owner == follower,
                        events.from_status == "leased",
                        events.work_item_id.in_(claims),
                        events.run_id == outcomes.run_id,
                        outcomes.completed == 1,
                    )
                ).all()
                assert sorted(row.work_item_id for row in rows) == sorted(claims)
                for work_id, kind, raw, outcome, path in rows:
                    if path == "gate_routed":
                        assert kind == "mark_pending_sink" and json.loads(raw) == {}
                    else:
                        if work_id not in offered:
                            assert (outcome, path) == ("success", "gate_discarded")
                        assert kind == "mark_terminal"
                        assert json.loads(raw) == {"follower_outcome": outcome, "follower_path": path}
                assert result.status is RunStatus.COMPLETED
                assert (result.rows_processed, result.rows_forked, result.rows_succeeded, result.rows_routed_success) == (1, 2, 3, 1)
                assert result.routed_destinations == {"out": 1}
                assert [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()] == [{"value": 10}]
                return
        assert sorted(claims) == sorted(offered)
        if batch:
            assert sorted(decisions) == [("success", "gate_discarded"), ("success", "gate_routed")]
            assert result.status is RunStatus.COMPLETED
            assert (result.rows_processed, result.rows_succeeded, result.rows_failed, result.rows_routed_success) == (2, 2, 0, 1)
            assert result.routed_destinations == {"out": 1}
            output = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
            assert [(row["value"], row["rank_rank"]) for row in output] == [(20, 1)]
        elif schedule == "both_arrived":
            assert decisions == [("success", "coalesced")] * 2
            assert result.status is RunStatus.COMPLETED
            assert len((tmp_path / "out.jsonl").read_text().splitlines()) == 1
        else:
            assert decisions == [("failure", "quarantined_at_source")] * 2
            assert result.status is RunStatus.COMPLETED_WITH_FAILURES
            assert result.rows_quarantined == result.rows_failed == 2
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(30)
        db.close()


if __name__ == "__main__":
    _late_producer()
