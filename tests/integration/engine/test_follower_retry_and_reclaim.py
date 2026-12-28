"""A follower applies the run's retry policy, and a re-claim never reuses an attempt.

RULINGS 2026-09-26 Q2 (specialist review q2-engine + q2-systems). Two changes
land together and are pinned here against a real SQLite Landscape, a real
follower built by ``build_follower_processor`` and the leader's real lease
sweep (``recover_expired_leases``); no mock replaces membership, claim,
traversal, retry or disposition.

1. **One retry authority.** An ``elspeth join`` follower builds its
   ``RetryManager`` from the run's ``settings.retry`` (admission makes the
   follower's config_hash equal to the leader's). A transient failure is then
   retried the same way whichever process claimed the row: the same
   node_state attempts, the same ``retry_exhausted`` reason and ``attempts``
   count, never the old follower-only ``transient_error_no_retry``.

2. **The re-claim attempt base comes from the Tier-1 record.** A retry writes
   node_state attempts ``offset, offset+1, ...`` inside ONE claim without
   moving the scheduler attempt; a lease rotation moves the scheduler attempt
   by exactly one. Before the fix the re-claim started at
   ``claimed.attempt - 1`` and re-inserted an attempt the lost claim had
   already written: ``UNIQUE(token_id, step_index, attempt)`` refused it, the
   reclaimer raised a Tier-1 ``LandscapeRecordError`` and the token was left
   with a FAILED work item and no outcome. The claim now starts above the
   token's recorded maximum.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, update

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import Determinism, PluginSchema, RunStatus
from elspeth.contracts.audit import NodeAttempt
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, OrchestrationInvariantError
from elspeth.contracts.identity import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import FollowerResultFact, SchedulerEventType, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.canonical import stable_hash
from elspeth.core.config import ElspethSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.leases import SchedulerLeaseRepository
from elspeth.core.landscape.scheduler.payloads import SchedulerPayloads
from elspeth.core.landscape.scheduler.work_items import item_from_mapping, work_item_id
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    node_states_table,
    payload_uses_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
    transform_errors_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator.follower import FollowerProcessor, build_follower_processor
from elspeth.engine.orchestrator.graph_wiring import assign_plugin_node_ids, build_source_id_map, load_edge_map
from elspeth.engine.orchestrator.processor_factory import build_row_processor
from elspeth.engine.orchestrator.types import PipelineConfig
from elspeth.engine.processor import RowProcessor
from elspeth.engine.scheduler_drain import ProcessorMode, UnstartedWorkInterrupted
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure import templates
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.templates import SandboxedTemplate
from elspeth.plugins.transforms.blob_text_expand import BlobTextExpand
from tests.fixtures.base_classes import _TestSchema, create_observed_contract
from tests.fixtures.landscape import leader_coordination_token, make_factory, register_test_node
from tests.fixtures.plugins import CollectSink, ListSource
from tests.integration.engine.test_multi_source_chaos import (
    _CLOCK_EPOCH,
    _LEASE_EXPIRY_ADVANCE,
    _build_two_source_pipeline,
    _scheduler_events,
)
from tests.integration.plugins.transforms.test_template_worker_loss import (
    _LOSS_MARKER_ENV,
    _LOST_TEXT,
    _worker_lost_on_the_first_request,
)

# The run's retry policy, parsed the way `elspeth run` / `elspeth join` parse it.
# max_delay_seconds caps the jittered backoff, so the retried attempts stay fast.
# max_attempts is NOT the RetrySettings default (3): a follower that ignored the
# handed policy for a default one would spend a different number of attempts
# (review-E1-follower-retry-r1 F1).
_SETTINGS_YAML = """
sources:
  stub:
    plugin: csv
    on_success: output
    options:
      path: /nonexistent/never-instantiated.csv
      on_validation_failure: discard
      schema:
        mode: observed
sinks:
  output:
    plugin: json
    on_write_failure: discard
    options:
      path: /nonexistent/never-instantiated.jsonl
      format: jsonl
      schema:
        mode: observed
retry:
  max_attempts: 4
  initial_delay_seconds: 0.01
  max_delay_seconds: 0.1
