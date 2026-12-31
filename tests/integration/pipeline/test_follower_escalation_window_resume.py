"""Resume a nested coalesce after a follower records losses and the leader stops."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Connection

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import PipelineRow, RowResult
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig, RuntimeRetryConfig
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.enums import FrameKind, NodeStateStatus, RunStatus
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.contracts.types import CoalesceName
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import CheckpointSettings, ElspethSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.group_bindings import GroupBinding
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    run_sources_table,
    runs_table,
    scheduler_events_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sink_bindings_for_runtime,
    execution_sinks_for_runtime,
    sink_effect_modes_from_runtime_bindings,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.engine.orchestrator.types import PipelineConfig
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.landscape import expire_lease
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins
from tests.helpers.group_loss_facts import group_loss_facts

_DEEP_ROSTERS = {
    "merge_deep_x": frozenset({"deep_x1", "deep_x2"}),
    "merge_deep_y": frozenset({"deep_y1", "deep_y2"}),
}
_ROSTERS = {
    **_DEEP_ROSTERS,
    "merge_inner": frozenset({"inner_a1", "inner_a2"}),
    "merge_outer": frozenset({"outer_a", "outer_b"}),
}
_LEAVES = frozenset().union(*_DEEP_ROSTERS.values())
_ALL_LOST = frozenset({"'x1'", "'x2'", "'y1'", "'y2'"})
_PARTIAL_LOST = frozenset({"'x1'", "'y1'"})
_DOC = {"id": 1, "value": 10, "items": [1, 2], "more": [7, 8]}


def _mark(name: str, source: str, target: str, value: str) -> str:
    return f"""
  - name: {name}
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{{{mode: observed}}}}
      operations: [{{{{target: {name}, expression: "'{value}'"}}}}]"""


_FOUR_LEAVES = (
    """
sources:
  docs:
    plugin: json
    on_success: buffered
    options:
      path: {input_path}
      format: jsonl
      on_validation_failure: discard
      schema: {{mode: observed}}
concurrency:
  max_workers: 1
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {out_path}
      format: jsonl
      schema: {{mode: observed}}
aggregations:
  - name: eof_buffer
    plugin: test_passthrough_identity_batch
    input: buffered
    on_success: fork_input
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
gates:
  - name: outer_fork
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [outer_a, outer_b]
  - name: inner_fork
    input: outer_a
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [inner_a1, inner_a2]
  - name: deep_fork_x
    input: inner_a1
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [deep_x1, deep_x2]
  - name: deep_fork_y
    input: inner_a2
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [deep_y1, deep_y2]
transforms:"""
    + _mark("mark_x1", "deep_x1", "in_x1", "x1")
    + _mark("mark_x2", "deep_x2", "in_x2", "x2")
    + _mark("mark_y1", "deep_y1", "in_y1", "y1")
    + _mark("mark_y2", "deep_y2", "in_y2", "y2")
    + _mark("tail_b", "outer_b", "b_1", "b")
    + _mark("tail_b2", "b_1", "b_out", "b2")
    + """
coalesce:
  - name: merge_deep_x
    branches: {{deep_x1: in_x1, deep_x2: in_x2}}
    policy: require_all
    merge: nested
  - name: merge_deep_y
    branches: {{deep_y1: in_y1, deep_y2: in_y2}}
    policy: require_all
    merge: nested
  - name: merge_inner
    branches: {{inner_a1: merge_deep_x, inner_a2: merge_deep_y}}
    policy: require_all
    merge: nested
  - name: merge_outer
    branches: {{outer_a: merge_inner, outer_b: b_out}}
    policy: require_all
    merge: nested
    on_success: out
