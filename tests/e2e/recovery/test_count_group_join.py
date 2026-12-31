"""Exercise the join command while a real leader holds a split row."""

import csv
import json
import multiprocessing
import sqlite3
from contextlib import closing
from multiprocessing.synchronize import Event
from pathlib import Path
from threading import Lock
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import RunStatus
from elspeth.contracts.errors import JoinRefusedError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.core.config import resolve_config
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.follower import FollowerProcessor
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.transforms.passthrough import PassThrough
from tests.e2e.recovery.test_follower_join_and_drain import _build_runtime_graph, _real_follower_settings
from tests.fixtures.landscape import expire_leader_seat, leader_token_for, make_landscape_db
from tests.helpers.count_group_followers import exercise_restricted_follower


def test_only_matching_running_run_names_all_and_only_count_steps(tmp_path: Path) -> None:
    settings = _real_follower_settings(
        tmp_path,
        processing_yaml="""
aggregations:
  - name: first
    plugin: batch_rank
    input: processing
    on_success: ranked
    on_error: discard
    trigger: {count: 4}
    output_mode: passthrough
    options: {schema: {mode: observed}, value_field: value}
  - name: timed
    plugin: batch_rank
    input: ranked
    on_success: buffered
    on_error: discard
    trigger: {timeout_seconds: 60}
    output_mode: passthrough
    options: {schema: {mode: observed}, value_field: value, output_prefix: timed}
  - name: pairs
    plugin: batch_stats
    input: buffered
    on_success: output
    on_error: discard
    trigger: {condition: "row.get('batch_count') >= 2"}
    output_mode: transform
    options: {schema: {mode: observed}, value_field: value}
""",
    )
    _, config_graph, config = _build_runtime_graph(settings)
    with closing(make_landscape_db()) as db:
        lifecycle = RecorderFactory(db).run_lifecycle
        orchestrator = Orchestrator(db)

        def refusal(run_id: str) -> str:
            with pytest.raises(JoinRefusedError) as caught:
                orchestrator.join_run(run_id, settings, config=config, graph=config_graph)
            return caught.value.reason

        assert refusal("missing") == "run not found"
        for pipeline in ({}, resolve_config(settings)):
            run = lifecycle.begin_run(
                config=pipeline,
                canonical_version=CANONICAL_VERSION,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            if not pipeline:
                assert "does not match" in refusal(run.run_id)
                continue
            assert refusal(run.run_id).startswith('The steps "first" and "pairs" group rows by count.')
            lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_token_for(db, run.run_id))
            assert "terminal run" in refusal(run.run_id)


def _settings(root: Path, trigger: str) -> Path:
    (root / "in.jsonl").write_text('{"items":["a","b","c","d"]}\n')
    closing_step = """
  - name: pairs
    plugin: batch_stats
    input: grouped
    on_success: output
    options: {schema: {mode: observed}, value_field: item_index}
"""
    if trigger == "collector":
        steps = f"""scopes:
  - {{name: pages, opener: explode, closer: pairs, policy: require_all}}
collectors:{closing_step}"""
    elif trigger == "none":
        steps = ""
    else:
        steps = f"""aggregations:{closing_step}
    on_error: discard
    output_mode: transform
    trigger: {{{trigger}}}
"""
    path = root / "settings.yaml"
    path.write_text(f"""sources:
  primary:
    plugin: json
    on_success: raw
    options:
      path: {root}/in.jsonl
      schema: {{mode: fixed, fields: ['items: any']}}
      on_validation_failure: discard
      snapshot_for_resume: true
transforms:
  - name: explode
    plugin: json_explode
    input: raw
    on_success: texts
    on_error: discard
    options: {{array_field: items, output_field: text, include_index: true, schema: {{mode: observed}}}}
  - name: service
    plugin: passthrough
    input: texts
    on_success: {"grouped" if steps else "output"}
    on_error: discard
    options: {{schema: {{mode: observed}}}}
{steps}
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options: {{path: {root}/output.jsonl, schema: {{mode: observed}}, format: jsonl}}
landscape:
  url: sqlite:///{root}/audit.db
payload_store:
  base_path: {root}/payloads
""")
    return path


