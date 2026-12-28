"""Exact production-path row-cost pins for SQLite and PostgreSQL.

The pins are equalities, including the fixed run cost. An intentional change to
the SQL or hashing path must remeasure and update the affected row in the same
change. A mismatch prints the full measured table for a re-pin.

SCOPE: Real orchestrator, scheduler, Landscape repositories, sink-effect
reservation/finalisation, checkpointing, and filesystem payload store. These are
main-thread call and SQL counts for fresh, uncontended, non-heartbeat runs under
a fixed clock: work on background threads (run heartbeat, sink heartbeat) is not
counted, so per-row work moved off the main thread would be invisible to these
pins and to the linearity oracle. In the measured runs every other thread did a
constant amount of work per run; the heartbeats beat on wall-clock time, so a
slower run does more of it. Finalizers the cyclic collector would run are not
counted either: the profile window collects first and keeps the collector off.
Test fixtures supply sink admission and catalog defaults, so the fixed term is
not the CLI's bootstrap cost. Excludes real source decoding and concrete
sink I/O, configured telemetry exporters and event subscribers, retries,
error/quarantine rows, aggregation, resume, follower workers, external calls,
thresholds above six rows (64-drain maintenance and 500/900 chunk sizes), and
SQL planner complexity. The linearity oracle tests call-count growth at 2/4/6
rows, not elapsed cost or work inside a call. The four hash/JSON counters are
nested: a
core.canonical.stable_hash call implies downstream contracts calls; do not sum
them. SQL buckets are verb plus first table, localising a change to a bucket,
not one statement. Moving lines above a _KNOWN_SUPERLINEAR key requires a re-pin.
"""

from __future__ import annotations

import gc
import re
import sys
import threading
import time
import weakref
from collections import Counter
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path
from types import CodeType, FrameType, FunctionType
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Connection

import elspeth
import elspeth_lints
from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.hashing import canonical_json as contracts_canonical_json
from elspeth.contracts.hashing import stable_hash as contracts_stable_hash
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import canonical_json as core_canonical_json
from elspeth.core.canonical import compute_full_topology_hash
from elspeth.core.canonical import stable_hash as core_stable_hash
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator
from elspeth.core.config import CheckpointSettings, CoalesceSettings, ElspethSettings, GateSettings, SinkSettings, SourceSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.result_payloads import SinkPayloads
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.factories import wire_transforms
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_source import cost_source
from tests.fixtures.plugins import CollectSink, PassTransform
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import owner_uses

_SIZES = (2, 4, 6)  # Equal spacing exposes quadratic growth; below the scheduler's 64-drain maintenance period.
_HASH_DEFINITIONS = (
    (core_canonical_json, "core.canonical.canonical_json"),
    (core_stable_hash, "core.canonical.stable_hash"),
    (contracts_canonical_json, "contracts.hashing.canonical_json"),
    (contracts_stable_hash, "contracts.hashing.stable_hash"),
)
_HASH_FUNCTIONS = {
    (str(Path(function.__code__.co_filename).resolve()), function.__code__.co_firstlineno, function.__code__.co_name): name
    for function, name in _HASH_DEFINITIONS
}
_COUNTERS = ("statements", "commits", *(name for _, name in _HASH_DEFINITIONS))
_INSTALL = f"core/payload_ledger/files.py:{files.install.__code__.co_firstlineno}:install"
_SINK_BATCH = f"core/landscape/execution/result_payloads.py:{SinkPayloads.acquire.__code__.co_firstlineno}:acquire"


# Each shape/dialect needs exact (fixed, per-row) integers for every counter.
# The SQL bucket mapping is also an exact pin, including fixed-only buckets.
def _bucket_pins(raw: str) -> dict[str, tuple[int, int]]:
    """Read the fixed and marginal integers in the reviewable bucket pin table."""
    pairs: dict[str, tuple[int, int]] = {}
    for line in raw.strip().splitlines():
        name, fixed, per_row = line.rsplit(" ", 2)
        assert name not in pairs, name
        pairs[name] = int(fixed), int(per_row)
    return pairs