"""
)

# A row routed to a sink has no outcome yet when its member's loss is staged.
_FOUR_ROUTED_LEAVES = _FOUR_LEAVES.replace("on_error: discard\n    options:\n      schema", "on_error: out\n    options:\n      schema")

TransformProcess = Callable[[ValueTransform, PipelineRow, TransformContext], TransformResult]


def _lose(expressions: frozenset[str], original: TransformProcess) -> TransformProcess:
    def process(transform: ValueTransform, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        if transform._operations[0].expression in expressions:
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return original(transform, row, ctx)

    return process


@dataclass
class _Run:
    root: Path
    db: LandscapeDB
    settings: ElspethSettings
    config: PipelineConfig
    graph: ExecutionGraph
    checkpoints: CheckpointManager
    orchestrator: Orchestrator
    payload_store: FilesystemPayloadStore

    def run(self) -> None:
        catalog_sha256, catalog_source = read_openrouter_catalog_snapshot_id()
        self.orchestrator.run(
            self.config,
            graph=self.graph,
            settings=self.settings,
            payload_store=self.payload_store,
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
        )

    def drain_follower(self, run_id: str, *, once: bool = False, worker: str = "follower-window", start_plugins: bool = False) -> str:
        binding = require_ready_payload_root(self.db, self.payload_store.base_path)
        admission = RecorderFactory(self.db)
        run = admission.run_lifecycle.get_run(run_id)
        assert run is not None
        worker_id = f"worker:{worker}:{run_id}"
        member = admission.run_coordination.admit_follower(
            run_id=run_id, worker_id=worker_id, config_hash=run.config_hash, window_seconds=80, payload_binding=binding
        )
        try:
            store = member_payload_store(
                self.db, binding=binding, member_token=member, dependencies=PayloadDependencyPlan.from_graph(self.graph)
            )
            factory = RecorderFactory(self.db, payload_store=store)
            follower = build_follower_processor(
                factory=factory,
                member_token=member,
                graph=self.graph,
                config=self.config,
                payload_store=store,
                retry_config=RuntimeRetryConfig.from_settings(self.settings.retry),
            )
            # The synchronous interleave shares the already-started ValueTransforms. Another process starts its own.
            ctx = PluginContext(
                run_id=run_id,
                config={},
                landscape=factory.plugin_audit_writer(),
                payload_store=store,
                member_token=member,
            )
            if start_plugins:
                for transform in self.config.transforms:
                    transform.on_start(ctx)
            # A drain may return after a single failure when it owns no pending continuations.
            ready = _ready_work_ids(self.db, run_id)
            while ready:
                follower._processor.drain_follower_ready_work(ctx)
                if once:
                    break
                remaining = _ready_work_ids(self.db, run_id)
                assert remaining < ready, (ready, remaining)
                ready = remaining
        finally:
            admission.run_coordination.depart_worker(member_token=member)
        return worker_id


def _build(
    root: Path,
    purpose: SinkEffectExecutionPurpose,
    *,
    pipeline: str = _FOUR_LEAVES,
    docs: Sequence[Mapping[str, Any]] = (_DOC,),
    db_url: str | None = None,
) -> _Run:
    root.mkdir(parents=True, exist_ok=True)
    input_path = root / "docs.jsonl"
    if purpose is SinkEffectExecutionPurpose.FRESH:
        input_path.write_text("".join(json.dumps(doc) + "\n" for doc in docs))
    settings = load_settings_from_yaml_string(pipeline.format(input_path=input_path, out_path=root / "out.jsonl"))
    with passthrough_batch_plugins():
        bundle = instantiate_plugins_from_config(settings, preflight_mode=True, sink_effect_purpose=purpose)
    sinks = execution_sinks_for_runtime(settings, bundle.sinks)
    if purpose is SinkEffectExecutionPurpose.RESUME:
        for sink in sinks.values():
            sink.configure_for_resume()
    modes = sink_effect_modes_from_runtime_bindings(
        sinks,
        execution_sink_bindings_for_runtime(settings, bundle.sink_effect_bindings),
        purpose=purpose,
        configured_options={name: settings.sinks[name].options for name in sinks},
    )
    admission = validate_pipeline_sink_effect_capabilities(
        sinks, configured_modes=modes, required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        coalesce_settings=list(settings.coalesce),
        max_bound_region_depth=settings.max_bound_region_depth,
    )
    graph.validate()
    graph.validate_edge_compatibility()
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
        sink_effect_modes=modes,
        sink_effect_admission=admission,
    )
    db = LandscapeDB.from_url(db_url or f"sqlite:///{root / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    orchestrator = Orchestrator(
        db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    return _Run(root, db, settings, config, graph, checkpoints, orchestrator, FilesystemPayloadStore(root / "payloads"))


def _lost_branches_in(value: object) -> list[tuple[tuple[str, str], ...]]:
    if isinstance(value, dict):
        found = [tuple(sorted(value["branches_lost"].items()))] if isinstance(value.get("branches_lost"), dict) else []
        return found + [inner for child in value.values() for inner in _lost_branches_in(child)]
    if isinstance(value, list):
        return [inner for child in value for inner in _lost_branches_in(child)]
    return []


def _record(run: _Run) -> tuple[Any, ...]:
    """Compare settlement facts across runs without their generated identities."""
    with run.db.connection() as conn:
        status = str(conn.execute(select(runs_table.c.status)).scalar_one())
        outcomes = Counter(
            (str(outcome), str(path))
            for outcome, path in conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)
            )
        )
        verdicts = tuple(sorted(str(reason) for (reason,) in conn.execute(select(collector_group_failures_table.c.failure_reason))))
        losses = group_loss_facts(conn)
        contexts = [json.loads(value) for (value,) in conn.execute(select(node_states_table.c.context_after_json)) if value]
        errors = [json.loads(value) for (value,) in conn.execute(select(node_states_table.c.error_json)) if value]
    sinks = tuple(
        (path.name, sorted(path.read_text().splitlines())) for path in sorted(run.root.glob("*.jsonl")) if path.name != "docs.jsonl"
    )
    lost = Counter(record for context in contexts for record in _lost_branches_in(context))
    causes = Counter(
        (error["failure_reason"], tuple(sorted(error.get("branches_arrived", ()))))
        for error in errors
        if isinstance(error, dict) and "failure_reason" in error
    )
    return status, tuple(sorted(outcomes.items())), verdicts, sinks, losses, tuple(sorted(lost.items())), tuple(sorted(causes.items()))


_frames = token_lineage_frames_table
_work = token_work_items_table
_events = scheduler_events_table
_outcomes = token_outcomes_table
_work_frames = _work.join(_frames, and_(_frames.c.run_id == _work.c.run_id, _frames.c.token_id == _work.c.token_id))


def _ready_work_ids(db: LandscapeDB, run_id: str) -> set[str]:
    with db.connection() as conn:
        return set(
            conn.execute(
                select(_work.c.work_item_id).where(_work.c.run_id == run_id, _work.c.status == TokenWorkStatus.READY.value)
            ).scalars()
        )


def _ready_leaves(conn: Connection, run_id: str) -> dict[str, str]:
    query = (
        select(_frames.c.member_key, _frames.c.token_id)
        .select_from(_work_frames)
        .where(
            _work.c.run_id == run_id,
            _work.c.status == TokenWorkStatus.READY.value,
            _frames.c.kind == FrameKind.FORK.value,
            _frames.c.member_key.in_(_LEAVES),
        )
    )
    rows = conn.execute(query).tuples().all()
    ready = dict(rows)
    assert len(ready) == len(rows), rows
    return ready


def _arrivals(conn: Connection, run_id: str, closer: str, group_id: str) -> set[str]:
    return set(
        conn.execute(
            select(_frames.c.member_key)
            .select_from(_work_frames)
            .where(
                _work.c.run_id == run_id,
                _frames.c.group_id == group_id,
                _work.c.barrier_blocked_at.is_not(None),
                or_(_work.c.coalesce_name == closer, _work.c.barrier_key == closer),
            )
        ).scalars()
    )


def _live_outer_a(conn: Connection, run_id: str, group_id: str) -> list[str]:
    return list(
        conn.execute(
            select(_frames.c.token_id).where(
                _frames.c.run_id == run_id,
                _frames.c.group_id == group_id,
                _frames.c.member_key == "outer_a",
                ~select(_outcomes.c.outcome_id)
                .where(_outcomes.c.run_id == run_id, _outcomes.c.token_id == _frames.c.token_id, _outcomes.c.completed == 1)
                .exists(),
            )
        ).scalars()
    )


def _assert_cut(run: _Run, *, all_lost: bool) -> str:
    with run.db.connection() as conn:
        run_id, status = conn.execute(select(runs_table.c.run_id, runs_table.c.status)).one()
        assert status in {RunStatus.RUNNING.value, RunStatus.FAILED.value}
        lifecycle = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalars().all()
        assert lifecycle == ["exhausted"]

        groups = {}
        for closer, roster in _ROSTERS.items():
            (group_id,) = (
                conn.execute(
                    select(_frames.c.group_id)
                    .where(_frames.c.run_id == run_id, _frames.c.kind == FrameKind.FORK.value, _frames.c.member_key.in_(roster))
                    .distinct()
                )
                .scalars()
                .all()
            )
            groups[closer] = group_id

        loss_columns = group_losses_table.c
        losses = conn.execute(select(group_losses_table).where(loss_columns.run_id == run_id)).all()
        for closer, roster in _DEEP_ROSTERS.items():
            group_id = groups[closer]
            declared = conn.execute(
                select(group_records_table.c.member_count).where(
                    group_records_table.c.run_id == run_id, group_records_table.c.group_id == group_id
                )
            ).scalar_one()
            assert declared == len(roster)
            deep_losses = [loss for loss in losses if loss.closer_name == closer and loss.group_id == group_id]
            lost = {loss.member_key for loss in deep_losses}
            arrived = _arrivals(conn, run_id, closer, group_id)
            if all_lost:
                assert lost == roster, (closer, lost)
                assert not arrived, (closer, arrived)
            else:
                assert lost == {member for member in roster if member.endswith("1")}, (closer, lost)
                assert arrived == {member for member in roster if member.endswith("2")}, (closer, arrived)
            assert all(loss.adopted_epoch is not None for loss in deep_losses), deep_losses

        inner_losses = {(loss.group_id, loss.member_key, loss.reason) for loss in losses if loss.closer_name == "merge_inner"}
        if all_lost:
            assert not inner_losses, inner_losses
        else:
            assert inner_losses == {(groups["merge_inner"], member, "group_failed") for member in _ROSTERS["merge_inner"]}
        assert not _live_outer_a(conn, run_id, groups["merge_outer"])
        return str(run_id)


class _Cut(RuntimeError):
    """Interrupt the leader while it replays the follower's losses."""