def _lead(command: list[str], ready: Event, release: Event, at_barrier: bool) -> None:
    # A heartbeat must not update the leader's worker row between the two snapshots.
    snapshot_lock = Lock()
    beat = RunCoordinationRepository.worker_heartbeat

    def heartbeat(repo: RunCoordinationRepository, **kwargs: Any) -> Any:
        with snapshot_lock:
            return beat(repo, **kwargs)

    def pause() -> None:
        with snapshot_lock:
            ready.set()
            assert release.wait(90)

    block = TokenSchedulerRepository.mark_blocked
    process = PassThrough.process

    def after_block(repo: TokenSchedulerRepository, **kwargs: Any) -> Any:
        result = block(repo, **kwargs)
        pause()
        return result

    def before_process(plugin: PassThrough, *args: Any, **kwargs: Any) -> Any:
        pause()
        return process(plugin, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunCoordinationRepository, "worker_heartbeat", heartbeat)
        if at_barrier:
            # For the kill case one child is durably waiting and three are still ready.
            patch.setattr(TokenSchedulerRepository, "mark_blocked", after_block)
        else:
            patch.setattr(PassThrough, "process", before_process)
        app(args=[*command, "--execute"])


def _column_settings(root: Path, case: str) -> Path:
    path = _settings(root, "none")
    config = yaml.safe_load(path.read_text())
    source = config["sources"]["primary"]
    explode, service = config["transforms"]
    sinks = config["sinks"]
    target = root / "results.csv"
    options: dict[str, Any] = {"path": str(target), "schema": {"mode": "observed"}}
    sinks["results"] = {"plugin": "csv", "on_write_failure": "discard", "options": options}
    if case in ("observed", "fixed", "flexible", "append"):
        (root / "in.jsonl").write_text(json.dumps({"items": list("abcdefghij")}) + "\n")
        service["on_success"] = "parts"
        config["gates"] = [
            {
                "name": "choose",
                "input": "parts",
                "condition": "row['item_index'] == 1",
                "on_error": "discard",
                "routes": {"true": "add", "false": "rest"},
            },
            {
                "name": "keep",
                "input": "rest",
                "condition": "row['item_index'] > 0",
                "on_error": "discard",
                "routes": {"true": "results", "false": "output"},
            },
        ]
        config["transforms"].append(
            {
                "name": "extra",
                "plugin": "value_transform",
                "input": "add",
                "on_success": "results",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}, "operations": [{"target": "extra", "expression": "1"}]},
            }
        )
        if case in ("fixed", "flexible"):
            options["schema"] = {"mode": case, "fields": ["item_index: int", "text: str", "extra: int?"]}
        elif case == "append":
            target.write_text("item_index,text,extra\n")
            options.update(mode="append", collision_policy="append_or_create")
    elif case == "errors":
        service["on_error"] = source["options"]["on_validation_failure"] = sinks["output"]["on_write_failure"] = "results"
    elif case == "fork_direct":
        source["options"]["schema"] = {"mode": "observed"}
        (root / "in.jsonl").write_text('{"value":1,"note":"first"}\n{"value":2}\n')
        config["transforms"] = [service]
        config["gates"] = [
            {
                "name": "forker",
                "input": "raw",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "fork", "false": "output"},
                "fork_to": ["texts", "results"],
            }
        ]
    else:
        del sinks["output"]
        service["on_success"] = "results"
        if case in ("direct", "direct_fixed"):
            service.update(input="raw", on_success="before_split")
            explode.update(input="before_split", on_success="results")
            config["transforms"] = [service, explode]
            if case == "direct_fixed":
                options["schema"] = {"mode": "fixed", "fields": ["item_index: int", "text: str"]}
        else:
            config["transforms"] = [service]
            source["options"]["schema"] = {"mode": "observed"}
            (root / "in.jsonl").write_text('{"value":1}\n{"value":2}\n')
            if case == "plain":
                source["on_success"] = "texts"
            elif case in ("group", "group_direct"):
                config["aggregations"] = [
                    {
                        "name": "rank",
                        "plugin": "batch_rank",
                        "input": "raw",
                        "on_success": "texts",
                        "on_error": "discard",
                        "output_mode": "passthrough",
                        "options": {"value_field": "value", "schema": {"mode": "observed"}},
                    }
                ]
                if case == "group_direct":
                    (root / "in.jsonl").write_text('{"value":1,"note":"first"}\n{"value":2}\n')
                    service.update(input="raw", on_success="before_group")
                    config["aggregations"][0].update(input="before_group", on_success="results")
            else:
                assert case == "fork"
                config["gates"] = [
                    {
                        "name": "forker",
                        "input": "raw",
                        "condition": "True",
                        "on_error": "discard",
                        "routes": {"true": "fork", "false": "results"},
                        "fork_to": ["texts", "other"],
                    }
                ]
                config["transforms"].append(dict(service, name="second", input="other", options={"schema": {"mode": "observed"}}))
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(
    "case",
    [
        "observed",
        "flexible",
        "append",
        "group",
        "fork",
        "fixed",
        "direct",
        "direct_fixed",
        "fork_direct",
        "group_direct",
        "plain",
        "errors",
    ],
)
def test_join_when_output_columns_depend_on_arrival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    settings = _column_settings(tmp_path, case)
    spawn = multiprocessing.get_context("spawn")
    ready, release = spawn.Event(), spawn.Event()
    leader = spawn.Process(target=_lead, args=(["run", "-s", str(settings)], ready, release, False))
    drain = RowProcessor.drain_follower_ready_work

    def after_drain(*args: Any, **kwargs: Any) -> Any:
        result = drain(*args, **kwargs)
        release.set()
        return result

    monkeypatch.setattr(RowProcessor, "drain_follower_ready_work", after_drain)
    leader.start()
    try:
        assert ready.wait(60), leader.exitcode
        with closing(sqlite3.connect(tmp_path / "audit.db")) as db:
            ((run_id,),) = db.execute("select run_id from runs").fetchall()
            before = _snapshot(db)
            result = CliRunner().invoke(app, ["join", run_id, "-s", str(settings)])
            if case in ("fixed", "direct_fixed", "group_direct", "plain", "errors"):
                assert result.exit_code == 0, result.output
                assert db.execute("select status from run_workers where role='follower'").fetchall() == [("departed",)]
            else:
                assert result.exit_code == 1, result.output
                assert 'The output "results" takes its columns from the first ordinary row' in result.stderr
                assert "fixed schema" in result.stderr and "one worker only" in result.stderr
                assert _snapshot(db) == before
            release.set()
            leader.join(60)
            assert leader.exitcode == 0
            assert db.execute("select status from runs").fetchall() == [("completed",)]
        if case in ("observed", "flexible", "fixed", "append"):
            with (tmp_path / "results.csv").open() as stream:
                rows = list(csv.DictReader(stream))
            assert sorted((row["item_index"], row["extra"]) for row in rows) == [(str(i), "1" if i == 1 else "") for i in range(1, 10)]
        elif case in ("fork_direct", "group_direct", "direct", "direct_fixed"):
            with (tmp_path / "results.csv").open() as stream:
                rows = list(csv.DictReader(stream))
            if case in ("fork_direct", "group_direct"):
                assert [(row["value"], row["note"]) for row in rows] == [("1", "first"), ("2", "")]
            else:
                assert sorted(row["text"] for row in rows) == list("abcd")
    finally:
        release.set()
        if leader.is_alive():
            leader.kill()
        leader.join()