# The fixed part holds one read of run_sources at the end of a run: which sources
# were not read to their end.
_PINS: dict[str, dict[str, dict[str, object]]] = {
    "sqlite": {
        "linear": {
            "counters": {
                "statements": (923, 124),
                "commits": (99, 12),
                "core.canonical.canonical_json": (20, 14),
                "core.canonical.stable_hash": (17, 15),
                "contracts.hashing.canonical_json": (135, 87),
                "contracts.hashing.stable_hash": (48, 46),
            },
            "sql_buckets": _bucket_pins("""
BEGIN <expression> 111 12
DELETE checkpoints 1 0
INSERT artifacts 1 0
INSERT calls 3 0
INSERT checkpoints 2 0
INSERT edges 5 0
INSERT node_states 1 3
INSERT nodes 4 0
INSERT operations 2 0
INSERT payload_acquisitions 2 2
INSERT payload_associations 2 2
INSERT payload_attempts 2 2
INSERT payload_audit_events 2 1
INSERT payload_claims 2 2
INSERT payload_declarations 4 4
INSERT payload_digests 2 1
INSERT payload_holders 1 0
INSERT payload_manifest_members 2 2
INSERT payload_namespaces 1 0
INSERT payload_obligations 2 2
INSERT payload_publications 4 4
INSERT payload_store_identity 1 0
INSERT routing_events 0 1
INSERT rows 0 1
INSERT run_coordination 1 0
INSERT run_coordination_events 4 0
INSERT run_sources 1 0
INSERT run_workers 1 0
INSERT runs 1 0
INSERT scheduler_events 0 4
INSERT sink_effect_attempts 3 0
INSERT sink_effect_members 1 0
INSERT sink_effect_streams 1 0
INSERT sink_effects 1 0
INSERT token_outcomes 1 0
INSERT token_work_items 0 1
INSERT tokens 0 1
PRAGMA foreign_keys 5 0
PRAGMA journal_mode 5 0
PRAGMA query_only 108 10
PRAGMA synchronous 15 4
RELEASE <expression> 5 5
SAVEPOINT <expression> 5 5
SELECT <expression> 140 6
SELECT artifacts 1 0
SELECT calls 3 0
SELECT checkpoints 2 0
SELECT collector_group_failures 1 0
SELECT group_losses 2 0
SELECT node_states 10 6
SELECT nodes 7 1
SELECT operations 15 0
SELECT payload_associations 9 0
SELECT payload_attempts 4 0
SELECT payload_declarations 9 0
SELECT payload_edges 9 0
SELECT payload_holders 16 6
SELECT payload_members 5 5
SELECT payload_namespaces 8 0
SELECT payload_obligations 20 0
SELECT payload_publications 12 2
SELECT payload_store_identity 8 0
SELECT routing_events 0 4
SELECT rows 1 1
SELECT run_attributions 1 0
SELECT run_coordination 2 0
SELECT run_prompt_inputs 1 0
SELECT run_sources 4 0
SELECT run_start_admissions 9 2
SELECT run_web_plugin_policy 1 0
SELECT run_workers 5 0
SELECT runs 22 0
SELECT scheduler_events 1 0
SELECT sink_effect_attempts 22 0
SELECT sink_effect_members 18 0
SELECT sink_effect_streams 11 0
SELECT sink_effects 57 0
SELECT token_lineage_frames 2 0
SELECT token_outcomes 5 0
SELECT token_parents 1 0
SELECT token_work_items 5 8
SELECT tokens 5 1
SELECT validation_errors 1 0
UPDATE node_states 1 2
UPDATE nodes 1 0
UPDATE operations 2 0
UPDATE payload_holders 2 0
UPDATE payload_namespaces 1 0
UPDATE run_coordination 121 3
UPDATE run_sources 3 0
UPDATE run_workers 3 6
UPDATE runs 1 0
UPDATE sink_effect_attempts 3 0
UPDATE sink_effect_members 2 0
UPDATE sink_effect_streams 2 0
UPDATE sink_effects 10 0
UPDATE token_work_items 1 2
"""),
        },
        "fork": {
            "counters": {
                "statements": (984, 524),
                "commits": (108, 50),
                "core.canonical.canonical_json": (24, 36),
                "core.canonical.stable_hash": (21, 27),
                "contracts.hashing.canonical_json": (143, 180),
                "contracts.hashing.stable_hash": (52, 98),
            },
            "sql_buckets": _bucket_pins("""
BEGIN <expression> 126 58
DELETE checkpoints 1 0
INSERT artifacts 1 0
INSERT calls 3 0
INSERT checkpoints 2 0
INSERT coalesce_effect_members 0 1
INSERT coalesce_effects 0 1
INSERT edges 6 0
INSERT group_records 0 1
INSERT node_states 1 5
INSERT nodes 6 0
INSERT operations 2 0
INSERT payload_acquisitions 2 3
INSERT payload_associations 2 5
INSERT payload_attempts 2 3
INSERT payload_audit_events 2 2
INSERT payload_claims 2 3
INSERT payload_declarations 4 13
INSERT payload_digests 2 2
INSERT payload_holders 1 0
INSERT payload_manifest_members 2 3
INSERT payload_namespaces 1 0
INSERT payload_obligations 2 5
INSERT payload_publications 4 13
INSERT payload_store_identity 1 0
INSERT routing_events 0 1
INSERT rows 0 1
INSERT run_coordination 1 0
INSERT run_coordination_events 4 0
INSERT run_sources 1 0
INSERT run_workers 1 0
INSERT runs 1 0
INSERT scheduler_events 0 13
INSERT sink_effect_attempts 3 0
INSERT sink_effect_members 1 0
INSERT sink_effect_streams 1 0
INSERT sink_effects 1 0
INSERT token_lineage_frames 0 1
INSERT token_outcomes 1 2
INSERT token_parents 0 2
INSERT token_work_items 0 3
INSERT tokens 0 3
PRAGMA foreign_keys 5 0
PRAGMA journal_mode 5 0
PRAGMA query_only 120 60
PRAGMA synchronous 15 13
RELEASE <expression> 5 18
SAVEPOINT <expression> 5 18
SELECT <expression> 149 35
SELECT artifacts 1 0
SELECT calls 3 0
SELECT checkpoints 2 0
SELECT coalesce_effect_members 0 1
SELECT coalesce_effects 0 3
SELECT collector_group_failures 1 0
SELECT group_losses 2 0
SELECT group_records 0 2
SELECT node_states 10 13
SELECT nodes 7 6
SELECT operations 15 0
SELECT payload_associations 9 6
SELECT payload_attempts 4 0
SELECT payload_declarations 9 6
SELECT payload_edges 9 6
SELECT payload_holders 16 22
SELECT payload_members 5 9
SELECT payload_namespaces 8 0
SELECT payload_obligations 20 12
SELECT payload_publications 12 24
SELECT payload_store_identity 8 0
SELECT routing_events 0 4
SELECT rows 1 7
SELECT run_attributions 1 0
SELECT run_coordination 2 0
SELECT run_prompt_inputs 1 0
SELECT run_sources 4 0
SELECT run_start_admissions 9 6
SELECT run_web_plugin_policy 1 0
SELECT run_workers 5 2
SELECT runs 22 0
SELECT scheduler_events 1 0
SELECT sink_effect_attempts 22 0
SELECT sink_effect_members 18 0
SELECT sink_effect_streams 11 0
SELECT sink_effects 57 0
SELECT token_lineage_frames 7 14
SELECT token_outcomes 5 2
SELECT token_parents 4 0
SELECT token_work_items 8 33
SELECT tokens 7 11
SELECT validation_errors 1 0
UPDATE coalesce_effects 0 1
UPDATE node_states 1 3
UPDATE nodes 1 0
UPDATE operations 2 0
UPDATE payload_holders 2 0
UPDATE payload_namespaces 1 0
UPDATE run_coordination 130 18
UPDATE run_sources 3 0
UPDATE run_workers 3 14
UPDATE runs 1 0
UPDATE sink_effect_attempts 3 0
UPDATE sink_effect_members 2 0
UPDATE sink_effect_streams 2 0
UPDATE sink_effects 10 0
UPDATE token_work_items 1 11
"""),
        },
    },
    "postgres": {
        "linear": {
            "counters": {
                "statements": (784, 95),
                "commits": (99, 12),
                "core.canonical.canonical_json": (20, 14),
                "core.canonical.stable_hash": (17, 15),
                "contracts.hashing.canonical_json": (135, 87),
                "contracts.hashing.stable_hash": (48, 46),
            },
            "sql_buckets": {
                "DELETE checkpoints": (1, 0),
                "INSERT artifacts": (1, 0),
                "INSERT calls": (3, 0),
                "INSERT checkpoints": (2, 0),
                "INSERT edges": (5, 0),
                "INSERT node_states": (1, 3),
                "INSERT nodes": (4, 0),
                "INSERT operations": (2, 0),
                "INSERT payload_acquisitions": (2, 2),
                "INSERT payload_associations": (2, 2),
                "INSERT payload_attempts": (2, 2),
                "INSERT payload_audit_events": (2, 1),
                "INSERT payload_claims": (2, 2),
                "INSERT payload_declarations": (4, 4),
                "INSERT payload_digests": (2, 1),
                "INSERT payload_holders": (1, 0),
                "INSERT payload_manifest_members": (2, 2),
                "INSERT payload_namespaces": (1, 0),
                "INSERT payload_obligations": (2, 2),
                "INSERT payload_publications": (4, 4),
                "INSERT payload_store_identity": (1, 0),
                "INSERT routing_events": (0, 1),
                "INSERT rows": (0, 1),
                "INSERT run_coordination": (1, 0),
                "INSERT run_coordination_events": (4, 0),
                "INSERT run_sources": (1, 0),
                "INSERT run_workers": (1, 0),
                "INSERT runs": (1, 0),
                "INSERT scheduler_events": (1, 3),
                "INSERT sink_effect_attempts": (3, 0),
                "INSERT sink_effect_members": (1, 0),
                "INSERT sink_effect_streams": (1, 0),
                "INSERT sink_effects": (1, 0),
                "INSERT token_outcomes": (1, 0),
                "INSERT token_work_items": (0, 1),
                "INSERT tokens": (0, 1),
                "RELEASE <expression>": (2, 1),
                "SAVEPOINT <expression>": (2, 1),
                "SELECT <expression>": (172, 7),
                "SELECT artifacts": (1, 0),
                "SELECT calls": (3, 0),
                "SELECT checkpoints": (2, 0),
                "SELECT collector_group_failures": (1, 0),
                "SELECT group_losses": (2, 0),
                "SELECT node_states": (11, 6),
                "SELECT nodes": (7, 1),
                "SELECT operations": (15, 0),
                "SELECT payload_associations": (9, 0),
                "SELECT payload_attempts": (4, 0),
                "SELECT payload_declarations": (9, 0),
                "SELECT payload_edges": (9, 0),
                "SELECT payload_holders": (16, 6),
                "SELECT payload_members": (5, 5),
                "SELECT payload_namespaces": (8, 0),
                "SELECT payload_obligations": (20, 0),
                "SELECT payload_publications": (12, 2),
                "SELECT payload_store_identity": (8, 0),
                "SELECT pg_catalog.current_setting": (4, 0),
                "SELECT routing_events": (0, 4),
                "SELECT rows": (1, 1),
                "SELECT run_attributions": (1, 0),
                "SELECT run_coordination": (2, 0),
                "SELECT run_prompt_inputs": (1, 0),
                "SELECT run_sources": (4, 0),
                "SELECT run_start_admissions": (9, 2),
                "SELECT run_web_plugin_policy": (1, 0),
                "SELECT run_workers": (5, 0),
                "SELECT runs": (22, 0),
                "SELECT scheduler_events": (1, 0),
                "SELECT sink_effect_attempts": (22, 0),
                "SELECT sink_effect_members": (18, 0),
                "SELECT sink_effect_streams": (11, 0),
                "SELECT sink_effects": (57, 0),
                "SELECT token_lineage_frames": (2, 0),
                "SELECT token_outcomes": (5, 0),
                "SELECT token_parents": (1, 0),
                "SELECT token_work_items": (5, 8),
                "SELECT tokens": (6, 1),
                "SELECT validation_errors": (1, 0),
                "SET <expression>": (72, 5),
                "UPDATE node_states": (1, 2),
                "UPDATE nodes": (1, 0),
                "UPDATE operations": (2, 0),
                "UPDATE payload_holders": (2, 0),
                "UPDATE payload_namespaces": (1, 0),
                "UPDATE run_coordination": (121, 3),
                "UPDATE run_sources": (3, 0),
                "UPDATE run_workers": (3, 6),
                "UPDATE runs": (1, 0),
                "UPDATE sink_effect_attempts": (3, 0),
                "UPDATE sink_effect_members": (2, 0),
                "UPDATE sink_effect_streams": (2, 0),
                "UPDATE sink_effects": (10, 0),
                "UPDATE token_work_items": (1, 2),
            },
        },
        "fork": {
            "counters": {
                "statements": (824, 391),
                "commits": (108, 50),
                "core.canonical.canonical_json": (24, 36),
                "core.canonical.stable_hash": (21, 27),
                "contracts.hashing.canonical_json": (143, 180),
                "contracts.hashing.stable_hash": (52, 98),
            },
            "sql_buckets": {
                "DELETE checkpoints": (1, 0),
                "INSERT artifacts": (1, 0),
                "INSERT calls": (3, 0),
                "INSERT checkpoints": (2, 0),
                "INSERT coalesce_effect_members": (0, 1),
                "INSERT coalesce_effects": (0, 1),
                "INSERT edges": (6, 0),
                "INSERT group_records": (0, 1),
                "INSERT node_states": (1, 5),
                "INSERT nodes": (6, 0),
                "INSERT operations": (2, 0),
                "INSERT payload_acquisitions": (2, 3),
                "INSERT payload_associations": (2, 5),
                "INSERT payload_attempts": (2, 3),
                "INSERT payload_audit_events": (2, 2),
                "INSERT payload_claims": (2, 3),
                "INSERT payload_declarations": (4, 13),
                "INSERT payload_digests": (2, 2),
                "INSERT payload_holders": (1, 0),
                "INSERT payload_manifest_members": (2, 3),
                "INSERT payload_namespaces": (1, 0),
                "INSERT payload_obligations": (2, 5),
                "INSERT payload_publications": (4, 13),
                "INSERT payload_store_identity": (1, 0),
                "INSERT routing_events": (0, 1),
                "INSERT rows": (0, 1),
                "INSERT run_coordination": (1, 0),
                "INSERT run_coordination_events": (4, 0),
                "INSERT run_sources": (1, 0),
                "INSERT run_workers": (1, 0),
                "INSERT runs": (1, 0),
                "INSERT scheduler_events": (1, 10),
                "INSERT sink_effect_attempts": (3, 0),
                "INSERT sink_effect_members": (1, 0),
                "INSERT sink_effect_streams": (1, 0),
                "INSERT sink_effects": (1, 0),
                "INSERT token_lineage_frames": (0, 1),
                "INSERT token_outcomes": (1, 2),
                "INSERT token_parents": (0, 2),
                "INSERT token_work_items": (0, 3),
                "INSERT tokens": (0, 3),
                "RELEASE <expression>": (2, 1),
                "SAVEPOINT <expression>": (2, 1),
                "SELECT <expression>": (181, 36),
                "SELECT artifacts": (1, 0),
                "SELECT calls": (3, 0),
                "SELECT checkpoints": (2, 0),
                "SELECT coalesce_effect_members": (0, 1),
                "SELECT coalesce_effects": (0, 3),
                "SELECT collector_group_failures": (1, 0),
                "SELECT group_losses": (2, 0),
                "SELECT group_records": (0, 2),
                "SELECT node_states": (11, 14),
                "SELECT nodes": (7, 6),
                "SELECT operations": (15, 0),
                "SELECT payload_associations": (9, 6),
                "SELECT payload_attempts": (4, 0),
                "SELECT payload_declarations": (9, 6),
                "SELECT payload_edges": (9, 6),
                "SELECT payload_holders": (16, 22),
                "SELECT payload_members": (5, 9),
                "SELECT payload_namespaces": (8, 0),
                "SELECT payload_obligations": (20, 12),
                "SELECT payload_publications": (12, 24),
                "SELECT payload_store_identity": (8, 0),
                "SELECT pg_catalog.current_setting": (4, 0),
                "SELECT routing_events": (0, 4),
                "SELECT rows": (1, 7),
                "SELECT run_attributions": (1, 0),
                "SELECT run_coordination": (2, 0),
                "SELECT run_prompt_inputs": (1, 0),
                "SELECT run_sources": (4, 0),
                "SELECT run_start_admissions": (9, 6),
                "SELECT run_web_plugin_policy": (1, 0),
                "SELECT run_workers": (5, 2),
                "SELECT runs": (22, 0),
                "SELECT scheduler_events": (1, 0),
                "SELECT sink_effect_attempts": (22, 0),
                "SELECT sink_effect_members": (18, 0),
                "SELECT sink_effect_streams": (11, 0),
                "SELECT sink_effects": (57, 0),
                "SELECT token_lineage_frames": (7, 14),
                "SELECT token_outcomes": (5, 2),
                "SELECT token_parents": (4, 0),
                "SELECT token_work_items": (8, 33),
                "SELECT tokens": (8, 14),
                "SELECT validation_errors": (1, 0),
                "SET <expression>": (78, 30),
                "UPDATE coalesce_effects": (0, 1),
                "UPDATE node_states": (1, 3),
                "UPDATE nodes": (1, 0),
                "UPDATE operations": (2, 0),
                "UPDATE payload_holders": (2, 0),
                "UPDATE payload_namespaces": (1, 0),
                "UPDATE run_coordination": (130, 18),
                "UPDATE run_sources": (3, 0),
                "UPDATE run_workers": (3, 14),
                "UPDATE runs": (1, 0),
                "UPDATE sink_effect_attempts": (3, 0),
                "UPDATE sink_effect_members": (2, 0),
                "UPDATE sink_effect_streams": (2, 0),
                "UPDATE sink_effects": (10, 0),
                "UPDATE token_work_items": (1, 11),
            },
        },
    },
}