def _interrupt_in_follower_window(run: _Run, monkeypatch: pytest.MonkeyPatch, expressions: frozenset[str]) -> bool:
    intake = RowProcessor._run_barrier_intake_pass
    handed_off = False
    cut_at_escalation = False

    def stage_cut(_coordinator: BarrierIntakeCoordinator, spec: GroupLossSpec, *, frame_kind: FrameKind, binding: GroupBinding) -> None:
        nonlocal cut_at_escalation
        cut_at_escalation = True
        raise _Cut("before the first escalation write")

    def interleave(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal handed_off
        if handed_off:
            return intake(processor, ctx)
        with run.db.connection() as conn:
            ready = _ready_leaves(conn, ctx.run_id)
        if ready.keys() != _LEAVES:
            return intake(processor, ctx)

        # The class-wide patch is also entered by the follower's own drain.
        handed_off = True
        worker_id = run.drain_follower(ctx.run_id)
        with run.db.connection() as conn:
            losses = conn.execute(select(group_losses_table).where(group_losses_table.c.run_id == ctx.run_id)).all()
        expected = {token_id for member, token_id in ready.items() if repr(member.removeprefix("deep_")) in expressions}
        assert {loss.token_id for loss in losses if loss.recorded_by == worker_id} == expected
        assert all(loss.adopted_epoch is None for loss in losses)
        assert len(losses) == len(expected)

        with monkeypatch.context() as cut:
            cut.setattr(BarrierIntakeCoordinator, "_stage_escalation_loss", stage_cut)
            _results, continuations = intake(processor, ctx)
            assert not continuations, continuations
        raise _Cut("after the single intake pass")

    with monkeypatch.context() as patch:
        patch.setattr(RowProcessor, "_run_barrier_intake_pass", interleave)
        with pytest.raises(_Cut):
            run.run()
    assert handed_off
    return cut_at_escalation


def _resume(run: _Run, run_id: str) -> tuple[bool, ResumeRefusalCause | None]:
    recovery = RecoveryManager(run.db, run.checkpoints)
    try:
        point = recovery.get_resume_point(run_id, run.graph)
    except NonResumableRunError as error:
        return False, error.cause
    run.orchestrator.resume(
        resume_point=point,
        config=run.config,
        graph=run.graph,
        settings=run.settings,
        payload_store=run.payload_store,
    )
    return True, None


_AUDIT_TABLES = (
    (group_losses_table, "loss_id"),
    (node_states_table, "state_id"),
    (token_outcomes_table, "outcome_id"),
)
_TERMINAL_STATES = {NodeStateStatus.COMPLETED.value, NodeStateStatus.FAILED.value}
type Ledger = dict[str, dict[str, Mapping[Any, Any]]]


def _ledger(run: _Run) -> Ledger:
    """Snapshot every column of the three ledgers, keyed by primary key."""
    with run.db.connection() as conn:
        return {table.name: {row[key]: row for row in conn.execute(select(table)).mappings()} for table, key in _AUDIT_TABLES}


def _parsed_error(row: Mapping[Any, Any]) -> dict[str, Any] | None:
    if row["error_json"] is None:
        return None
    error = json.loads(row["error_json"])
    assert isinstance(error, dict)
    return error


def _assert_preserved(before: Ledger, after: Ledger, control: Ledger, *, outer_node_id: str) -> None:
    def normalized_node_id(node: str) -> str:
        # The source node ID includes the input-path hash.
        return "source_docs" if node.startswith("source_docs_") else node

    def descriptor(table: str, row: Mapping[Any, Any], *, include_node_cause: bool) -> tuple[object, ...]:
        if table == group_losses_table.name:
            return (table, row["closer_name"], row["member_key"], row["reason"], row["adopted_epoch"] is not None)
        if table == node_states_table.name:
            state = (table, normalized_node_id(row["node_id"]), row["status"])
            if include_node_cause:
                error = _parsed_error(row)
                return (*state, error.get("failure_reason") if error is not None else None)
            return state
        assert table == token_outcomes_table.name
        return (table, row["outcome"], row["path"], row["completed"], row["error_hash"])

    # (a1) Every pre-cut terminal row is unchanged at its original primary key.
    for table, _key in _AUDIT_TABLES:
        for key, row in before[table.name].items():
            if table == node_states_table and row["status"] == NodeStateStatus.OPEN.value:
                continue
            assert after[table.name].get(key) == row, ("(a1)", table.name, key)

    # (a2) Pre-cut open states stay open or close, preserving populated fields other than status.
    open_states = {key: row for key, row in before[node_states_table.name].items() if row["status"] == NodeStateStatus.OPEN.value}
    resumed_states = after[node_states_table.name]
    for key, row in open_states.items():
        assert key in resumed_states, ("(a2)", key)
        current = resumed_states[key]
        assert current["status"] == NodeStateStatus.OPEN.value or current["status"] in _TERMINAL_STATES, ("(a2)", key)
        assert all(current[column] == value for column, value in row.items() if column != "status" and value is not None), ("(a2)", key)

    # (a3) Resume closes the expected states with the control's status and parsed error.
    control_closures: defaultdict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for row in control[node_states_table.name].values():
        if row["status"] in _TERMINAL_STATES:
            control_closures[row["node_id"]].append(row)

    expected_closures = 0
    closed_nodes = []
    for key, row in open_states.items():
        current = resumed_states[key]
        node = row["node_id"]
        if node in control_closures:
            expected_closures += 1
        if current["status"] == NodeStateStatus.OPEN.value:
            continue

        assert len(control_closures.get(node, ())) == 1, ("(a3)", node)
        (control_row,) = control_closures[node]
        assert current["status"] == control_row["status"], ("(a3)", node)
        assert _parsed_error(current) == _parsed_error(control_row), ("(a3)", node)
        closed_nodes.append(node)
    assert len(closed_nodes) == expected_closures, ("(a3)", closed_nodes, expected_closures)
    assert closed_nodes == [outer_node_id], ("(a3)", closed_nodes, outer_node_id)

    # (b) Every resume addition has a one-to-one counterpart in the control, including node causes.
    additions = Counter(
        descriptor(table, row, include_node_cause=True)
        for table, rows in after.items()
        for key, row in rows.items()
        if key not in before[table]
    )
    control_descriptors = Counter(
        descriptor(table, row, include_node_cause=True) for table, rows in control.items() for row in rows.values()
    )
    assert additions <= control_descriptors, ("(b)", additions - control_descriptors)

    # (c) Each control row has a resumed counterpart, and no node the control closes remains open.
    resumed_c = Counter(descriptor(table, row, include_node_cause=False) for table, rows in after.items() for row in rows.values())
    control_c = Counter(descriptor(table, row, include_node_cause=False) for table, rows in control.items() for row in rows.values())
    missing = control_c - resumed_c
    assert not missing, ("(c)", missing)
    still_open = {normalized_node_id(row["node_id"]) for row in resumed_states.values() if row["status"] == NodeStateStatus.OPEN.value}
    open_when_closed = still_open.intersection(normalized_node_id(node) for node in control_closures)
    assert not open_when_closed, ("(c)", sorted(open_when_closed))


def test_follower_all_lost_escalation_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ValueTransform, "process", _lose(_ALL_LOST, ValueTransform.process))
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH)
    try:
        control.run()
        expected = _record(control)
    finally:
        control.db.close()

    window = _build(tmp_path / "window", SinkEffectExecutionPurpose.FRESH)
    try:
        assert _interrupt_in_follower_window(window, monkeypatch, _ALL_LOST)
        run_id = _assert_cut(window, all_lost=True)
    finally:
        window.db.close()

    resumed = _build(window.root, SinkEffectExecutionPurpose.RESUME)
    try:
        admitted, cause = _resume(resumed, run_id)
        assert admitted, cause
        assert _record(resumed) == expected
    finally:
        resumed.db.close()