"""


def _run_settings() -> ElspethSettings:
    return load_settings_from_yaml_string(_SETTINGS_YAML)


# ---------------------------------------------------------------------------
# A scripted transform and the run it executes in
# ---------------------------------------------------------------------------

# Script actions, one per plugin call; the last action repeats.
_TRANSIENT = "transient"  # raise ConnectionError (engine-retryable)
_BUST = "bust"  # the leader's sweep rotates this claim's lease, then succeed
_OK = "ok"


class _ScriptedTransform(BaseTransform):
    """Transform whose Nth call does the Nth scripted action."""

    name = "scripted_retry_transform"
    determinism = Determinism.DETERMINISTIC
    input_schema: ClassVar[type[PluginSchema]] = _TestSchema
    output_schema: type[PluginSchema] = _TestSchema

    def __init__(
        self,
        script: tuple[str, ...],
        *,
        input_connection: str,
        on_success: str,
        bust: Callable[[str], None],
        on_call: Callable[[], None] | None = None,
    ) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.input = input_connection
        self.on_success = on_success
        self.on_error = "discard"
        self._script = script
        self._bust = bust
        self._on_call = on_call
        self.calls = 0

    def process(self, row: Any, ctx: Any) -> TransformResult:
        action = self._script[min(self.calls, len(self._script) - 1)]
        self.calls += 1
        if self._on_call is not None:
            self._on_call()
        if action == _TRANSIENT:
            raise ConnectionError("scripted transient failure")
        if action == _BUST:
            self._bust(ctx.run_id)
        return TransformResult.success(row, success_reason={"action": "test"})


class _RenderTransform(BaseTransform):
    """Renders the row through the real sandboxed render worker."""

    name = "follower_render_transform"
    determinism = Determinism.DETERMINISTIC
    input_schema: ClassVar[type[PluginSchema]] = _TestSchema
    output_schema: type[PluginSchema] = _TestSchema

    def __init__(self, *, input_connection: str, on_success: str) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.input = input_connection
        self.on_success = on_success
        self.on_error = "discard"
        self._template = SandboxedTemplate("{{ row.value }}")
        self.calls = 0

    def process(self, row: Any, ctx: Any) -> TransformResult:
        self.calls += 1
        out = {**row.to_dict(), "rendered": self._template.render(row={"value": row["value"]})}
        return TransformResult.success(PipelineRow(out, create_observed_contract(out)), success_reason={"action": "processed"})


@dataclass
class _Run:
    """One run seated by a leader, with its graph registered and one token READY."""

    db: LandscapeDB
    factory: RecorderFactory
    leader: CoordinationToken
    clock: MockClock
    payload_store: RunPayloadStore
    config: PipelineConfig
    graph: Any
    transforms: list[BaseTransform]
    token_id: str
    initial_work: TokenWorkItem
    rotate: Callable[[str], None]

    @property
    def run_id(self) -> str:
        return self.leader.run_id

    def follower(self, worker_id: str = "worker:retry-follower", *, heartbeat_seconds: int = 60) -> tuple[FollowerProcessor, PluginContext]:
        # worker_id is the run_workers primary key: scope it to the run so
        # runs sharing one database (the PostgreSQL module) never collide.
        member = self.factory.run_coordination.admit_follower(
            run_id=self.run_id,
            worker_id=f"{worker_id}:{self.run_id}",
            config_hash=stable_hash({}),
            window_seconds=80,
            payload_binding=self.payload_store.binding,
        )
        store = member_payload_store(
            self.db, binding=self.payload_store.binding, member_token=member, dependencies=self.payload_store.dependencies
        )
        factory = make_factory(self.db, payload_store=store)
        follower = build_follower_processor(
            factory=factory,
            member_token=member,
            graph=self.graph,
            config=self.config,
            payload_store=store,
            clock=self.clock,
            scheduler_heartbeat_seconds=heartbeat_seconds,
            retry_config=RuntimeRetryConfig.from_settings(_run_settings().retry),
        )
        ctx = PluginContext(
            run_id=self.run_id,
            config={},
            landscape=factory.plugin_audit_writer(),
            payload_store=store,
            member_token=member,
        )
        for transform in self.transforms:
            transform.on_start(ctx)
        return follower, ctx

    def leader_processor(self) -> tuple[RowProcessor, PluginContext]:
        """The leader/resume processor, built by the same builder `elspeth run` uses."""
        source_ids = build_source_id_map(self.graph)
        assign_plugin_node_ids(
            sources=self.config.sources,
            transforms=self.config.transforms,
            sinks=self.config.sinks,
            source_id_map=source_ids,
            transform_id_map=self.graph.get_transform_id_map(),
            sink_id_map=self.graph.get_sink_id_map(),
            aggregation_node_ids=frozenset(self.graph.get_aggregation_id_map().values()),
        )
        processor, _coalesce_map, _coalesce_executor = build_row_processor(
            graph=self.graph,
            config=self.config,
            settings=_run_settings(),
            factory=self.factory,
            run_id=self.run_id,
            source_id=source_ids["orders"],
            edge_map=load_edge_map(self.factory.data_flow, self.run_id),
            route_resolution_map=self.graph.get_route_resolution_map(),
            config_gate_id_map=self.graph.get_config_gate_id_map(),
            coalesce_id_map=self.graph.get_coalesce_id_map(),
            payload_store=self.payload_store,
            span_factory=SpanFactory(),
            clock=self.clock,
            max_workers=None,
            telemetry=None,
            mode=ProcessorMode.LEADER,
            coordination_token=self.leader,
            answered_beats=AnsweredBeats(),
            check_coordination_latch=None,
            stop_cause=None,
        )
        ctx = PluginContext(
            run_id=self.run_id,
            config={},
            landscape=self.factory.plugin_audit_writer(),
            payload_store=self.payload_store,
            member_token=self.leader.membership,
        )
        for transform in self.transforms:
            transform.on_start(ctx)
        return processor, ctx

    # -- durable read-backs ------------------------------------------------

    def cold_scheduler(self) -> TokenSchedulerRepository:
        store = RunPayloadStore.resume(
            self.db, binding=self.payload_store.binding, token=self.leader, dependencies=self.payload_store.dependencies
        )
        return make_factory(self.db, payload_store=store).scheduler

    def reload(self) -> dict[str, TokenWorkItem]:
        with self.db.read_only_connection() as conn:
            rows = conn.execute(select(token_work_items_table).where(token_work_items_table.c.run_id == self.run_id)).mappings().all()
            items = {row["token_id"]: item_from_mapping(row) for row in rows}
            assert len(items) == len(rows)
            return items

    def claim_owners(self, token_id: str) -> list[str]:
        return [
            event["to_lease_owner"]
            for event in _scheduler_events(self.db, self.run_id)
            if event["token_id"] == token_id and event["event_type"] == SchedulerEventType.CLAIM_READY
        ]

    def node_states(self, transform: BaseTransform) -> list[tuple[int, str]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                select(node_states_table.c.attempt, node_states_table.c.status)
                .where(node_states_table.c.token_id == self.token_id)
                .where(node_states_table.c.node_id == transform.node_id)
                .order_by(node_states_table.c.attempt)
            ).all()
        return [(int(row.attempt), str(row.status)) for row in rows]

    def claim_starts(self, transform: BaseTransform) -> list[int]:
        """For each attempt at the node, the attempt at which its claim began."""
        with self.db.connection() as conn:
            starts = conn.execute(
                select(node_states_table.c.claim_first_attempt)
                .where(node_states_table.c.token_id == self.token_id)
                .where(node_states_table.c.node_id == transform.node_id)
                .order_by(node_states_table.c.attempt)
            ).scalars()
            return [int(start) for start in starts]

    def node_state_errors(self, transform: BaseTransform) -> list[Any]:
        with self.db.connection() as conn:
            rows = conn.execute(
                select(node_states_table.c.error_json)
                .where(node_states_table.c.token_id == self.token_id)
                .where(node_states_table.c.node_id == transform.node_id)
                .order_by(node_states_table.c.attempt)
            ).all()
        return [None if row.error_json is None else json.loads(row.error_json) for row in rows]

    def work_items(self) -> list[tuple[str, int, str | None, str | None]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                select(
                    token_work_items_table.c.status,
                    token_work_items_table.c.attempt,
                    token_work_items_table.c.pending_sink_name,
                    token_work_items_table.c.pending_outcome,
                ).where(token_work_items_table.c.token_id == self.token_id)
            ).all()
        return [(str(r.status), int(r.attempt), r.pending_sink_name, r.pending_outcome) for r in rows]

    def transform_errors(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                select(transform_errors_table.c.error_details_json, transform_errors_table.c.destination).where(
                    transform_errors_table.c.token_id == self.token_id
                )
            ).all()
        return [{**json.loads(row.error_details_json), "destination": row.destination} for row in rows]

    def outcomes(self) -> list[tuple[str | None, str, bool]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path, token_outcomes_table.c.completed).where(
                    token_outcomes_table.c.token_id == self.token_id
                )
            ).all()
        return [(row.outcome, str(row.path), bool(row.completed)) for row in rows]


def _begin_run(
    tmp_path: Path,
    build_transforms: Callable[[Callable[[str], None], MockClock], list[BaseTransform]],
    *,
    db_url: str | None = None,
    blob: bytes | None = None,
) -> _Run:
    """Seat a leader, register the graph and put one source-complete token READY at the first transform.

    ``db_url`` selects the Landscape backend: SQLite under ``tmp_path`` by
    default; the PostgreSQL testcontainer module passes its server URL.
    """
    clock = MockClock(start=_CLOCK_EPOCH)
    db = LandscapeDB(db_url if db_url is not None else f"sqlite:///{tmp_path / 'audit.db'}")
    stage = RunPayloadContext.stage(db, root=tmp_path / "payloads", run_id=uuid4().hex)
    staging_factory = make_factory(db, payload_store=stage.store)
    run = staging_factory.run_lifecycle.begin_run(
        config={},
        canonical_version="v1",
        run_id=stage.run_id,
        leader_worker_id=f"retry-leader:{uuid4().hex}",
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
        payload_admission=stage.admission,
    )
    leader = leader_coordination_token(staging_factory, run.run_id)

    def rotate_the_in_flight_lease(run_id: str) -> None:
        """The leader's live sweep reaps this claim's lease while the plugin is inside it."""
        clock.advance(_LEASE_EXPIRY_ADVANCE)
        with db.engine.begin() as conn:
            aged = conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.run_id == run_id)
                .where(token_work_items_table.c.status == TokenWorkStatus.LEASED.value)
                .values(lease_expires_at=read_landscape_transaction_time(conn) - timedelta(seconds=1))
            )
            assert aged.rowcount == 1, f"expected exactly the in-flight lease to be LEASED, matched {aged.rowcount}"
        recovered = factory.scheduler.recover_expired_leases(coordination_token=leader, stall_budget_seconds=0)
        assert recovered == 1

    transforms = build_transforms(rotate_the_in_flight_lease, clock)
    data: dict[str, Any] = {"src": "orders", "value": 0}
    if blob is not None:
        data["blob_ref"] = sha256(blob).hexdigest()
    orders = ListSource([data], name="orders_source", on_success="inbound")
    config, graph = _build_two_source_pipeline(
        {"orders": orders}, transforms, {"output": CollectSink("output"), "quarantine": CollectSink("quarantine")}
    )
    payload_store = stage.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(graph))
    if blob is not None:
        writer = RunPayloadStore.resume(db, binding=payload_store.binding, token=leader)
        assert writer.store(blob) == data["blob_ref"]
    factory = make_factory(db, payload_store=payload_store)
    for node in graph.get_nodes():
        register_test_node(factory.data_flow, run.run_id, node.node_id, node_type=node.node_type, plugin_name=node.plugin_name)
    for edge in graph.get_edges():
        factory.data_flow.register_edge(edge.from_node, edge.to_node, edge.label, edge.mode, coordination_token=leader)
    source_ids = build_source_id_map(graph)
    factory.run_lifecycle.record_run_source(
        source_node_id=source_ids["orders"],
        source_name="orders",
        plugin_name=config.sources["orders"].name,
        config_hash=stable_hash({}),
        lifecycle_state="exhausted",
        coordination_token=leader,
    )
    # The READY item targets the first transform's node, read from the graph.
    first_node = graph.get_next_node(source_ids["orders"])
    assert first_node is not None
    row, token = factory.data_flow.create_row_with_token(
        source_ids["orders"], 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    factory.execution.record_completed_node_state(token.token_id, source_ids["orders"], 0, data, data, 0.0, coordination_token=leader)
    initial_work = factory.scheduler.enqueue_ready(
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=first_node,
        step_index=graph.get_node_step_map()[first_node],
        ingest_sequence=0,
        row_payload_json=factory.scheduler.serialize_row_payload(PipelineRow(data, create_observed_contract(data))),
        member_token=leader.membership,
    )
    return _Run(
        db=db,
        factory=factory,
        leader=leader,
        clock=clock,
        payload_store=payload_store,
        config=config,
        graph=graph,
        transforms=transforms,
        token_id=token.token_id,
        initial_work=initial_work,
        rotate=rotate_the_in_flight_lease,
    )


def _assert_retry_handoff(run: _Run) -> None:
    """The old worker can observe its loss before the producer checks the retry."""
    assert any(event["event_type"] == SchedulerEventType.LEASE_LOST.value for event in _scheduler_events(run.db, run.run_id))
    work = run.initial_work
    assert run.factory.scheduler.reads.can_relinquish_pending(
        run_id=run.run_id,
        caller_owner=run.leader.worker_id,
        pending={work.work_item_id: (work.token_id, work.row_id, work.node_id)},
    )


def _rotations(run: _Run) -> list[tuple[int, int]]:
    return [
        (int(event["from_attempt"]), int(event["to_attempt"]))
        for event in _scheduler_events(run.db, run.run_id)
        if event["token_id"] == run.token_id and event["event_type"] == SchedulerEventType.RECOVER_EXPIRED_LEASE.value
    ]


# ---------------------------------------------------------------------------
# Published READY children and the disposition edge of a live follower claim
# ---------------------------------------------------------------------------

_LINES = b"one\ntwo\n"


def _expansion_run(tmp_path: Path, *, expire_first: bool = False, db_url: str | None = None) -> _Run:
    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        start = _ScriptedTransform((_BUST, _OK) if expire_first else (_OK,), input_connection="inbound", on_success="blob", bust=bust)
        expand = BlobTextExpand({"schema": {"mode": "observed"}})
        expand.input = "blob"
        expand.on_success = "lines"
        expand.on_error = "discard"
        return [start, expand, _ScriptedTransform((_OK,), input_connection="lines", on_success="output", bust=bust)]

    return _begin_run(tmp_path, build, blob=_LINES, db_url=db_url)


def _ready_prefix(item: TokenWorkItem) -> str:
    from elspeth.contracts.identity import lineage_path_to_json

    cursor = (
        item.ingest_sequence,
        item.join_group_id,
        lineage_path_to_json(item.lineage_path),
        item.coalesce_node_id,
        item.coalesce_name,
        item.row_union_name,
        item.collector_name,
    )
    prefix = stable_hash(
        (
            f"token_work_items:{item.work_item_id}:ready",
            item.run_id,
            item.token_id,
            item.row_id,
            item.node_id,
            item.step_index,
            cursor,
            item.attempt,
            item.on_success_sink,
            None,
            None,
            None,
            sha256(item.row_payload_json.encode()).hexdigest(),
        )
    )
    return prefix


def _ready_site(item: TokenWorkItem, reader: str) -> str:
    from elspeth.core.canonical import canonical_json

    return _ready_prefix(item) + stable_hash(canonical_json(["scalar", reader, "blob_ref", None]))


def _blob_sites(run: _Run) -> set[str]:
    u = payload_uses_table.c
    with run.db.read_only_connection() as conn:
        return set(conn.scalars(select(u.site).where(u.owner_id == run.run_id, u.digest == sha256(_LINES).hexdigest(), u.site != "")))


def _remove_without_handoff(run: _Run, item: TokenWorkItem) -> None:
    """Corrupt this fixture's scheduler without writing a peer or rotation event."""
    with run.db.engine.begin() as conn:
        removed = conn.execute(delete(token_work_items_table).where(token_work_items_table.c.work_item_id == item.work_item_id))
        assert removed.rowcount == 1