# No known super-linear Python call sites remain. E-11 is a quadratic SQL
# query plan, which this call-count oracle cannot detect.
_KNOWN_SUPERLINEAR = frozenset()


def _sql_bucket(statement: str) -> str:
    """Group an execution by leading SQL verb and first target table."""
    sql = statement.strip()
    verb_match = re.match(r"([A-Za-z]+)", sql)
    if verb_match is None:
        return "<unknown> <expression>"
    verb = verb_match.group(1).upper()
    target_pattern = {
        "SELECT": r"\bFROM\s+([\w.\"]+)",
        "UPDATE": r"^UPDATE\s+([\w.\"]+)",
        "INSERT": r"^INSERT\s+INTO\s+([\w.\"]+)",
        "DELETE": r"^DELETE\s+FROM\s+([\w.\"]+)",
        "PRAGMA": r"^PRAGMA\s+([\w.\"]+)",
    }.get(verb)
    target = re.search(target_pattern, sql, re.IGNORECASE) if target_pattern is not None else None
    return f"{verb} {target.group(1).strip(chr(34)) if target is not None else '<expression>'}"


def _pipeline(shape: str, rows: int, db: LandscapeDB, root: Path, *, blob_ref: str | None = None) -> None:
    source = cost_source(rows, blob_ref=blob_ref)
    source_settings = SourceSettings(plugin="list_source", on_success="gate_in", options={})
    output = CollectSink(name="output")
    transform = PassTransform()
    checkpoint_settings = CheckpointSettings(enabled=True, frequency="every_row")

    if shape == "linear":
        gate = GateSettings(
            name="linear_gate",
            input="gate_in",
            condition="True",
            on_error="discard",
            routes={"true": "transform_in", "false": "output"},
        )
        wired = wire_transforms([as_transform(transform)], source_connection="transform_in", final_sink="output")
        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"output": as_sink(output)},
            gates=[gate],
        )
        graph = ExecutionGraph.from_plugin_instances(
            sources=config.sources,
            source_settings_map={"primary": source_settings},
            transforms=wired,
            sinks=config.sinks,
            gates=[gate],
        )
        settings = ElspethSettings(
            sources={"primary": source_settings},
            sinks={"output": SinkSettings(plugin="collect", on_write_failure="discard", options={})},
            gates=[gate],
            checkpoint=checkpoint_settings,
        )
    else:
        gate = GateSettings(
            name="fork_gate",
            input="gate_in",
            condition="True",
            on_error="discard",
            routes={"true": "fork", "false": "output"},
            fork_to=["path_a", "path_b"],
        )
        coalesce = CoalesceSettings(
            name="merge_paths",
            branches={"path_a": "path_a", "path_b": "path_b"},
            policy="require_all",
            merge="union",
            on_success="output",
        )
        # The second source sink mirrors the established nonterminal coalesce
        # fixture and preserves the fork workload's final routing shape.
        source_sink = CollectSink(name="source_sink")
        config = PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(transform)],
            sinks={"output": as_sink(output), "source_sink": as_sink(source_sink)},
            gates=[gate],
            coalesce_settings=[coalesce],
        )
        wired = wire_transforms([as_transform(transform)], source_connection="source_out", final_sink="gate_in")
        source.on_success = "source_out"
        source_settings = SourceSettings(plugin="list_source", on_success="source_out", options={})
        graph = ExecutionGraph.from_plugin_instances(
            sources=config.sources,
            source_settings_map={"primary": source_settings},
            transforms=wired,
            sinks=config.sinks,
            gates=[gate],
            coalesce_settings=[coalesce],
        )
        settings = ElspethSettings(
            sources={"primary": source_settings},
            sinks={
                "output": SinkSettings(plugin="collect", on_write_failure="discard", options={}),
                "source_sink": SinkSettings(plugin="collect", on_write_failure="discard", options={}),
            },
            gates=[gate],
            coalesce=[coalesce],
            checkpoint=checkpoint_settings,
        )

    checkpoint_config = RuntimeCheckpointConfig.from_settings(settings.checkpoint)
    checkpoint_manager = CheckpointManager(db) if checkpoint_config.enabled else None
    orchestrator = Orchestrator(
        db,
        checkpoint_manager=checkpoint_manager,
        checkpoint_config=checkpoint_config,
        clock=MockClock(start=time.time()),
    )
    result = orchestrator.run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(root / "payloads"))
    assert result.status == RunStatus.COMPLETED
    assert result.rows_processed == rows
    assert len(output.results) == rows