def _snapshot(db: sqlite3.Connection) -> tuple[list[tuple[Any, ...]], ...]:
    return (
        db.execute("select * from run_workers order by worker_id").fetchall(),
        db.execute("select * from run_coordination_events order by seq").fetchall(),
        db.execute("select * from token_work_items order by creation_seq").fetchall(),
    )


def _arrival_settings(root: Path, case: str) -> Path:
    path = _settings(root, "")
    config = yaml.safe_load(path.read_text())
    source = config["sources"]["primary"]
    source["options"]["schema"] = {"mode": "observed"}
    if case in ("split", "plain", "serial", "routed", "forked"):
        group = config["aggregations"][0]
        group.update(plugin="report_assemble", options={"text_field": "text", "join_with": " ", "schema": {"mode": "observed"}})
        del group["trigger"]
        rows = [{"items": list("abcdef")}]
        if case != "split":
            rows = [{"text": letter, "value": i} for i, letter in enumerate("abcdef")]
            source["on_success"] = "texts"
            del config["transforms"][0]
        if case in ("routed", "forked"):
            source["on_success"] = "raw"
            forked = case == "forked"
            config["gates"] = [
                {
                    "name": "forker",
                    "input": "raw",
                    "condition": str(forked),
                    "on_error": "discard",
                    "routes": {"true": "fork", "false": "output" if forked else "texts"},
                    "fork_to": ["texts" if forked else "a", "b"],
                }
            ]
            service = config["transforms"][0]
            for branch in config["gates"][0]["fork_to"]:
                if branch != "texts":
                    config["transforms"].append(dict(service, name=f"branch_{branch}", input=branch, on_success="output"))
        if case == "serial":
            source["on_success"] = "raw"
            config["aggregations"].insert(
                0,
                {
                    "name": "buffer",
                    "plugin": "batch_rank",
                    "input": "raw",
                    "on_success": "texts",
                    "on_error": "discard",
                    "output_mode": "passthrough",
                    "options": {"schema": {"mode": "observed"}, "value_field": "value"},
                },
            )
    else:
        rows = [{"id": 1}]
        del config["aggregations"]
        config["gates"] = [
            {
                "name": "forker",
                "input": "raw",
                "condition": "True",
                "on_error": "discard",
                "routes": {"true": "fork", "false": "output"},
                "fork_to": list("abc"),
            }
        ]
        service = config["transforms"][1]
        config["transforms"] = [dict(service, name=f"service_{x}", input=x, on_success=f"done_{x}") for x in "abc"]
        merge = {"name": "merged", "branches": {x: f"done_{x}" for x in "abc"}, "policy": case, "merge": "nested", "on_success": "output"}
        if case in ("quorum", "full"):
            merge.update(policy="quorum", quorum_count=2 if case == "quorum" else 3)
        if case == "best_effort":
            merge["timeout_seconds"] = 60
        config["coalesce"] = [merge]
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("case", ["split", "plain", "serial", "routed", "forked", "quorum", "first", "best_effort", "require_all", "full"])
def test_join_depends_on_arrival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    settings = _arrival_settings(tmp_path, case)
    spawn = multiprocessing.get_context("spawn")
    ready, release = spawn.Event(), spawn.Event()
    leader = spawn.Process(target=_lead, args=(["run", "-s", str(settings)], ready, release, False))
    run = FollowerProcessor.run

    def drain(worker: FollowerProcessor, ctx: Any) -> Any:
        release.set()
        return run(worker, ctx)

    monkeypatch.setattr(FollowerProcessor, "run", drain)
    leader.start()
    try:
        assert ready.wait(60), leader.exitcode
        with closing(sqlite3.connect(tmp_path / "audit.db")) as db:
            ((run_id,),) = db.execute("select run_id from runs").fetchall()
            before = _snapshot(db)
            result = CliRunner().invoke(app, ["join", run_id, "-s", str(settings)])
            if case in ("plain", "routed", "require_all", "full"):
                assert result.exit_code == 0, result.output
                assert db.execute("select status from run_workers where role='follower'").fetchall() == [("departed",)]
            else:
                assert result.exit_code == 1, result.output
                assert _snapshot(db) == before
                if case in ("split", "serial", "forked"):
                    assert '"pairs"' in result.stderr and "order" in result.stderr
                else:
                    assert '"merged"' in result.stderr and "branches" in result.stderr
            release.set()
            leader.join(60)
            assert leader.exitcode == (1 if case in ("first", "quorum") else 0)
            if case in ("plain", "split", "serial", "routed"):
                assert json.loads((tmp_path / "output.jsonl").read_text())["report_body"] == "a b c d e f"
    finally:
        if leader.is_alive():
            leader.kill()
        leader.join()


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(
    ("trigger", "refuse", "kill"),
    [
        ("count: 2", True, False),
        ("count: 2", True, True),
        ("condition: \"row['batch_count'] >= 2\"", True, False),
        ("condition: \"row.get('batch_count') >= 2\"", True, False),
        ("count: 2, timeout_seconds: 3600", True, False),
        ("", False, False),
        ("timeout_seconds: 3600", False, False),
        ("condition: \"row['batch_age_seconds'] > 3600\"", False, False),
        ("none", False, False),
        ("collector", False, False),
    ],
)
def test_join_while_grouping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str, refuse: bool, kill: bool) -> None:
    settings = _settings(tmp_path, trigger)
    if kill:
        settings = settings.rename(tmp_path / "grouping.yaml")
    spawn = multiprocessing.get_context("spawn")
    ready, release = spawn.Event(), spawn.Event()
    leader = spawn.Process(target=_lead, args=(["run", "-s", str(settings)], ready, release, refuse))
    run = FollowerProcessor.run

    def drain(worker: FollowerProcessor, ctx: Any) -> Any:
        # Admission has committed. Let the leader and follower finish together.
        release.set()
        return run(worker, ctx)

    monkeypatch.setattr(FollowerProcessor, "run", drain)
    leader.start()
    try:
        assert ready.wait(60), leader.exitcode
        with closing(sqlite3.connect(tmp_path / "audit.db")) as db:
            ((run_id,),) = db.execute("select run_id from runs").fetchall()
            before = _snapshot(db)
            assert all(before)
            args = ["join", run_id, "-s", str(settings)]
            runner = CliRunner()
            result = runner.invoke(app, args)
            if refuse:
                reason = (
                    'The step "pairs" groups rows by count. A second worker could change the groups and the results, '
                    "so this run takes one worker only. The worker that is running finishes it alone. "
                    f"If that worker has stopped, wait 80 seconds, then use `elspeth resume {run_id} --settings <settings_file>`."
                )
                assert result.exit_code == 1, result.output
                assert f"Cannot join run {run_id}: {reason}" in result.stderr
                assert _snapshot(db) == before
                result = runner.invoke(app, [*args, "-f", "json"])
                assert result.exit_code == 1, result.output
                assert json.loads(result.stderr) == {"event": "join_refused", "run_id": run_id, "reason": reason}
                assert _snapshot(db) == before
            else:
                if trigger != "none":
                    assert result.exit_code == 1, result.output
                    assert '"pairs"' in result.stderr and "order" in result.stderr
                    assert _snapshot(db) == before
                    # Keep the successful drain proof for every original split shape.
                    with exercise_restricted_follower():
                        result = runner.invoke(app, args)
                assert result.exit_code == 0, result.output
                assert db.execute("select status from run_workers where role='follower'").fetchall() == [("departed",)]
            if kill:
                leader.kill()
                leader.join(30)
                assert leader.exitcode is not None and leader.exitcode != 0
                with closing(LandscapeDB.from_url(f"sqlite:///{tmp_path}/audit.db")) as store:
                    expire_leader_seat(store, run_id)
                advice = json.loads(result.stderr)["reason"].split("`")[1].split()
                assert advice[0] == "elspeth" and advice[-1] == "<settings_file>"
                resume = [*advice[1:-1], str(settings)]
                result = runner.invoke(app, resume)
                assert result.exit_code == 0 and "--execute" in result.output, result.output
                # The run that goes on takes one worker only as well.
                # A killed process never acknowledges its event, so this one gets its own.
                ready, release = spawn.Event(), spawn.Event()
                leader = spawn.Process(target=_lead, args=(resume, ready, release, refuse))
                leader.start()
                assert ready.wait(60), leader.exitcode
                before = _snapshot(db)
                result = runner.invoke(app, args)
                assert result.exit_code == 1, result.output
                assert f"Cannot join run {run_id}: {reason}" in result.stderr
                assert _snapshot(db) == before
            release.set()
            leader.join(60)
            assert leader.exitcode == 0
            assert db.execute("select status from runs").fetchall() == [("completed",)]
            if refuse:
                groups: dict[str, list[int]] = {}
                for batch, index in db.execute(
                    "select b.batch_id, p.ordinal from batch_members b join token_parents p using(token_id) order by b.ordinal"
                ):
                    groups.setdefault(batch, []).append(index)
                assert sorted(groups.values()) == [[0, 1], [2, 3]]
                assert [json.loads(line)["sum"] for line in (tmp_path / "output.jsonl").read_text().splitlines()] == [1, 5]
    finally:
        if leader.is_alive():
            leader.kill()
        leader.join()