@pytest.mark.parametrize("missing_sibling", [False, True], ids=["peer_claim", "absent_sibling"])
def test_ready_claim_race_keeps_the_other_expansion_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_sibling: bool) -> None:
    scenario_ready_claim_race(tmp_path, monkeypatch, missing_sibling=missing_sibling, db_url=None)


def scenario_ready_claim_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, missing_sibling: bool, db_url: str | None) -> None:
    run = _expansion_run(tmp_path, db_url=db_url)
    _, peer_ctx = run.follower("worker:peer")
    peer = peer_ctx.require_member_token()
    assert isinstance(peer_ctx.payload_store, RunPayloadStore)
    peer_scheduler = make_factory(run.db, payload_store=peer_ctx.payload_store).scheduler
    follower, ctx = run.follower()
    producer = ctx.require_member_token().worker_id
    prepare = SchedulerLeaseRepository._prepare_candidate
    taken: list[TokenWorkItem] = []
    siblings: list[TokenWorkItem] = []
    prepared_children: list[str] = []

    def race(repo: SchedulerLeaseRepository, payloads: SchedulerPayloads, *, run_id: str, status: TokenWorkStatus) -> Any:
        row, proof = prepare(repo, payloads, run_id=run_id, status=status)
        if row is None or row["token_id"] == run.token_id or repo is peer_scheduler.leases:
            return row, proof
        assert status is TokenWorkStatus.READY and proof is not None
        item = item_from_mapping(row)
        assert proof == (_ready_prefix(item), ())
        prepared_children.append(item.work_item_id)
        if not siblings:
            ready = [item for item in run.reload().values() if item.status is TokenWorkStatus.READY]
            assert len(ready) == 2
            (sibling,) = [item for item in ready if item.work_item_id != row["work_item_id"]]
            siblings.append(sibling)
            # A second member commits between the producer's read and its writer.
            claimed = peer_scheduler.claim_ready(member_token=peer, lease_owner=peer.worker_id, lease_seconds=60)
            assert claimed is not None and claimed.work_item_id == row["work_item_id"]
            taken.append(claimed)
            if missing_sibling:
                _remove_without_handoff(run, sibling)
        return row, proof

    monkeypatch.setattr(SchedulerLeaseRepository, "_prepare_candidate", race)
    if missing_sibling:
        with pytest.raises(OrchestrationInvariantError, match="Stranded"):
            follower._processor.drain_follower_ready_work(ctx)
        (sibling,) = siblings
        assert run.claim_owners(sibling.token_id) == []
    else:
        results = follower._processor.drain_follower_ready_work(ctx)
        (sibling,) = siblings
        assert [result.token.token_id for result in results] == [run.token_id, sibling.token_id]
        assert run.claim_owners(sibling.token_id) == [producer]
        assert run.reload()[sibling.token_id].status is TokenWorkStatus.PENDING_SINK
    (leased,) = taken
    assert prepared_children == ([leased.work_item_id] if missing_sibling else [leased.work_item_id, sibling.work_item_id])
    assert run.claim_owners(leased.token_id) == [peer.worker_id]
    assert run.reload()[leased.token_id] == leased
    assert run.cold_scheduler().reads.can_relinquish_pending(
        run_id=run.run_id, caller_owner=producer, pending={leased.work_item_id: (leased.token_id, leased.row_id, leased.node_id)}
    )