def _profiled_run(
    shape: str, rows: int, db: LandscapeDB, root: Path, counted_root: Path | None = None
) -> tuple[Counter[str], dict[str, int]]:
    counts: Counter[str] = Counter()
    calls: dict[str, int] = {}
    main_thread = threading.get_ident()

    def before_cursor_execute(
        _connection: Connection, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: bool
    ) -> None:
        if threading.get_ident() == main_thread:
            counts["statements"] += 1
            counts[f"sql:{_sql_bucket(statement)}"] += 1

    def on_commit(_connection: Connection) -> None:
        if threading.get_ident() == main_thread:
            counts["commits"] += 1

    # A profile hook set with sys.setprofile sees only the thread that set it. cProfile
    # would count every thread, and the heartbeat threads beat on wall-clock time, so a
    # slow run would gain a beat at one size only. "call" fires on each entry to a frame,
    # a generator's resumptions included, which is how cProfile counts calls too. Count by
    # file, first line and name, not by code object: code objects compare equal across files
    # when their bodies match, so a code-object key would merge two files' functions.
    calls_by_site: Counter[tuple[str, int, str]] = Counter()

    def count_call(frame: FrameType, event_name: str, _arg: object) -> None:
        if event_name == "call":
            code = frame.f_code
            calls_by_site[(code.co_filename, code.co_firstlineno, code.co_name)] += 1

    engine = db.engine
    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "commit", on_commit)
    try:
        # A collection inside the window would run the finalizers of whatever garbage it
        # reaches on this thread: an earlier test's unreachable app closes its readiness
        # runner (web/app.py _close_readiness_runner), which would read as one call at
        # whichever size it lands in. Collect that garbage now, and keep the collector off
        # until the hook is removed.
        gc.collect()
        collector_was_enabled = gc.isenabled()
        gc.disable()
        # The orchestrator emits progress every five seconds as well as by row count, and it
        # reads time.perf_counter directly. The pipeline's own clock is a MockClock already.
        # Hold the counter still, or a loaded host adds an event at whichever size runs long.
        real_counter = time.perf_counter
        window_start = real_counter()
        time.perf_counter = lambda: window_start
        try:
            previous_profile = sys.getprofile()
            sys.setprofile(count_call)
            try:
                _pipeline(shape, rows, db, root)
                assert sys.getprofile() is count_call, "the pipeline replaced the row-cost profile hook"
            finally:
                sys.setprofile(previous_profile)
        finally:
            time.perf_counter = real_counter
            if collector_was_enabled:
                gc.enable()
        package_dir = Path(elspeth.__file__).resolve().parent
        # A test can count code it plants outside the package (counted_root), so planted
        # code never runs under a path inside the coverage-measured source tree.
        roots = [package_dir] if counted_root is None else [package_dir, counted_root.resolve()]
        for (filename, line, name), calls_total in calls_by_site.items():
            path = Path(filename).resolve()
            owner = next((candidate for candidate in roots if path.is_relative_to(candidate)), None)
            if owner is None:
                continue
            # Distinct code objects can share a key (two generator expressions on one line).
            key = f"{path.relative_to(owner).as_posix()}:{line}:{name}"
            calls[key] = calls.get(key, 0) + calls_total
            counter = _HASH_FUNCTIONS.get((str(path), line, name))
            if counter is not None:
                counts[counter] += calls_total
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        event.remove(engine, "commit", on_commit)
    return counts, calls