def test_follower_consumed_members_preserve_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ValueTransform, "process", _lose(_PARTIAL_LOST, ValueTransform.process))
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH)
    try:
        control.run()
        outer_node_id = str(control.graph.get_coalesce_id_map()[CoalesceName("merge_outer")])
        control_rows = _ledger(control)
    finally:
        control.db.close()

    window = _build(tmp_path / "window", SinkEffectExecutionPurpose.FRESH)
    try:
        # The cut fires after replay has already committed the merge_inner losses
        # in its release transaction.
        assert _interrupt_in_follower_window(window, monkeypatch, _PARTIAL_LOST)
        run_id = _assert_cut(window, all_lost=False)
        before = _ledger(window)
    finally:
        window.db.close()

    resumed = _build(window.root, SinkEffectExecutionPurpose.RESUME)
    try:
        admitted, cause = _resume(resumed, run_id)
        assert admitted, cause
        resumed_rows = _ledger(resumed)
        _assert_preserved(before, resumed_rows, control_rows, outer_node_id=outer_node_id)

        # This shows (c) can fire. A dropped resume write is caught earlier by the run's end-of-run invariants or by (a3).
        losses = group_losses_table.name
        outcomes = token_outcomes_table.name
        (loss_key,) = (
            key
            for key, row in resumed_rows[losses].items()
            if (row["closer_name"], row["member_key"], row["reason"]) == ("merge_outer", "outer_a", "group_failed")
        )
        (outcome_key,) = resumed_rows[outcomes].keys() - before[outcomes].keys()
        for table, key in ((losses, loss_key), (outcomes, outcome_key)):
            assert key in resumed_rows[table] and key not in before[table], (table, key)
            tampered = {name: rows.copy() for name, rows in resumed_rows.items()}
            del tampered[table][key]
            with pytest.raises(AssertionError) as removed:
                _assert_preserved(before, tampered, control_rows, outer_node_id=outer_node_id)
            assert "(c)" in str(removed.value)

        tampered = {name: rows.copy() for name, rows in resumed_rows.items()}
        original = resumed_rows[outcomes][outcome_key]
        different_hash = "0" * 16 if original["error_hash"] != "0" * 16 else "1" * 16
        tampered[outcomes][outcome_key] = {**original, "error_hash": different_hash}
        with pytest.raises(AssertionError, match=r"\(b\)"):
            _assert_preserved(before, tampered, control_rows, outer_node_id=outer_node_id)
    finally:
        resumed.db.close()


