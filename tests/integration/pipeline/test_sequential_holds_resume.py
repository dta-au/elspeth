"""A stop or a fault while a later holding step holds rows that an earlier holding step released.

A row can be held more than once in its life: a passthrough aggregation
releases the token it held, a row union releases its branch tokens, and every
other holding step hands a new token to whatever follows it. Resume must
accept such a history. Here every ordered pair of holding step kinds the graph
build accepts runs behind an end-of-source buffer (the source is then
exhausted before anything is released, which is what makes a cut resumable)
with several rows, is cut at each distinct held state after the source is
exhausted, is resumed, and must end exactly as the uninterrupted run does.

A stop sets the stop signal. A fault is an exception raised from the
stop-signal read; its resume uses a newly opened database, a rebuilt graph and
new plugin instances in the same test process. It is not a killed
operating-system process.

Every run here has one worker.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph, GraphValidationError
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import (
    node_states_table,
    run_sources_table,
    runs_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sink_bindings_for_runtime,
    execution_sinks_for_runtime,
    sink_effect_modes_from_runtime_bindings,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins
from tests.helpers.group_loss_facts import group_loss_facts

Sections = dict[str, str]
Step = Callable[[str, str, str, int | None], Sections]
_AGGREGATIONS = frozenset({"passthrough", "transform"})

_SECTION_ORDER = ("queues", "gates", "transforms", "aggregations", "coalesce", "row_unions", "collectors", "scopes")
# Five rows of two items each: a count-2 aggregation releases twice while the
# source is read and keeps the fifth row until the end of the source.
DOCS: list[dict[str, Any]] = [{"id": index, "v": index * 10, "items": [index, index + 100]} for index in range(1, 6)]


def _mark(name: str, source: str, target: str) -> str:
    return f"""
  - name: {name}
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: {name}
          expression: "1"
"""


def _aggregation(name: str, source: str, target: str, mode: str, count: int | None) -> str:
    """An identity aggregation that flushes every ``count`` rows, or only at the end of the source."""
    trigger = "{}" if count is None else f"{{count: {count}}}"
    return f"""
  - name: {name}
    plugin: test_passthrough_identity_batch
    input: {source}
    on_success: {target}
    on_error: discard
    trigger: {trigger}
    output_mode: {mode}
    options:
      schema: {{mode: observed}}
"""


def _passthrough(name: str, source: str, target: str, count: int | None) -> Sections:
    return {"aggregations": _aggregation(name, source, target, "passthrough", count)}


def _transform_mode(name: str, source: str, target: str, count: int | None) -> Sections:
    return {"aggregations": _aggregation(name, source, target, "transform", count)}


def _fork(name: str, source: str) -> str:
    return f"""
  - name: {name}_fork
    input: {source}
    condition: "True"
    routes: {{"true": fork, "false": discard}}
    fork_to: [{name}_a, {name}_b]
"""


def _coalesce(name: str, source: str, target: str, _count: int | None = None) -> Sections:
    return {
        "gates": _fork(name, source),
        # A coalesce that continues publishes its merged row on a connection of its own name.
        "transforms": _mark(f"{name}_left", f"{name}_a", f"{name}_a_in")
        + _mark(f"{name}_right", f"{name}_b", f"{name}_b_in")
        + _mark(f"{name}_merged", name, target),
        "coalesce": f"""
  - name: {name}
    branches: {{{name}_a: {name}_a_in, {name}_b: {name}_b_in}}
    policy: require_all
    merge: union
""",
    }


def _row_union(name: str, source: str, target: str, _count: int | None = None) -> Sections:
    return {
        "gates": _fork(name, source),
        "transforms": _mark(f"{name}_left", f"{name}_a", f"{name}_a_in") + _mark(f"{name}_right", f"{name}_b", f"{name}_b_in"),
        "row_unions": f"""
  - name: {name}
    branches: {{{name}_a: {name}_a_in, {name}_b: {name}_b_in}}
    on_success: {target}
""",
    }


def _collector(name: str, source: str, target: str) -> Sections:
    return {
        "transforms": f"""
  - name: {name}_explode
    plugin: json_explode
    input: {source}
    on_success: {name}_pages
    on_error: discard
    options:
      array_field: items
      output_field: {name}_item
      schema: {{mode: observed}}