def test_ready_claim_does_not_retry_a_still_ready_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed availability check leaves the candidate READY without a peer handoff."""
    run = _expansion_run(tmp_path)
    scheduler = run.cold_scheduler()
    prepare = scheduler.leases._prepare_candidate
    attempts: list[str] = []

    def defer(payloads: SchedulerPayloads, *, run_id: str, status: TokenWorkStatus) -> Any:
        assert not attempts, "a still-READY candidate must not cause another discovery"
        row, proof = prepare(payloads, run_id=run_id, status=status)
        assert row is not None and proof is not None
        attempts.append(row["work_item_id"])
        with run.db.engine.begin() as conn:
            conn.execute(
                update(token_work_items_table)
                .where(token_work_items_table.c.work_item_id == row["work_item_id"])
                .values(available_at=read_landscape_transaction_time(conn) + timedelta(days=1))
            )
        return row, proof

    monkeypatch.setattr(scheduler.leases, "_prepare_candidate", defer)
    assert scheduler.claim_ready(member_token=run.leader.membership, lease_owner=run.leader.worker_id, lease_seconds=60) is None
    assert attempts == [run.initial_work.work_item_id]
    assert run.reload()[run.token_id].status is TokenWorkStatus.READY
    assert run.claim_owners(run.token_id) == []


@pytest.mark.parametrize("cut", ["before_prepare", "after_prepare", "absent", "absent_after_prepare", "wrong_owner", "wrong_attempt"])
def test_pending_sink_publication_observes_a_rotated_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    scenario_pending_sink_rotation(tmp_path, monkeypatch, cut=cut, db_url=None)


def scenario_pending_sink_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cut: str, db_url: str | None) -> None:
    run = _expansion_run(tmp_path, db_url=db_url)
    follower, ctx = run.follower()
    prepare = SchedulerPayloads.prepare_claim
    parks: list[TokenWorkItem] = []

    def interrupt(payloads: SchedulerPayloads, **kwargs: Any) -> Any:
        if kwargs["sink_name"] is None:
            return prepare(payloads, **kwargs)
        (current,) = [item for item in run.reload().values() if item.work_item_id == kwargs["item_id"]]
        assert current.status is TokenWorkStatus.LEASED
        parks.append(current)
        # The first child is already durable. Lose the second after its last
        # traversal heartbeat, on either side of preparing the sink proof.
        if len(parks) == 2 and cut == "absent":
            _remove_without_handoff(run, current)
        if len(parks) == 2 and cut == "before_prepare":
            run.rotate(run.run_id)
        scoped, proof = prepare(payloads, **kwargs)
        assert proof is not None
        if len(parks) == 2 and cut in {"after_prepare", "wrong_owner", "wrong_attempt"}:
            run.rotate(run.run_id)
            if cut != "after_prepare":
                # A matching previous ID alone cannot prove that this worker's
                # particular attempt was reaped.
                events = scheduler_events_table.c
                change = update(scheduler_events_table).where(
                    events.run_id == run.run_id,
                    events.token_id == current.token_id,
                    events.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE,
                )
                if cut == "wrong_owner":
                    change = change.values(from_lease_owner="worker:unrelated")
                else:
                    change = change.values(to_attempt=current.attempt + 2)
                with run.db.engine.begin() as conn:
                    assert conn.execute(change).rowcount == 1
        if len(parks) == 2 and cut == "absent_after_prepare":
            _remove_without_handoff(run, current)
        return scoped, proof

    with monkeypatch.context() as patch:
        patch.setattr(SchedulerPayloads, "prepare_claim", interrupt)
        if cut in {"absent", "absent_after_prepare", "wrong_owner", "wrong_attempt"}:
            with pytest.raises(AuditIntegrityError, match=r"Missing claimed scheduler item|[Ii]nconsistent scheduler recovery"):
                follower._processor.drain_follower_ready_work(ctx)
            assert len(parks) == 2
            return
        results = follower._processor.drain_follower_ready_work(ctx)
    first, abandoned = parks
    assert [result.token.token_id for result in results] == [run.token_id, first.token_id]
    assert results[0].path is TerminalPath.EXPAND_PARENT and results[1].scheduler_pending_sink
    items = run.reload()
    assert items[first.token_id].status is TokenWorkStatus.PENDING_SINK
    retry = items[abandoned.token_id]
    assert retry.status is TokenWorkStatus.READY and retry.attempt == abandoned.attempt + 1
    assert retry.work_item_id == work_item_id(run.run_id, retry.token_id, retry.node_id, retry.attempt)
    assert retry.row_payload_json == abandoned.row_payload_json
    before = _blob_sites(run)
    assert not any(
        e["event_type"] == SchedulerEventType.MARK_PENDING_SINK and e["token_id"] == retry.token_id
        for e in _scheduler_events(run.db, run.run_id)
    )
    replacement, fresh_ctx = run.follower("worker:replacement")
    (result,) = replacement._processor.drain_follower_ready_work(fresh_ctx)
    assert result.token.token_id == retry.token_id and result.scheduler_pending_sink
    assert run.claim_owners(retry.token_id) == [ctx.require_member_token().worker_id, fresh_ctx.require_member_token().worker_id]
    parked = run.reload()[retry.token_id]
    assert parked.status is TokenWorkStatus.PENDING_SINK and parked.work_item_id == retry.work_item_id
    assert _blob_sites(run) == before
    events = _scheduler_events(run.db, run.run_id)
    assert [
        event["from_attempt"]
        for event in events
        if event["token_id"] == retry.token_id and event["event_type"] == SchedulerEventType.MARK_PENDING_SINK
    ] == [retry.attempt]
    leader, leader_ctx = run.leader_processor()
    delivered = leader.drain_scheduled_work(leader_ctx)
    assert sorted(result.final_data["line"] for result in delivered) == ["one", "two"]


def test_lease_rotation_discards_only_the_abandoned_barrier_arrival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _expansion_run(tmp_path)
    follower, ctx = run.follower()
    processor = follower._processor
    mark_blocked = processor._scheduler.mark_blocked

    def arrive(*, token: TokenInfo, **kwargs: Any) -> tuple[None, list[Any]]:
        processor._record_barrier_arrival(replace(token, token_id="peer-hold"), barrier_key="test:peer")
        processor._record_barrier_arrival(token, barrier_key="test:hold")
        return None, []

    def interrupt(**kwargs: Any) -> TokenWorkItem:
        assert processor._live_barrier_hold(run.token_id).barrier_key == "test:hold"
        run.rotate(run.run_id)
        return mark_blocked(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(processor, "_process_single_token", arrive)
        patch.setattr(processor._scheduler, "mark_blocked", interrupt)
        assert processor.drain_follower_ready_work(ctx) == []
    assert run.reload()[run.token_id].attempt == 2
    replacement, fresh_ctx = run.follower("worker:replacement")
    parent, *children = replacement._processor.drain_follower_ready_work(fresh_ctx)
    assert parent.token.token_id == run.token_id and len(children) == 2
    assert run.token_id not in processor._live_barrier_holds
    assert processor._live_barrier_hold("peer-hold").barrier_key == "test:peer"


@pytest.mark.parametrize("cut", ["ordinary", "tier_one", "shutdown", "absent"])
def test_lease_rotation_before_failure_bookkeeping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    run = _expansion_run(tmp_path)
    follower, ctx = run.follower()
    processor = follower._processor
    mark_failed = processor._scheduler.mark_failed
    bug = FrameworkBugError("failed traversal")
    attempts: list[str] = []

    def fail_traversal(**kwargs: Any) -> None:
        if cut == "tier_one":
            raise bug
        if cut == "shutdown":
            raise UnstartedWorkInterrupted
        raise ValueError("processing failed before the final heartbeat")

    def interrupt(**kwargs: Any) -> TokenWorkItem:
        current = run.reload()[run.token_id]
        assert current.status is TokenWorkStatus.LEASED and current.work_item_id == kwargs["work_item_id"]
        attempts.append(current.work_item_id)
        if cut == "absent":
            _remove_without_handoff(run, current)
        else:
            run.rotate(run.run_id)
        return mark_failed(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(processor, "_process_single_token", fail_traversal)
        patch.setattr(processor._scheduler, "mark_failed", interrupt)
        if cut == "tier_one":
            with pytest.raises(FrameworkBugError) as caught:
                processor.drain_follower_ready_work(ctx)
            assert caught.value is bug
        elif cut == "absent":
            with pytest.raises(AuditIntegrityError, match="Missing claimed scheduler item"):
                processor.drain_follower_ready_work(ctx)
        else:
            assert processor.drain_follower_ready_work(ctx) == []
    assert len(attempts) == 1
    assert run.outcomes() == []
    if cut != "absent":
        retry = run.reload()[run.token_id]
        assert retry.status is TokenWorkStatus.READY and retry.attempt == 2 and retry.work_item_id != attempts[0]


@pytest.mark.parametrize("failed", [False, True], ids=["expired", "undecided_failure"])
def test_reclaimed_expansion_preserves_blob_obligation_and_one_follower_fact(tmp_path: Path, failed: bool) -> None:
    run = _expansion_run(tmp_path, expire_first=not failed)
    follower, ctx = run.follower()
    if failed:

        def fail_before_expansion(row: PipelineRow, ctx: PluginContext) -> TransformResult:
            raise FrameworkBugError("undecided before expansion")

        with pytest.MonkeyPatch.context() as patch, pytest.raises(FrameworkBugError, match="undecided before expansion"):
            patch.setattr(run.transforms[0], "process", fail_before_expansion)
            follower._processor.drain_follower_ready_work(ctx)
        assert run.work_items() == [(TokenWorkStatus.FAILED.value, 1, None, None)]
        assert run.cold_scheduler().leases.requeue_undecided_failed_work(coordination_token=run.leader) == 1
    else:
        assert follower._processor.drain_follower_ready_work(ctx) == []

    assert run.outcomes() == []
    assert list(run.cold_scheduler().reads.follower_results(run_id=run.run_id)) == []
    retry = run.reload()[run.token_id]
    assert retry.status is TokenWorkStatus.READY and retry.attempt == 2
    assert retry.work_item_id == work_item_id(run.run_id, run.token_id, run.initial_work.node_id, 2)
    assert retry.row_payload_json == run.initial_work.row_payload_json
    reader = run.transforms[1].node_id
    assert reader is not None
    original = _ready_site(run.initial_work, reader)
    assert _blob_sites(run) == {original, _ready_site(retry, reader), stable_hash((run.run_id, "rows", retry.row_id)) + original[64:]}
    other, other_ctx = run.follower("worker:replacement")
    parent, *children = other._processor.drain_follower_ready_work(other_ctx)
    assert parent.token.token_id == run.token_id and parent.path is TerminalPath.EXPAND_PARENT
    assert sorted(child.final_data["line"] for child in children) == ["one", "two"]
    assert run.claim_owners(run.token_id) == [ctx.require_member_token().worker_id, other_ctx.require_member_token().worker_id]
    assert list(run.cold_scheduler().reads.follower_results(run_id=run.run_id)) == [
        FollowerResultFact(TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT)
    ]


def test_failed_last_child_publication_rolls_back_scheduler_disposition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _expansion_run(tmp_path)
    follower, ctx = run.follower()
    original = _blob_sites(run)
    publish = SchedulerPayloads.publish_on
    published: list[str] = []

    def fail_last(payloads: SchedulerPayloads, *args: Any, **kwargs: Any) -> str:
        evidence = publish(payloads, *args, **kwargs)
        child = kwargs["work_item"]
        if child["token_id"] != run.token_id and child["status"] == TokenWorkStatus.READY:
            published.append(child["token_id"])
            if len(published) == 2:
                raise FrameworkBugError("last child publication")
        return evidence

    monkeypatch.setattr(SchedulerPayloads, "publish_on", fail_last)
    with pytest.raises(FrameworkBugError, match="last child publication"):
        follower._processor.drain_follower_ready_work(ctx)
    assert len(set(published)) == 2
    # The expansion's token audit precedes this scheduler transaction.
    # No child enqueue, publication, parent disposition or result survives.
    assert run.outcomes() == [("transient", "expand_parent", True)]
    (item,) = run.reload().values()
    assert item.token_id == run.token_id and item.status is TokenWorkStatus.LEASED
    assert _blob_sites(run) == original
    assert [event["event_type"] for event in _scheduler_events(run.db, run.run_id)] == [
        SchedulerEventType.ENQUEUE,
        SchedulerEventType.CLAIM_READY,
    ]
    assert list(run.cold_scheduler().reads.follower_results(run_id=run.run_id)) == []


# ---------------------------------------------------------------------------
# T1 / T3: retry inside a claim, then a lease rotation, then a re-claim
# ---------------------------------------------------------------------------


def _retry_then_rotate(tmp_path: Path, db_url: str | None) -> tuple[_Run, _ScriptedTransform, FollowerProcessor, PluginContext]:
    """Claim #1 on a follower: attempt 0 transient, attempt 1 loses its lease to the leader's sweep."""
    holder: list[_ScriptedTransform] = []

    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        transform = _ScriptedTransform((_TRANSIENT, _BUST, _OK), input_connection="inbound", on_success="output", bust=bust)
        holder.append(transform)
        return [transform]

    run = _begin_run(tmp_path, build, db_url=db_url)
    (transform,) = holder
    follower, ctx = run.follower()
    # The post-call heartbeat observes the rotation and abandons the claim:
    # the drain returns without a disposition and without raising.
    assert follower._processor.drain_follower_ready_work(ctx) == []
    assert run.node_states(transform) == [(0, "failed"), (1, "open")]
    assert run.work_items() == [(TokenWorkStatus.READY.value, 2, None, None)]
    assert _rotations(run) == [(1, 2)]
    return run, transform, follower, ctx