@pytest.mark.parametrize("taken_over", [False, True], ids=["keeps-its-claim", "loses-its-claim"])
def test_a_follower_that_fails_with_a_staged_loss_leaves_no_loss_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken_over: bool
) -> None:
    """The follower stops on an error after it staged a member's loss, and the leader runs the row again.

    The failed claim keeps the row undecided, and the leader takes it back at the end of its input. With
    ``taken_over`` the leader reaps the claim while the follower is failing.
    """
    monkeypatch.setattr(ValueTransform, "process", _lose(_ALL_LOST, ValueTransform.process))
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES)
    try:
        control.run()
        expected = _record(control)
    finally:
        control.db.close()

    run = _build(tmp_path / "failing", SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES)
    intake = RowProcessor._run_barrier_intake_pass
    settle = RowProcessor._settle_member_losses
    mark_failed = TokenSchedulerRepository.mark_failed
    dispositions: list[tuple[str, tuple[GroupLossSpec, ...]]] = []
    handed_off = False

    def interleave(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal handed_off
        with run.db.connection() as conn:
            ready = _ready_leaves(conn, ctx.run_id)
        if handed_off or ready.keys() != _LEAVES:
            return intake(processor, ctx)

        # The class-wide patch is also entered by the follower's own drain.
        handed_off = True

        def stage_then_fail(*args: Any, **kwargs: Any) -> list[RowResult]:
            settle(*args, **kwargs)
            raise _Cut("after the loss was staged")

        def fail_the_claim(scheduler: TokenSchedulerRepository, **kwargs: Any) -> Any:
            dispositions.append((kwargs["work_item_id"], kwargs["group_losses"]))
            if taken_over:
                expire_lease(run.db.engine, kwargs["work_item_id"])
                assert processor._scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0) == 1
            return mark_failed(scheduler, **kwargs)

        leader = processor._coordination_token
        with monkeypatch.context() as patch:
            patch.setattr(RowProcessor, "_settle_member_losses", stage_then_fail)
            patch.setattr(TokenSchedulerRepository, "mark_failed", fail_the_claim)
            with nullcontext() if taken_over else pytest.raises(_Cut):
                run.drain_follower(ctx.run_id, once=True)
        return intake(processor, ctx)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(RowProcessor, "_run_barrier_intake_pass", interleave)
            run.run()
        [(work_item_id, losses)] = dispositions
        assert losses == ()
        with run.db.connection() as conn:
            run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
            returned = conn.execute(
                select(_events.c.event_type).where(
                    _events.c.run_id == run_id, _events.c.context_json == canonical_json({"previous_work_item_id": work_item_id})
                )
            ).scalar_one()
        assert returned == ("recover_expired_lease" if taken_over else "resume_requeue_failed")
    finally:
        run.db.close()

    ended = _build(run.root, SinkEffectExecutionPurpose.RESUME, pipeline=_FOUR_ROUTED_LEAVES)
    try:
        assert _record(ended) == expected
        with ended.db.connection() as conn:
            unadopted = conn.execute(select(func.count()).where(group_losses_table.c.adopted_epoch.is_(None))).scalar_one()
        assert unadopted == 0
    finally:
        ended.db.close()