""",
        "collectors": f"""
  - name: {name}
    plugin: batch_stats
    input: {name}_pages
    on_success: {name}_stitched
    options:
      value_field: {name}_item
      schema: {{mode: observed}}
""",
        "scopes": f"""
  - name: {name}_scope
    opener: {name}_explode
    closer: {name}
    policy: require_all
""",
    }


def _restore_items(name: str, source: str, target: str) -> str:
    """A collector emits one statistics row; give it back the fields a later step reads."""
    return f"""
  - name: {name}_items
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: items
          expression: "[1, 2]"
        - target: v
          expression: "1"
"""


def _collector_step(name: str, source: str, target: str, _count: int | None = None) -> Sections:
    sections = _collector(name, source, target)
    sections["transforms"] += _restore_items(name, f"{name}_stitched", target)
    return sections


def _queue(name: str, source: str, target: str, _count: int | None = None) -> Sections:
    return {
        "queues": f"\n  {source}: {{}}\n",
        "transforms": f"""
  - name: {name}_reader
    plugin: passthrough
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{mode: observed}}
""",
    }


STEP_KINDS: dict[str, Step] = {
    "passthrough": _passthrough,
    "transform": _transform_mode,
    "coalesce": _coalesce,
    "row_union": _row_union,
    "collector": _collector_step,
    "queue": _queue,
}
# The journal key a step's held rows carry: an aggregation's node id, a
# coalesce's or row union's name, or a collector's compound key all contain
# the step's name. A queue holds nothing at a barrier.
PAIRS: tuple[tuple[str, str], ...] = tuple(itertools.product(STEP_KINDS, repeat=2))


def step_names(kinds: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f"{kind}_{index}" for index, kind in enumerate(kinds, start=1))


def pipeline_body(
    kinds: tuple[str, ...], *, eof_buffer: bool = True, count_after_row_union: bool = False, finish: Callable[[str, str, str], str] = _mark
) -> str:
    """The processing sections for the steps in order, behind an optional end-of-source buffer.

    The first step's aggregation flushes every two rows, the second's every
    three and so on, so that a later aggregation still holds rows when an
    earlier one fills again. Downstream of a row union the graph build refuses
    a count trigger and the aggregation flushes at the end of the source
    (``count_after_row_union`` builds the refused shape).
    """
    sections: dict[str, str] = dict.fromkeys(_SECTION_ORDER, "")
    names = step_names(kinds)
    # A row union cannot release into a sink, so every pipeline ends in a transform.
    connections = ["buffered", *(f"into_{name}" for name in names[1:]), "finish_in"]
    sections["transforms"] += finish("finish", "finish_in", "out")
    if eof_buffer:
        sections["aggregations"] += _aggregation("eof_buffer", "buffered", f"into_{names[0]}", "passthrough", 100)
        connections[0] = f"into_{names[0]}"
    for index, (kind, name, (source, target)) in enumerate(zip(kinds, names, itertools.pairwise(connections), strict=True)):
        at_end_of_source = kind in _AGGREGATIONS and "row_union" in kinds[:index] and not count_after_row_union
        for section, text in STEP_KINDS[kind](name, source, target, None if at_end_of_source else index + 2).items():
            sections[section] += text
    return "".join(f"{section}:{text}" for section, text in sections.items() if text)


def _json_sink(root: Path) -> str:
    return f"""
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {root / "out.jsonl"}
      format: jsonl
      schema: {{mode: observed}}
"""


def _settings_yaml(root: Path, body: str, sinks: str) -> str:
    return f"""
sources:
  docs:
    plugin: json
    on_success: buffered
    options:
      path: {root / "docs.jsonl"}
      format: jsonl
      on_validation_failure: discard
      schema: {{mode: observed}}
concurrency:
  max_workers: 1