@pytest.mark.parametrize("reclaimer", ["same_follower", "other_follower"])
def test_a_follower_reclaim_after_an_in_claim_retry_writes_a_fresh_attempt(tmp_path: Path, reclaimer: str) -> None:
    """T1: the re-claim starts above the token's recorded attempts, whoever re-claims it."""
    scenario_follower_reclaim_after_an_in_claim_retry(tmp_path, reclaimer, db_url=None)


def scenario_follower_reclaim_after_an_in_claim_retry(tmp_path: Path, reclaimer: str, *, db_url: str | None) -> None:
    run, transform, follower, ctx = _retry_then_rotate(tmp_path, db_url)
    original = ctx.require_member_token().worker_id
    if reclaimer == "other_follower":
        follower, ctx = run.follower("worker:retry-follower-2")
    else:
        assert reclaimer == "same_follower"
    owner = ctx.require_member_token().worker_id
    assert (original == owner) == (reclaimer == "same_follower")

    results = follower._processor.drain_follower_ready_work(ctx)

    assert len(results) == 1
    # Attempt 1 stays OPEN: the lost claim abandoned it on purpose. The
    # re-claim writes attempt 2, not a second attempt 1.
    assert run.node_states(transform) == [(0, "failed"), (1, "open"), (2, "completed")]
    assert run.claim_starts(transform) == [0, 0, 2]
    assert run.work_items() == [(TokenWorkStatus.PENDING_SINK.value, 2, "output", "success")]
    assert run.transform_errors() == []
    assert transform.calls == 3
    _assert_retry_handoff(run)
    assert run.claim_owners(run.token_id) == [original, owner]
    parked = run.reload()[run.token_id]
    claimed = run.cold_scheduler().claim_pending_sink(coordination_token=run.leader, lease_owner=run.leader.worker_id, lease_seconds=60)
    assert claimed is not None and claimed.lease_owner == run.leader.worker_id
    assert claimed.work_item_id == parked.work_item_id and claimed.row_payload_json == parked.row_payload_json
    assert (claimed.pending_sink_name, claimed.pending_outcome) == ("output", "success")