def _measure(shape: str, root: Path, *, postgres: bool) -> dict[int, tuple[Counter[str], dict[str, int]]]:
    from tests.helpers.postgres_target import postgres_test_target

    worktree = Path(__file__).resolve().parents[3]
    assert Path(elspeth.__file__).resolve().is_relative_to(worktree), elspeth.__file__
    assert Path(elspeth_lints.__file__).resolve().is_relative_to(worktree), elspeth_lints.__file__
    measured: dict[int, tuple[Counter[str], dict[str, int]]] = {}
    for rows in (1, *_SIZES):
        # Each fresh payload directory needs its own Landscape. Reusing a
        # database would also mix cold provisioning and steady-state samples.
        target = postgres_test_target(driver="psycopg") if postgres else nullcontext(f"sqlite:///{root / f'audit-{shape}-{rows}.db'}")
        with target as url:
            db = LandscapeDB.from_url(url)
            try:
                sample = _profiled_run(shape, rows, db, root / f"payload-{shape}-{rows}")
            finally:
                db.close()
        if rows in _SIZES:
            measured[rows] = sample
    assert set(measured) == set(_SIZES)
    return measured


def _fit(values: Mapping[int, int]) -> tuple[int, int]:
    low, middle, high = _SIZES
    increase = values[middle] - values[low]
    step = middle - low
    assert increase % step == 0, f"nonintegral per-row marginal: {dict(values)}"
    per_row = increase // step
    assert values[high] == values[middle] + per_row * (high - middle), f"nonlinear count: {dict(values)}"
    return values[low] - per_row * low, per_row


def _oracle_violations(profiles: Mapping[int, Mapping[str, int]]) -> tuple[set[str], set[str]]:
    low, middle, high = _SIZES
    offenders: set[str] = set()
    for function in set().union(*(set(profile) for profile in profiles.values())):
        values = {size: profiles[size].get(function, 0) for size in _SIZES}
        if values[high] - values[middle] > values[middle] - values[low]:
            offenders.add(function)
    return offenders - _KNOWN_SUPERLINEAR, _KNOWN_SUPERLINEAR - offenders


def _assert_oracle(profiles: Mapping[int, Mapping[str, int]], table: str) -> None:
    unexpected, stale = _oracle_violations(profiles)
    assert not unexpected, f"superlinear elspeth function(s): {sorted(unexpected)}\n{table}"
    assert not stale, f"stale L3-1 known-superlinear entry: {sorted(stale)}\n{table}"


def _table(
    measured: Mapping[int, tuple[Counter[str], dict[str, int]]],
) -> tuple[str, dict[str, tuple[int, int]], dict[str, tuple[int, int]], list[str]]:
    count_keys = set(_COUNTERS)
    bucket_keys = set().union(*(set(sample[0]) for sample in measured.values())) - count_keys
    rows: list[str] = ["counter                         n2      n4      n6    fixed  per-row"]
    counters: dict[str, tuple[int, int]] = {}
    buckets: dict[str, tuple[int, int]] = {}
    errors: list[str] = []
    for key in (*_COUNTERS, *sorted(bucket_keys)):
        values = {size: measured[size][0][key] for size in _SIZES}
        try:
            fixed, marginal = _fit(values)
        except AssertionError as exc:
            fixed, marginal = 0, 0
            errors.append(f"{key}: {exc}")
        rows.append(f"{key:31} {values[2]:7} {values[4]:7} {values[6]:7} {fixed:8} {marginal:8}")
        if key in count_keys:
            counters[key] = fixed, marginal
        else:
            buckets[key.removeprefix("sql:")] = fixed, marginal
    if errors:
        rows.extend(("nonlinear or nonintegral:", *errors))
    return "\n".join(rows), counters, buckets, errors