sinks:{sinks}
{body}"""


def build(
    root: Path,
    body: str,
    *,
    docs: list[dict[str, Any]] = DOCS,
    purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH,
    database_url: str | None = None,
    sinks: Callable[[Path], str] = _json_sink,
) -> dict[str, Any]:
    """Build the pipeline through the production path, with every object new."""
    root.mkdir(parents=True, exist_ok=True)
    if purpose is SinkEffectExecutionPurpose.FRESH:
        (root / "docs.jsonl").write_text("".join(json.dumps(doc) + "\n" for doc in docs))
    settings = load_settings_from_yaml_string(_settings_yaml(root, body, sinks(root)))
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
        coalesce_settings=list(settings.coalesce) if settings.coalesce else None,
        queues=dict(settings.queues) if settings.queues else None,
        row_union_settings=list(settings.row_unions) if settings.row_unions else None,
        collectors=bundle.collectors,
        scope_settings=list(settings.scopes) if settings.scopes else None,
        max_bound_region_depth=settings.max_bound_region_depth,
    )
    graph.validate()
    graph.validate_edge_compatibility()
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
        sink_effect_modes=modes,
        sink_effect_admission=admission,
    )
    db = LandscapeDB.from_url(database_url or f"sqlite:///{root / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    return {
        "db": db,
        "config": config,
        "graph": graph,
        "settings": settings,
        "checkpoints": checkpoints,
        "orchestrator": Orchestrator(
            db,
            checkpoint_manager=checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        ),
        "payload_store": FilesystemPayloadStore(root / "payloads"),
    }


def build_refusal(root: Path, body: str) -> str | None:
    """The graph build's refusal of this pipeline, or None when it accepts it."""
    try:
        env = build(root, body)
    except GraphValidationError as exc:
        return str(exc)
    env["db"].close()
    return None


Held = tuple[tuple[str, int], ...]


def held_state(env: dict[str, Any], names: tuple[str, ...]) -> tuple[bool, Held]:
    """Whether every source is exhausted, and how many rows each named step holds in the journal."""
    with env["db"].connection() as conn:
        exhausted = all(state == "exhausted" for (state,) in conn.execute(select(run_sources_table.c.lifecycle_state)))
        keys = [
            str(key)
            for (key,) in conn.execute(
                select(token_work_items_table.c.barrier_key)
                .where(token_work_items_table.c.status == TokenWorkStatus.BLOCKED.value)
                .where(token_work_items_table.c.barrier_key.is_not(None))
            )
        ]
    return exhausted, tuple((name, sum(1 for key in keys if name in key)) for name in names)


class ProcessFault(RuntimeError):
    """Stands for the process dying at a stop-signal read."""


class CutAtRead(threading.Event):
    """A stop signal that records the held state at each read and stops or faults at its n-th read."""

    def __init__(
        self,
        env: dict[str, Any],
        names: tuple[str, ...],
        *,
        cut_at: int | None = None,
        cut_when: Callable[[Held], bool] | None = None,
        fault: bool = False,
    ) -> None:
        super().__init__()
        self.reads = 0
        self.states: list[tuple[int, bool, Held]] = []
        self.cut_state: Held | None = None
        self._env = env
        self._names = names
        self._cut_at = cut_at
        self._cut_when = cut_when
        self._fault = fault

    def is_set(self) -> bool:
        self.reads += 1
        if self._cut_at is None:
            exhausted, held = held_state(self._env, self._names)
            if not self.states or self.states[-1][1:] != (exhausted, held):
                self.states.append((self.reads, exhausted, held))
            cut = self._cut_when is not None and exhausted and self._cut_when(held) and self.cut_state is None
        else:
            cut = self.reads >= self._cut_at and self.cut_state is None
        if cut:
            self.cut_state = held_state(self._env, self._names)[1]
            if self._fault:
                raise ProcessFault(f"fault at stop-signal read {self.reads}")
            self.set()
        return super().is_set()


def run(env: dict[str, Any], event: threading.Event) -> Any:
    catalog_sha256, catalog_source = read_openrouter_catalog_snapshot_id()
    return env["orchestrator"].run(
        env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
        openrouter_catalog_sha256=catalog_sha256,
        openrouter_catalog_source=catalog_source,
    )


def resume(env: dict[str, Any], event: threading.Event | None = None) -> Any:
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    check = recovery.can_resume(run_id, env["graph"])
    assert check.can_resume, check.reason
    return env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
    )