def test_the_leader_reclaiming_a_rotated_follower_item_completes_it(tmp_path: Path) -> None:
    """T3: the leader drains through the same claim path; the item completes, the run is not aborted."""
    scenario_leader_reclaims_a_rotated_follower_item(tmp_path, db_url=None)


def scenario_leader_reclaims_a_rotated_follower_item(tmp_path: Path, *, db_url: str | None) -> None:
    run, transform, _, _ = _retry_then_rotate(tmp_path, db_url)
    processor, ctx = run.leader_processor()

    results = processor.drain_scheduled_work(ctx)

    assert [result.token.token_id for result in results] == [run.token_id]
    assert run.node_states(transform) == [(0, "failed"), (1, "open"), (2, "completed")]
    assert run.claim_starts(transform) == [0, 0, 2]
    assert run.work_items() == [(TokenWorkStatus.PENDING_SINK.value, 2, "output", "success")]
    _assert_retry_handoff(run)


# ---------------------------------------------------------------------------
# T2: retries at node N, then the lease is lost at a downstream node M
# ---------------------------------------------------------------------------


def test_a_reclaim_after_retries_upstream_and_a_loss_downstream_collides_at_neither_node(tmp_path: Path) -> None:
    """T2: one claim spans N and M; the re-drive restarts at N above every attempt the token recorded."""
    scenario_reclaim_after_upstream_retries_and_downstream_loss(tmp_path, db_url=None)


def scenario_reclaim_after_upstream_retries_and_downstream_loss(tmp_path: Path, *, db_url: str | None) -> None:
    holder: list[_ScriptedTransform] = []

    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        upstream = _ScriptedTransform((_TRANSIENT, _OK), input_connection="inbound", on_success="mid", bust=bust)
        downstream = _ScriptedTransform((_BUST, _OK), input_connection="mid", on_success="output", bust=bust)
        holder.extend([upstream, downstream])
        return [upstream, downstream]

    run = _begin_run(tmp_path, build, db_url=db_url)
    upstream, downstream = holder
    follower, ctx = run.follower()
    assert follower._processor.drain_follower_ready_work(ctx) == []
    assert run.node_states(upstream) == [(0, "failed"), (1, "completed")]
    assert run.node_states(downstream) == [(0, "open")]
    assert run.work_items() == [(TokenWorkStatus.READY.value, 2, None, None)]

    other, other_ctx = run.follower("worker:retry-follower-2")
    results = other._processor.drain_follower_ready_work(other_ctx)

    assert len(results) == 1
    # The base is token-scoped: attempt 2 at BOTH nodes. A node-scoped base
    # taken from M (max 0 -> 1) would re-insert attempt 1 at N.
    assert run.node_states(upstream) == [(0, "failed"), (1, "completed"), (2, "completed")]
    assert run.node_states(downstream) == [(0, "open"), (2, "completed")]
    assert (run.claim_starts(upstream), run.claim_starts(downstream)) == ([0, 0, 2], [0, 2])
    assert run.work_items() == [(TokenWorkStatus.PENDING_SINK.value, 2, "output", "success")]