def _assert_measurement(shape: str, dialect: str, measured: Mapping[int, tuple[Counter[str], dict[str, int]]]) -> None:
    table, counters, buckets, errors = _table(measured)
    profiles = {size: sample[1] for size, sample in measured.items()}
    pin = _PINS[dialect][shape]
    assert not errors, table
    assert sum(value[0] for value in buckets.values()) == counters["statements"][0], table
    assert sum(value[1] for value in buckets.values()) == counters["statements"][1], table
    _assert_oracle(profiles, table)
    payload_stores = {size: profiles[size].get(_INSTALL, 0) for size in _SIZES}
    assert _fit(payload_stores) == ((1, 2) if shape == "linear" else (1, 3)), f"payload_store={payload_stores!r}\n{table}"
    output_writes = {size: profiles[size].get(_SINK_BATCH, 0) for size in _SIZES}
    assert _fit(output_writes) == (1, 0), f"output_writes={output_writes!r}\n{table}"
    assert counters == pin["counters"] and buckets == pin["sql_buckets"], (
        f"{dialect}/{shape} row-cost pin mismatch; remeasure and pin these exact pairs:\n"
        f"counters={counters!r}\nsql_buckets={buckets!r}\n{table}"
    )


@pytest.mark.parametrize("shape", ("linear", "fork"))
def test_sqlite_row_cost_pins(shape: str, tmp_path: Path) -> None:
    measured = _measure(shape, tmp_path, postgres=False)
    _assert_measurement(shape, "sqlite", measured)


# Statement counts differ by dialect (session pragmas on SQLite, SET on PostgreSQL); the
# hash and commit counters count engine work that does not depend on the database.
_DIALECT_INDEPENDENT_COUNTERS = tuple(name for name in _COUNTERS if name != "statements")


@pytest.mark.parametrize("shape", ("linear", "fork"))
def test_dialect_independent_counter_pins_agree_across_dialects(shape: str) -> None:
    """A re-pin of a hash or commit counter must move the SQLite and PostgreSQL tables together.

    The PostgreSQL pins run only under the testcontainer selection, so this check is what
    keeps a SQLite-only re-pin from landing green.
    """
    projected: dict[str, dict[str, object]] = {}
    for dialect in ("sqlite", "postgres"):
        counters = _PINS[dialect][shape]["counters"]
        assert isinstance(counters, dict), (dialect, shape)
        projected[dialect] = {name: counters[name] for name in _DIALECT_INDEPENDENT_COUNTERS}
    assert projected["sqlite"] == projected["postgres"], f"{shape}: move both dialect tables by the measured amount"


@pytest.mark.testcontainer
@pytest.mark.parametrize("shape", ("linear", "fork"))
def test_postgres_row_cost_pins(shape: str, tmp_path: Path) -> None:
    measured = _measure(shape, tmp_path, postgres=True)
    _assert_measurement(shape, "postgres", measured)


def _assert_flat_row_cost(root: Path, monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> None:
    """Compare equal windows early and late in a live run."""
    from elspeth.engine.scheduler_drain import SCHEDULER_MAINTENANCE_INTERVAL, SchedulerDrainCoordinator
    from tests.helpers.postgres_target import postgres_test_target

    window, settled_rows = 60, 80
    counts: Counter[str] = Counter()
    marks: list[Counter[str]] = []
    maintenance: dict[int, Counter[str]] = {}
    main_thread = threading.get_ident()

    def before_cursor_execute(
        _connection: Connection, _cursor: Any, _statement: str, _parameters: Any, _context: Any, _executemany: bool
    ) -> None:
        counts["statements"] += threading.get_ident() == main_thread

    def on_commit(_connection: Connection) -> None:
        counts["commits"] += threading.get_ident() == main_thread

    process = PassTransform.process

    def marking(self: PassTransform, row: Any, ctx: Any) -> Any:
        marks.append(Counter(counts))
        return process(self, row, ctx)

    run_maintenance = SchedulerDrainCoordinator.run_maintenance

    def measured_maintenance(self: SchedulerDrainCoordinator) -> int:
        start = counts.copy()
        recovered = run_maintenance(self)
        if 0 < len(marks) < settled_rows + window + 1:
            # The drain runs before the next transform, between two marks.
            row = len(marks) + 1
            assert row not in maintenance
            maintenance[row] = counts - start
        return recovered

    monkeypatch.setattr(SchedulerDrainCoordinator, "run_maintenance", measured_maintenance)
    monkeypatch.setattr(PassTransform, "process", marking)
    # Progress is reported by elapsed time too. Hold that clock, or a loaded host adds an event to a row.
    started = time.perf_counter()
    monkeypatch.setattr(time, "perf_counter", lambda: started)
    target = postgres_test_target(driver="psycopg") if postgres else nullcontext(f"sqlite:///{root / 'audit.db'}")
    with target as url:
        db = LandscapeDB.from_url(url)
        try:
            event.listen(db.engine, "before_cursor_execute", before_cursor_execute)
            event.listen(db.engine, "commit", on_commit)
            _pipeline("linear", settled_rows + window + 1, db, root / "payloads")
        finally:
            db.close()
    short, full = range(5, 5 + window), range(settled_rows, settled_rows + window)
    assert len(marks) == settled_rows + window + 1
    assert list(maintenance) == [SCHEDULER_MAINTENANCE_INTERVAL, 2 * SCHEDULER_MAINTENANCE_INTERVAL]
    early, late = maintenance.values()
    assert early == late
    for name in ("statements", "commits"):
        assert early[name] > 0
        before = [marks[index + 1][name] - marks[index][name] for index in short]
        after = [marks[index + 1][name] - marks[index][name] for index in full]
        usual = before[0]
        # A mark at index i starts row i+1. Progress follows row 100 and maintenance precedes row i+2.
        for index, cost in zip((*short, *full), (*before, *after), strict=True):
            expected = usual + (maintenance[index + 2][name] if index + 2 in maintenance else 0)
            if index + 1 == 100:
                assert cost >= expected
            else:
                assert cost == expected, (name, index, cost, expected)
        # Include maintenance and progress in the per-row budget.
        assert sum(after) - usual * window < window * (0.5 if name == "statements" else 0.1), (name, usual, after)


def test_sqlite_row_cost_stays_flat_in_long_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_flat_row_cost(tmp_path, monkeypatch, postgres=False)


@pytest.mark.testcontainer
def test_postgres_row_cost_stays_flat_in_long_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_flat_row_cost(tmp_path, monkeypatch, postgres=True)


@pytest.mark.parametrize("postgres", [False, pytest.param(True, marks=pytest.mark.testcontainer)])
@pytest.mark.parametrize("referenced", [False, True])
def test_ingest_and_initial_claim_cost(tmp_path: Path, postgres: bool, referenced: bool) -> None:
    """Repeat the ordinary 63378e4d18 workload, including accepted sites and the real file."""
    from tests.helpers.postgres_target import postgres_test_target

    target = postgres_test_target(driver="psycopg") if postgres else nullcontext(f"sqlite:///{tmp_path / 'ingest.db'}")
    graph = ExecutionGraph()
    nodes = (("source", NodeType.SOURCE, "csv"), ("reader", NodeType.TRANSFORM, "blob_text_expand" if referenced else "identity"))
    for name, kind, plugin in nodes:
        graph.add_node(name, node_type=kind, plugin_name=plugin)
    graph.add_edge("source", "reader", label="continue")
    with target as url, LandscapeDB.from_url(url) as db:
        store = active_run_payload(db, tmp_path / "payload", "ingest", dependencies=PayloadDependencyPlan.from_graph(graph))
        leader = store.authority.token
        assert leader is not None
        factory = make_factory(db, payload_store=store)
        for name, kind, plugin in nodes:
            factory.data_flow.register_node(
                plugin,
                kind,
                "1.0",
                {},
                node_id=name,
                determinism=Determinism.DETERMINISTIC,
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=leader,
            )
        key = store.store(b"one reference") if referenced else None
        samples = []
        counts: Counter[str] = Counter()

        def sent(_conn: Connection, _cursor: object, _sql: str, _params: object, _ctx: object, many: bool) -> None:
            counts["statements"] += 1
            counts["batches"] += int(many)

        def committed(_conn: Connection) -> None:
            counts["commits"] += 1

        event.listen(db.engine, "before_cursor_execute", sent)
        event.listen(db.engine, "commit", committed)
        for i in range(4):
            data: dict[str, object] = {"value": i}
            if key is not None:
                data["blob_ref"] = key
            row = PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))
            counts.clear()
            with patch.object(files, "read", wraps=files.read) as reads:
                result, _, item = factory.scheduler.ingest_row_with_initial_claim(
                    coordination_token=leader,
                    source=SourceIngestSpec("source", i, i, i, f"row-{i}", f"token-{i}", data),
                    data_flow=factory.data_flow,
                    execution=factory.execution,
                    node_id="reader",
                    step_index=1,
                    row_payload_json=factory.scheduler.serialize_row_payload(row),
                    lease_owner=leader.worker_id,
                    lease_seconds=60,
                )
                counts["reads"] = reads.call_count
            samples.append(counts.copy())
            assert result.source_data_ref == core_stable_hash(data) and item.row_id == result.row_id
        event.remove(db.engine, "before_cursor_execute", sent)
        event.remove(db.engine, "commit", committed)
        evidence = owner_uses(db, "RUN", store.run_id)
        if key is not None:
            assert len({site for *_, site, digest in evidence if site and digest == key}) == 8
        assert all(sample["statements"] > 0 and sample["commits"] > 0 for sample in samples)
        assert all((sample["reads"] > 0) == referenced for sample in samples), samples
        assert all(sample == samples[1] for sample in samples[2:]), samples
        # The independent pre-cut ingest measurements are SQLite only.
        if not postgres:
            first, later = (68, 70) if referenced else (57, 53)
            assert samples[0]["statements"] <= first and samples[1]["statements"] <= later, samples
        print(db.engine.dialect.name, referenced, samples)