def test_a_follower_repeats_a_loss_whose_groups_had_already_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The last leaf fails three groups at once, and the leader stops before that leaf's own loss is written.

    Under resume a follower runs the leaf again and records the loss. The leader finds
    its group closed, and must still carry the failure outwards, once.
    """
    monkeypatch.setattr(ValueTransform, "process", _lose(frozenset({"'y2'"}), ValueTransform.process))
    control = _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES)
    try:
        control.run()
        expected = _record(control)
    finally:
        control.db.close()

    stopped = _build(tmp_path / "stopped", SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES)
    close_claim = TokenSchedulerRepository.mark_pending_sink
    interrupted: list[str] = []

    def stop_before_the_loss_commits(scheduler: TokenSchedulerRepository, **kwargs: Any) -> Any:
        if kwargs["group_losses"]:
            interrupted.append(kwargs["work_item_id"])
            raise _Cut("before the claim closes")
        return close_claim(scheduler, **kwargs)

    try:
        with monkeypatch.context() as patch, pytest.raises(_Cut):
            patch.setattr(TokenSchedulerRepository, "mark_pending_sink", stop_before_the_loss_commits)
            stopped.run()
        [work_item_id] = interrupted
        with stopped.db.connection() as conn:
            run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
            assert conn.execute(select(func.count()).select_from(group_losses_table)).scalar_one() == 0
        expire_lease(stopped.db.engine, work_item_id)
    finally:
        stopped.db.close()

    resumed = _build(stopped.root, SinkEffectExecutionPurpose.RESUME, pipeline=_FOUR_ROUTED_LEAVES)
    intake = RowProcessor._run_barrier_intake_pass
    followers: list[str] = []

    def interleave(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        with resumed.db.connection() as conn:
            ready = _ready_leaves(conn, ctx.run_id)
        if not followers and ready.keys() == {"deep_y2"}:
            # The class-wide patch is also entered by the follower's own drain.
            followers.append("handed off")
            followers.append(resumed.drain_follower(ctx.run_id))
        return intake(processor, ctx)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(RowProcessor, "_run_barrier_intake_pass", interleave)
            admitted, cause = _resume(resumed, run_id)
        assert admitted, cause
        assert len(followers) == 2
        # The middle group had failed before any member arrived and before its loss was written, so the record
        # does not show it. It fails again with one member there, and its recorded cause names that member.
        assert _record(resumed)[:-1] == expected[:-1]
        with resumed.db.connection() as conn:
            losses = conn.execute(select(group_losses_table)).all()
        assert Counter(loss.closer_name for loss in losses) == {"merge_deep_y": 1, "merge_inner": 1, "merge_outer": 1}
        assert [loss.closer_name for loss in losses if loss.recorded_by == followers[1]] == ["merge_deep_y"]
        assert all(loss.adopted_epoch is not None for loss in losses)
    finally:
        resumed.db.close()