def status(env: dict[str, Any]) -> str:
    with env["db"].connection() as conn:
        return str(conn.execute(select(runs_table.c.status)).scalar_one())


def record(env: dict[str, Any], root: Path) -> dict[str, Any]:
    """What a finished run must share with the uninterrupted run, without generated identities."""
    with env["db"].connection() as conn:
        outcomes = Counter(
            (str(outcome), str(path), int(completed))
            for outcome, path, completed in conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path, token_outcomes_table.c.completed)
            )
        )
        tokens = conn.execute(select(tokens_table.c.token_id)).all()
        decided = conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).all()
        states = Counter(
            (str(node_id).rsplit("_", 1)[0], str(state))
            for node_id, state in conn.execute(select(node_states_table.c.node_id, node_states_table.c.status))
        )
        journal = Counter(str(state) for (state,) in conn.execute(select(token_work_items_table.c.status)))
        losses = group_loss_facts(conn)
    return {
        "status": status(env),
        "outcomes": sorted(outcomes.items()),
        "tokens": len(tokens),
        "undecided": len(tokens) - len(decided),
        "node_states": sorted(states.items()),
        "journal": sorted(journal.items()),
        "losses": losses,
        "sink": sorted((root / "out.jsonl").read_text().splitlines()),
    }


def counters(result: RunResult) -> dict[str, Any]:
    """Every counter of the run's result; only its generated run id is left out."""
    return {item.name: getattr(result, item.name) for item in dataclasses.fields(result) if item.name != "run_id"}


def control_run(root: Path, body: str, names: tuple[str, ...], *, database_url: str | None = None) -> dict[str, Any]:
    """Run uninterrupted; return its record, counters and the distinct held states at its stop-signal reads."""
    env = build(root, body, database_url=database_url)
    try:
        signal = CutAtRead(env, names)
        result = run(env, signal)
        return {"record": record(env, root), "counters": counters(result), "states": signal.states, "reads": signal.reads}
    finally:
        env["db"].close()


def resumable_cuts(states: list[tuple[int, bool, Held]], *, cap: int | None = None) -> list[tuple[int, Held]]:
    """The first read of each distinct held state after the source is exhausted, while anything is held.

    With ``cap``, two states are the same when every step holds the same
    number of rows up to that cap: nothing, one row, or several.
    """
    seen: set[tuple[int, ...]] = set()
    cuts: list[tuple[int, Held]] = []
    for read, exhausted, held in states:
        shape = tuple(count if cap is None else min(count, cap) for _name, count in held)
        if exhausted and any(shape) and shape not in seen:
            seen.add(shape)
            cuts.append((read, held))
    return cuts


def cut_and_resume(
    root: Path,
    body: str,
    names: tuple[str, ...],
    *,
    cut_at: int,
    fault: bool,
    database_url: str | None = None,
    second_cut_when: Callable[[Held], bool] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Cut a run at a stop-signal read and resume it, optionally cutting the resumed run and resuming again."""
    env = build(root, body, database_url=database_url)
    try:
        with pytest.raises(ProcessFault if fault else GracefulShutdownError):
            run(env, CutAtRead(env, names, cut_at=cut_at, fault=fault))
        assert status(env) in {"interrupted", "failed"}
        if fault:
            env["db"].close()
            env = build(root, body, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
        if second_cut_when is not None:
            second = CutAtRead(env, names, cut_when=second_cut_when, fault=fault)
            with pytest.raises(ProcessFault if fault else GracefulShutdownError):
                resume(env, second)
            assert second.cut_state is not None
            assert status(env) in {"interrupted", "failed"}
            if fault:
                env["db"].close()
                env = build(root, body, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
        result = resume(env)
        return record(env, root), counters(result)
    finally:
        env["db"].close()


NewDatabase = Callable[[], str | None]


@pytest.fixture
def new_database() -> NewDatabase:
    """A database URL for each run of a test; None is a SQLite file beside the run's own files.

    The PostgreSQL twin of this module runs the same tests with its own fixture of this name.
    """
    return lambda: None