def test_oracle_names_a_quadratic_function() -> None:
    function = "synthetic/quadratic.py:1:helper"
    profiles = {size: {function: size * size} for size in _SIZES}
    with pytest.raises(AssertionError, match=r"synthetic/quadratic\.py:1:helper"):
        _assert_oracle(profiles, "synthetic measurement")


class _CycleNode:
    partner: _CycleNode


def _assert_counted_the_run(calls: Mapping[str, int]) -> None:
    # The run stores each row's payload on the main thread. (Orchestrator.run itself is
    # wrapped by a conftest fixture, so its code object is not elspeth's.)
    assert calls.get(_INSTALL, 0) >= 1, f"the profile window did not count {_INSTALL}; the test proves nothing"


def _counted_readiness_close(calls: Mapping[str, int]) -> list[str]:
    from elspeth.web.readiness import ReadinessProbeRunner

    runner_close = f"web/readiness.py:{ReadinessProbeRunner.close.__code__.co_firstlineno}:close"
    return sorted(key for key in calls if key.endswith(":_close_readiness_runner") or key == runner_close)


def test_profile_window_excludes_finalizers_of_earlier_garbage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The CI shape: an earlier app is unreachable cyclic garbage whose weakref finalizer
    # closes its readiness runner. A collection inside the window would count that call.
    from elspeth.web.app import _close_readiness_runner
    from elspeth.web.readiness import ReadinessProbeRunner

    # An explicit collection runs even while the collector is disabled, so it reaches the
    # planted garbage inside the window unless the window collected it beforehand.
    real_pipeline = _pipeline

    def pipeline_that_collects(shape: str, rows: int, db: LandscapeDB, root: Path) -> None:
        gc.collect()
        real_pipeline(shape, rows, db, root)

    monkeypatch.setitem(globals(), "_pipeline", pipeline_that_collects)
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    collector_was_enabled = gc.isenabled()
    # Keep automatic collections off from the plant to the window, so only the window's
    # own collection beforehand can reach the plant.
    gc.disable()
    try:
        first = _CycleNode()
        second = _CycleNode()
        first.partner, second.partner = second, first
        finalizer = weakref.finalize(first, _close_readiness_runner, ReadinessProbeRunner())
        del first, second
        _counts, calls = _profiled_run("linear", 1, db, tmp_path / "payload")
        assert not gc.isenabled(), "the profile window re-enabled a collector its caller had disabled"
    finally:
        if collector_was_enabled:
            gc.enable()
        db.close()

    assert not finalizer.alive, "the planted garbage was never collected; the test proves nothing"
    _assert_counted_the_run(calls)
    assert _counted_readiness_close(calls) == []


def test_profile_window_runs_no_automatic_collection(tmp_path: Path) -> None:
    # Every collection calls the real finalizer target. At a threshold of one, the
    # pipeline's own allocations trigger many collections unless the collector is off.
    from elspeth.web.app import _close_readiness_runner
    from elspeth.web.readiness import ReadinessProbeRunner

    assert gc.isenabled(), "the test needs the collector on to prove the window turns it off"
    runner = ReadinessProbeRunner()
    collections: list[int] = []

    def on_collection(phase: str, _info: dict[str, int]) -> None:
        if phase == "start":
            collections.append(1)
            _close_readiness_runner(runner)

    threshold = gc.get_threshold()
    gc.callbacks.append(on_collection)
    try:
        gc.set_threshold(1)
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
        try:
            _counts, calls = _profiled_run("linear", 1, db, tmp_path / "payload")
            assert gc.isenabled(), "the profile window left the collector off"
        finally:
            db.close()
        # Control: outside the window, the same pipeline does trigger collections.
        control_db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'control.db'}")
        try:
            before_control = len(collections)
            _pipeline("linear", 1, control_db, tmp_path / "control")
            control_collections = len(collections) - before_control
        finally:
            control_db.close()
    finally:
        # The collector was on at entry (asserted above); a failed window must not leave it off.
        gc.enable()
        gc.set_threshold(*threshold)
        gc.callbacks.remove(on_collection)
        runner.close()

    assert control_collections > 0, "the pipeline triggered no collection at threshold one; the test proves nothing"
    _assert_counted_the_run(calls)
    assert _counted_readiness_close(calls) == []