# ---------------------------------------------------------------------------
# The claim base itself: token scope, one total base, first claims untouched
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scheduler_attempt", "earlier_claim_lost", "resume_attempt_offset", "recorded_attempts", "expected_offset"),
    [
        pytest.param(1, False, 0, (0, 1, 2), 0, id="first_claim_ignores_attempts_at_other_steps"),
        pytest.param(2, False, 0, (0,), 1, id="plain_rotation_keeps_the_rotation_offset"),
        pytest.param(2, False, 0, (0, 1), 2, id="rotation_after_an_in_claim_retry_rises_above_the_record"),
        pytest.param(2, False, 4, (0, 3), 1, id="restored_token_with_nothing_new_is_not_double_counted"),
        pytest.param(2, False, 4, (0, 3, 4, 5), 2, id="restored_token_whose_lost_claim_retried_rises_above_the_record"),
        pytest.param(1, True, 0, (0, 1, 2), 3, id="first_claim_of_later_work_rises_above_everything_after_a_lost_claim"),
        pytest.param(1, True, 3, (0, 1, 2), 0, id="first_claim_of_later_work_counts_a_restored_base_once"),
        pytest.param(1, True, 3, (0, 1, 2, 3, 4), 2, id="first_claim_of_later_work_rises_above_a_record_past_the_restored_base"),
    ],
)
def test_the_claim_attempt_base_is_derived_from_the_recorded_attempts(
    tmp_path: Path,
    scheduler_attempt: int,
    earlier_claim_lost: bool,
    resume_attempt_offset: int,
    recorded_attempts: tuple[int, ...],
    expected_offset: int,
) -> None:
    """The base is above every recorded attempt of the token, counting the token's own resume base once.

    A first claim of a token that lost no claim reads nothing for it.
    """
    run = _begin_run(
        tmp_path,
        lambda bust, _clock: [_ScriptedTransform((_OK,), input_connection="inbound", on_success="output", bust=bust)],
    )
    source_id = build_source_id_map(run.graph)["orders"]
    data = {"src": "orders", "value": 0}
    for attempt in recorded_attempts:
        if attempt == 0:
            continue  # _begin_run recorded the source's attempt 0
        run.factory.execution.record_completed_node_state(
            run.token_id, source_id, 0, data, data, 0.0, coordination_token=run.leader, attempt=NodeAttempt.begins_claim(attempt)
        )
    processor, _ctx = run.leader_processor()
    claimed = run.factory.scheduler.claim_ready(member_token=run.leader.membership, lease_owner=run.leader.worker_id, lease_seconds=300)
    assert claimed is not None and claimed.token_id == run.token_id
    token = TokenInfo(
        row_id=claimed.row_id,
        token_id=claimed.token_id,
        row_data=PipelineRow(data, create_observed_contract(data)),
        resume_attempt_offset=resume_attempt_offset,
        resume_checkpoint_id="checkpoint-under-test" if resume_attempt_offset else None,
    )

    statements: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, _parameters: object, _context: object, _many: bool) -> None:
        statements.append(statement)

    event.listen(run.db.engine, "before_cursor_execute", count)
    try:
        offset = processor._scheduler_drain.claim_attempt_offset(
            replace(claimed, attempt=scheduler_attempt, earlier_claim_lost=earlier_claim_lost), token
        )
    finally:
        event.remove(run.db.engine, "before_cursor_execute", count)

    assert offset == expected_offset
    nothing_to_rise_above = scheduler_attempt == 1 and not earlier_claim_lost
    assert resume_attempt_offset + offset > max(recorded_attempts) or nothing_to_rise_above
    if nothing_to_rise_above:
        assert statements == []
    else:
        assert len([statement for statement in statements if "FROM node_states" in statement]) == 1, statements


# ---------------------------------------------------------------------------
# A4 + T4: a follower retries exactly like the leader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Observed:
    node_states: list[tuple[int, str]]
    transform_errors: list[dict[str, Any]]
    outcomes: list[tuple[str | None, str, bool]]
    work_items: list[tuple[str, int, str | None, str | None]]
    calls: int


def _drain_once(tmp_path: Path, script: tuple[str, ...], mode: ProcessorMode) -> _Observed:
    holder: list[_ScriptedTransform] = []

    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        transform = _ScriptedTransform(script, input_connection="inbound", on_success="output", bust=bust)
        holder.append(transform)
        return [transform]

    run_dir = tmp_path / mode.value
    run_dir.mkdir()
    run = _begin_run(run_dir, build)
    (transform,) = holder
    if mode is ProcessorMode.FOLLOWER:
        follower, ctx = run.follower()
        follower._processor.drain_follower_ready_work(ctx)
    else:
        processor, ctx = run.leader_processor()
        processor.drain_scheduled_work(ctx)
    return _Observed(
        node_states=run.node_states(transform),
        transform_errors=run.transform_errors(),
        outcomes=run.outcomes(),
        work_items=[(status, attempt, sink, outcome) for status, attempt, sink, outcome in run.work_items()],
        calls=transform.calls,
    )


def test_a_follower_retries_a_transient_failure_and_the_row_succeeds(tmp_path: Path) -> None:
    """A4: two attempts on the follower, the second succeeds, nothing is routed."""
    observed = _drain_once(tmp_path, (_TRANSIENT, _OK), ProcessorMode.FOLLOWER)

    assert observed.calls == 2
    assert observed.node_states == [(0, "failed"), (1, "completed")]
    assert observed.transform_errors == []
    assert observed.work_items == [(TokenWorkStatus.PENDING_SINK.value, 1, "output", "success")]


def test_a_follower_that_spends_its_retries_routes_retry_exhausted(tmp_path: Path) -> None:
    """A4: every attempt fails; the row reaches on_error as retry_exhausted after max_attempts."""
    observed = _drain_once(tmp_path, (_TRANSIENT,), ProcessorMode.FOLLOWER)

    assert observed.calls == 4
    assert observed.node_states == [(0, "failed"), (1, "failed"), (2, "failed"), (3, "failed")]
    assert observed.transform_errors == [
        {"reason": "retry_exhausted", "error": "scripted transient failure", "attempts": 4, "destination": "discard"}
    ]
    assert observed.outcomes == [("failure", "quarantined_at_source", True)]
    assert observed.work_items == [(TokenWorkStatus.FAILED.value, 1, None, None)]


@pytest.mark.parametrize(
    "script",
    [(_TRANSIENT, _OK), (_TRANSIENT,)],
    ids=["retried_then_succeeds", "retries_exhausted"],
)
def test_leader_and_follower_record_the_same_retry_audit(tmp_path: Path, script: tuple[str, ...]) -> None:
    """T4: same pipeline, same transient pattern, same durable audit in either mode."""
    on_leader = _drain_once(tmp_path, script, ProcessorMode.LEADER)
    on_follower = _drain_once(tmp_path, script, ProcessorMode.FOLLOWER)

    assert on_follower.calls == on_leader.calls
    assert on_follower.node_states == on_leader.node_states
    assert on_follower.transform_errors == on_leader.transform_errors
    assert on_follower.outcomes == on_leader.outcomes
    assert "transient_error_no_retry" not in json.dumps(on_follower.transform_errors)


# ---------------------------------------------------------------------------
# A FAILED item is a fate only when its token recorded one
# ---------------------------------------------------------------------------


def test_a_run_completes_over_a_routed_failure_whose_token_has_its_outcome(tmp_path: Path) -> None:
    """Negative control: a routed failure leaves a FAILED item AND a completed outcome; COMPLETED is accepted."""
    scenario_run_completes_over_a_routed_failure(tmp_path, db_url=None)