def test_profile_window_keeps_equal_code_from_different_files_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Code objects with equal bodies compare equal across files, so counting by code object
    # would merge two files' functions into one key. Plant two such functions under a
    # counted root outside the package (the paths need not exist) and call each once inside
    # the window. Planting them under the package would put files that exist nowhere into
    # the coverage data of src/elspeth, which the combined coverage job refuses.
    planted_root = tmp_path / "planted"
    source = "def planted():\n    return 1\n"
    planted: list[FunctionType] = []
    for name in ("_planted_equal_code_a.py", "_planted_equal_code_b.py"):
        module_code = compile(source, str(planted_root / name), "exec")
        (function_code,) = (constant for constant in module_code.co_consts if isinstance(constant, CodeType))
        planted.append(FunctionType(function_code, {}))
    assert planted[0].__code__ == planted[1].__code__, "the planted functions no longer share an equal code object"
    real_pipeline = _pipeline

    def pipeline_calling_planted(shape: str, rows: int, db: LandscapeDB, root: Path) -> None:
        real_pipeline(shape, rows, db, root)
        for function in planted:
            function()

    monkeypatch.setitem(globals(), "_pipeline", pipeline_calling_planted)
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        _counts, calls = _profiled_run("linear", 1, db, tmp_path / "payload", counted_root=planted_root)
    finally:
        db.close()

    _assert_counted_the_run(calls)
    assert {key: calls.get(key) for key in ("_planted_equal_code_a.py:1:planted", "_planted_equal_code_b.py:1:planted")} == {
        "_planted_equal_code_a.py:1:planted": 1,
        "_planted_equal_code_b.py:1:planted": 1,
    }


def test_profile_window_counts_only_the_main_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A background thread doing per-row elspeth work inside the window, as a heartbeat
    # that beats on wall-clock time would, is outside the measured scope.
    from elspeth.web.app import _close_readiness_runner
    from elspeth.web.readiness import ReadinessProbeRunner

    runner = ReadinessProbeRunner()
    background_calls: list[int] = []
    real_pipeline = _pipeline

    def background_work(rows: int) -> None:
        for row in range(rows):
            _close_readiness_runner(runner)
            background_calls.append(row)

    def pipeline_with_background_thread(shape: str, rows: int, db: LandscapeDB, root: Path) -> None:
        worker = threading.Thread(target=background_work, args=(rows,), name="planted-background")
        worker.start()
        real_pipeline(shape, rows, db, root)
        worker.join()

    monkeypatch.setitem(globals(), "_pipeline", pipeline_with_background_thread)
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        _counts, calls = _profiled_run("linear", 2, db, tmp_path / "payload")
    finally:
        db.close()
        runner.close()

    assert background_calls == [0, 1], "the planted thread did not run its per-row work; the test proves nothing"
    _assert_counted_the_run(calls)
    assert _counted_readiness_close(calls) == []


def test_profile_window_counts_no_event_that_elapsed_time_drives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A progress event is due every five seconds as well as by row count, so a
    # loaded host would add calls at whichever size runs long.
    def calls_on(name: str) -> dict[str, int]:
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / f'{name}.db'}")
        try:
            _counts, calls = _profiled_run("linear", 4, db, tmp_path / name)
        finally:
            db.close()
        return calls

    calls_on("warm-up")
    usual = calls_on("usual")
    readings: list[float] = []

    def ten_seconds_later() -> float:
        readings.append(10.0 * len(readings))
        return readings[-1]

    monkeypatch.setattr(time, "perf_counter", ten_seconds_later)
    slow = calls_on("slow")

    _assert_counted_the_run(usual)
    assert {
        site: (usual.get(site, 0), slow.get(site, 0)) for site in usual.keys() | slow.keys() if usual.get(site, 0) != slow.get(site, 0)
    } == {}


@pytest.mark.parametrize("shape", ("linear", "fork"))
def test_topology_hash_computed_once_for_a_run_of_fifty_rows(shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 50-row run hashes its topology once and stores that digest at its start and at its output write.

    E-9a (maintainer ruling 2026-11-20: the checkpoint topology hash is fixed
    at run start). The expected digest is recomputed independently after the
    run, so the only computation counted is the one the coordinator made.
    """
    calls: list[str] = []
    stored: list[str] = []
    graphs: list[ExecutionGraph] = []
    original_hash = CheckpointCompatibilityValidator.compute_full_topology_hash
    original_create = CheckpointManager.create_checkpoint

    def count_hash(self: CheckpointCompatibilityValidator, graph: ExecutionGraph) -> str:
        digest = original_hash(self, graph)
        calls.append(digest)
        graphs.append(graph)
        return digest

    def record_checkpoint(self: CheckpointManager, *, draft: Any, coordination_token: Any) -> Any:
        stored.append(draft.upstream_topology_hash)
        return original_create(self, draft=draft, coordination_token=coordination_token)

    monkeypatch.setattr(CheckpointCompatibilityValidator, "compute_full_topology_hash", count_hash)
    monkeypatch.setattr(CheckpointManager, "create_checkpoint", record_checkpoint)
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        _pipeline(shape, 50, db, tmp_path)
    finally:
        db.close()

    assert graphs
    expected = compute_full_topology_hash(graphs[0])
    assert len(stored) == 2
    assert calls == [expected]
    assert set(stored) == {expected}


def test_distinct_runs_do_not_share_topology_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs with different topologies in one process store their own baseline digests.

    The cached hash belongs to one coordinator's installed graph, not to the
    process: a module-level or graph-shared cache would hand the second run
    the first run's digest.
    """
    hashes: list[str] = []
    original_create = CheckpointManager.create_checkpoint

    def record_checkpoint(self: CheckpointManager, *, draft: Any, coordination_token: Any) -> Any:
        if draft.sequence_number == 0:
            hashes.append(draft.upstream_topology_hash)
        return original_create(self, draft=draft, coordination_token=coordination_token)

    monkeypatch.setattr(CheckpointManager, "create_checkpoint", record_checkpoint)
    for shape in ("linear", "fork"):
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path / f'{shape}.db'}")
        try:
            _pipeline(shape, 2, db, tmp_path / shape)
        finally:
            db.close()
    assert len(hashes) == 2
    assert hashes[0] != hashes[1]