def scenario_run_completes_over_a_routed_failure(tmp_path: Path, *, db_url: str | None) -> None:
    holder: list[_ScriptedTransform] = []

    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        transform = _ScriptedTransform((_TRANSIENT,), input_connection="inbound", on_success="output", bust=bust)
        holder.append(transform)
        return [transform]

    run = _begin_run(tmp_path, build, db_url=db_url)
    follower, ctx = run.follower()
    follower._processor.drain_follower_ready_work(ctx)
    assert run.work_items() == [(TokenWorkStatus.FAILED.value, 1, None, None)]
    assert run.outcomes() == [("failure", "quarantined_at_source", True)]

    completed = run.factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=run.leader)

    assert completed.status is RunStatus.COMPLETED


def test_a_run_is_not_completed_over_a_claim_that_died_mid_row(tmp_path: Path) -> None:
    """A FAILED item whose token has no outcome refuses every SUCCESS status; FAILED is still recordable."""
    scenario_run_is_not_completed_over_a_claim_that_died_mid_row(tmp_path, db_url=None)


def scenario_run_is_not_completed_over_a_claim_that_died_mid_row(tmp_path: Path, *, db_url: str | None) -> None:

    def build(bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        return [_ScriptedTransform((_OK,), input_connection="inbound", on_success="output", bust=bust)]

    run = _begin_run(tmp_path, build, db_url=db_url)
    follower, ctx = run.follower()
    (transform,) = run.transforms

    def tier_1_mid_row(row: Any, ctx: Any) -> TransformResult:
        raise FrameworkBugError("follower-side Tier-1 mid-row")

    with pytest.MonkeyPatch.context() as patch, pytest.raises(FrameworkBugError):
        patch.setattr(transform, "process", tier_1_mid_row)
        follower._processor.drain_follower_ready_work(ctx)
    assert run.work_items() == [(TokenWorkStatus.FAILED.value, 1, None, None)]
    assert run.outcomes() == []

    for success_status in (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY):
        with pytest.raises(OrchestrationInvariantError, match=r"token\(s\) have no completed terminal outcome") as refused:
            run.factory.run_lifecycle.complete_run(success_status, coordination_token=run.leader)
        assert run.token_id in str(refused.value)

    failed = run.factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=run.leader)
    assert failed.status is RunStatus.FAILED


# ---------------------------------------------------------------------------
# The item lease is refreshed after every attempt, not once per retry sequence
# ---------------------------------------------------------------------------


def test_the_item_lease_is_refreshed_after_each_retry_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W1 (measured): each attempt's ownership check heartbeats the lease once the interval elapsed."""
    heartbeats: list[str] = []
    real_heartbeat = TokenSchedulerRepository.heartbeat_lease

    def counting_heartbeat(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        heartbeats.append(kwargs["work_item_id"])
        return real_heartbeat(self, **kwargs)

    monkeypatch.setattr(TokenSchedulerRepository, "heartbeat_lease", counting_heartbeat)
    holder: list[_ScriptedTransform] = []
    heartbeat_seconds = 10

    def build(bust: Callable[[str], None], clock: MockClock) -> list[BaseTransform]:
        # Each plugin call outlasts the heartbeat interval on the process clock.
        transform = _ScriptedTransform(
            (_TRANSIENT, _TRANSIENT, _OK),
            input_connection="inbound",
            on_success="output",
            bust=bust,
            on_call=lambda: clock.advance(heartbeat_seconds + 1),
        )
        holder.append(transform)
        return [transform]

    run = _begin_run(tmp_path, build)
    follower, ctx = run.follower(heartbeat_seconds=heartbeat_seconds)
    follower._processor.drain_follower_ready_work(ctx)

    (transform,) = holder
    assert run.node_states(transform) == [(0, "failed"), (1, "failed"), (2, "completed")]
    # One refresh after each of the three attempts, all inside ONE node
    # iteration of ONE claim; the drain's own post-traversal check falls
    # inside the interval and does not write again.
    assert len(heartbeats) == 3
    assert len(set(heartbeats)) == 1


# ---------------------------------------------------------------------------
# T5: a lost render worker on a real follower drain is retried, not routed
# ---------------------------------------------------------------------------


@contextmanager
def _first_render_worker_lost(monkeypatch: pytest.MonkeyPatch, marker: Path) -> Iterator[None]:
    monkeypatch.setenv(_LOSS_MARKER_ENV, str(marker))
    templates._stop_template_workers()
    monkeypatch.setattr(templates, "_template_worker", _worker_lost_on_the_first_request)
    try:
        yield
    finally:
        templates._stop_template_workers()


def test_a_follower_retries_a_row_whose_render_worker_was_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T5: RC-9's retryable disposition holds on `elspeth join` too; the row is never routed."""
    holder: list[_RenderTransform] = []

    def build(_bust: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        transform = _RenderTransform(input_connection="inbound", on_success="output")
        holder.append(transform)
        return [transform]

    run = _begin_run(tmp_path, build)
    (transform,) = holder
    marker = tmp_path / "worker-lost"
    with _first_render_worker_lost(monkeypatch, marker):
        follower, ctx = run.follower()
        results = follower._processor.drain_follower_ready_work(ctx)
    assert marker.exists(), "the first render worker was never lost; the test proved nothing"

    assert len(results) == 1
    assert transform.calls == 2
    assert run.node_states(transform) == [(0, "failed"), (1, "completed")]
    assert run.node_state_errors(transform) == [{"exception": _LOST_TEXT, "type": "TemplateWorkerLostError"}, None]
    assert run.transform_errors() == []
    assert run.work_items() == [(TokenWorkStatus.PENDING_SINK.value, 1, "output", "success")]


# ---------------------------------------------------------------------------
# A2: one retry authority, enforced both ways
# ---------------------------------------------------------------------------


def test_a_leader_processor_refuses_a_follower_retry_config(tmp_path: Path) -> None:
    run = _begin_run(
        tmp_path,
        lambda bust, _clock: [_ScriptedTransform((_OK,), input_connection="inbound", on_success="output", bust=bust)],
    )
    with pytest.raises(OrchestrationInvariantError, match="follower_retry_config was passed to a 'leader'-mode row processor"):
        build_row_processor(
            graph=run.graph,
            config=run.config,
            settings=_run_settings(),
            factory=run.factory,
            run_id=run.run_id,
            source_id=build_source_id_map(run.graph)["orders"],
            edge_map=load_edge_map(run.factory.data_flow, run.run_id),
            route_resolution_map=run.graph.get_route_resolution_map(),
            config_gate_id_map=run.graph.get_config_gate_id_map(),
            coalesce_id_map=run.graph.get_coalesce_id_map(),
            payload_store=run.payload_store,
            span_factory=SpanFactory(),
            clock=run.clock,
            max_workers=None,
            telemetry=None,
            mode=ProcessorMode.LEADER,
            coordination_token=run.leader,
            follower_retry_config=RuntimeRetryConfig.from_settings(_run_settings().retry),
            answered_beats=AnsweredBeats(),
            check_coordination_latch=None,
            stop_cause=None,
        )
