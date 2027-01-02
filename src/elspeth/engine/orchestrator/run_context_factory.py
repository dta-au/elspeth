"""RunContextFactory: per-run PluginContext construction and lifecycle startup.

Split out of the old ``RunExecutionCore`` by lifecycle boundary
(elspeth-b53a093321): this module owns the construction of the per-run
:class:`RunContext` — node-id assignment, PluginContext creation, the
``on_start`` plugin lifecycle (with cleanup on failure), and processor
assembly via the injected :class:`ProcessorFactory`. Shared verbatim by the
main run path (``LeaderDrainCoordinator.execute_run``) and the resume path
(``ResumeCoordinator.process_resumed_rows``).

Dependencies held by the factory:
- ``_ceremony``: RunCeremony for telemetry emission into the PluginContext
- ``_rate_limit_registry``: RateLimitRegistry for the PluginContext
- ``_concurrency_config``: RuntimeConcurrencyConfig for the PluginContext
- ``_processor_factory``: ProcessorFactory for traversal/coalesce assembly
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, cast

from elspeth.contracts import (
    TransformProtocol,
)
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.types import NodeID
from elspeth.core.config import RetrySettings
from elspeth.core.payload_ledger.plugin_access import plugin_payload_port
from elspeth.core.replay_payload_store import SourceBoundPayloadStore, collect_source_payload_refs, source_refusals
from elspeth.engine.admission import uncapped_calls
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.engine.orchestrator.cleanup import cleanup_plugins, plugin_node_scope
from elspeth.engine.orchestrator.graph_wiring import assign_plugin_node_ids, collector_transforms
from elspeth.engine.orchestrator.run_mode_policy import AdmittedRun, RuntimeRunMode, require_runtime_run_mode
from elspeth.engine.orchestrator.run_state import (
    AggNodeEntry,
    RunContext,
)
from elspeth.engine.orchestrator.source_compatibility import admit_registered_graph
from elspeth.engine.orchestrator.source_replay import AuditedSource, prepare_verified_sources

if TYPE_CHECKING:
    from elspeth.contracts.config.runtime import RuntimeConcurrencyConfig
    from elspeth.contracts.coordination import CoordinationToken, StopCause
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_protocols import SinkProtocol, SourceProtocol
    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.core.rate_limit import RateLimitRegistry
    from elspeth.engine.answered_beats import AnsweredBeats
    from elspeth.engine.barrier_coordination import BarrierJournalRestoreContext
    from elspeth.engine.orchestrator.ceremony import RunCeremony
    from elspeth.engine.orchestrator.processor_factory import ProcessorFactory
    from elspeth.engine.orchestrator.run_state import (
        GraphArtifacts,
    )
    from elspeth.engine.orchestrator.types import (
        PipelineConfig,
    )


def build_agg_transform_lookup(config: PipelineConfig) -> dict[str, AggNodeEntry]:
    """Index batch-aware transforms sitting at aggregation nodes, by node id.

    config.transforms is homogeneous (Sequence[RowPlugin]) — protocol
    conformance is deliberately not re-measured here (elspeth-8783933d99):
    doing so silently dropped non-conforming transforms from the
    aggregation-timeout lookup, so their nodes never fired timeout flushes.
    """
    agg_transform_lookup: dict[str, AggNodeEntry] = {}
    if config.aggregation_settings:
        for t in config.transforms:
            if t.is_batch_aware and t.node_id is not None and t.node_id in config.aggregation_settings:
                agg_transform_lookup[t.node_id] = AggNodeEntry(transform=t, node_id=NodeID(t.node_id))
    return agg_transform_lookup


class RunContextFactory:
    """Builds the per-run RunContext: node ids, PluginContext, on_start, processor.

    Owns exactly the run-context construction lifecycle — everything that
    must happen between graph registration and the first processed row. Sink
    writing lives in :class:`~elspeth.engine.orchestrator.sink_flush.SinkFlushCoordinator`;
    processor assembly detail lives in the injected
    :class:`~elspeth.engine.orchestrator.processor_factory.ProcessorFactory`.
    """

    def __init__(
        self,
        *,
        ceremony: RunCeremony,
        rate_limit_registry: RateLimitRegistry | None,
        concurrency_config: RuntimeConcurrencyConfig | None,
        processor_factory: ProcessorFactory,
        issued_runs: Mapping[int, AdmittedRun] | None = None,
        llm_call_governance: LLMCallGovernance | None = None,
        call_mode_session_factory: Callable[[RecorderFactory, RuntimeRunMode, str], CallModeSession] | None = None,
    ) -> None:
        self._issued_runs = issued_runs if issued_runs is not None else {}
        self._ceremony = ceremony
        self._rate_limit_registry = rate_limit_registry
        self._concurrency_config = concurrency_config
        self._processor_factory = processor_factory
        self._llm_call_governance = llm_call_governance
        self._call_mode_session_factory = call_mode_session_factory

    def initialize_run_context(
        self,
        factory: RecorderFactory,
        run_id: str,
        config: PipelineConfig,
        graph: ExecutionGraph,
        settings: ElspethSettings | None,
        artifacts: GraphArtifacts,
        payload_store: PayloadStore,
        *,
        shutdown_event: threading.Event,
        answered_beats: AnsweredBeats | None,
        include_source_on_start: bool = True,
        admitted_run: AdmittedRun | None = None,
        barrier_restore: BarrierJournalRestoreContext | None = None,
        coordination_token: CoordinationToken | None = None,
        check_coordination_latch: Callable[[], None] | None,
        stop_cause: Callable[[], StopCause] | None,
    ) -> RunContext:
        """Initialize run context: assign node IDs, create PluginContext, call on_start, build processor.

        Args:
            shutdown_event: Active event shared by plugin execution and limiter waits.
            answered_beats: The leader's record of answered beats, for its sweep. None only without a coordination token.
            include_source_on_start: If True, call source.on_start(). False for resume
                (source was fully consumed in original run).
            barrier_restore: Resume-only journal-restore inputs (F1); None on
                the normal run path.
            coordination_token: Leader fencing token (ADR-030). Threaded into
                the RowProcessor so its worker identity doubles as the
                scheduler lease_owner and so the slice-2 step-4 fenced verbs
                (repair sweep, ingest) can present it.

        Returns:
            RunContext with ctx, processor, coalesce_executor, coalesce_node_map,
            and agg_transform_lookup.
        """
        runtime_mode = require_runtime_run_mode(config, settings, admitted_run, self._issued_runs)
        source_id = artifacts.source_id
        sink_id_map = dict(artifacts.sink_id_map)
        transform_id_map = dict(artifacts.transform_id_map)
        config_gate_id_map = dict(artifacts.config_gate_id_map)
        coalesce_id_map = dict(artifacts.coalesce_id_map)
        edge_map = dict(artifacts.edge_map)
        route_resolution_map = graph.get_route_resolution_map()
        aggregation_node_ids = frozenset(graph.get_aggregation_id_map().values())

        # Assign node_ids to all plugins
        assign_plugin_node_ids(
            sources=config.sources,
            transforms=config.transforms,
            sinks=config.sinks,
            source_id_map=artifacts.source_id_map,
            transform_id_map=transform_id_map,
            sink_id_map=sink_id_map,
            aggregation_node_ids=aggregation_node_ids,
        )
        transforms = (*config.transforms, *collector_transforms(graph))

        # Create context with the PluginAuditWriter
        call_mode_session: CallModeSession | None = None
        plugin_payload_store = plugin_payload_port(payload_store)
        if runtime_mode.mode is not RunMode.LIVE:
            source_run_id = runtime_mode.replay_from
            if source_run_id is None:
                raise RuntimeError("Replay/verify source run ID is missing")
            if factory.audited_sources is None:
                raise RuntimeError("Replay/verify source snapshot was not admitted before plugin startup")
            admit_registered_graph(factory, source_run_id=source_run_id, current_run_id=run_id)
            audited = cast("Mapping[str, AuditedSource]", factory.audited_sources)
            quarantined: set[tuple[str, int]] = set()
            for audited_source in audited.values():
                for row in audited_source.rows:
                    if row.is_quarantined:
                        if row.source_row_index is None:
                            raise AuditIntegrityError("Quarantined source row has no recorded position")
                        quarantined.add((audited_source.source_run_node_id, row.source_row_index))
            refs = collect_source_payload_refs(
                factory,
                source_run_id,
                source_store=payload_store,
                graph=graph,
                quarantined_rows=frozenset(quarantined),
            )
            plugin_payload_store = SourceBoundPayloadStore(
                mode=runtime_mode.mode,
                source_store=payload_store,
                current_store=payload_store,
                source_refs=refs.input_refs,
                output_refs=refs.output_refs,
                existence_refs=refs.existence_refs,
                refusals=source_refusals(payload_store, source_run_id, refs.accepted_readers),
            )
            if self._call_mode_session_factory is None:
                if coordination_token is None:
                    raise RuntimeError("Replay/verify requires a current leader token before call comparison")
                call_mode_session = AuditedCallModeSession(
                    factory,
                    current_run_id=run_id,
                    source_run_id=source_run_id,
                    mode=runtime_mode.mode,
                    coordination_token=coordination_token,
                )
            else:
                call_mode_session = self._call_mode_session_factory(factory, runtime_mode, run_id)
        ctx = PluginContext(
            llm_call_governance=self._llm_call_governance,
            run_id=run_id,
            config=config.config,
            landscape=factory.plugin_audit_writer(),
            _source_error_counts=None if include_source_on_start else factory.data_flow.errors.source_error_counts(run_id),
            payload_store=plugin_payload_store,
            rate_limit_registry=self._rate_limit_registry.for_run(shutdown_event) if self._rate_limit_registry is not None else None,
            concurrency_config=self._concurrency_config,
            retry_config=RuntimeRetryConfig.from_settings(settings.retry if settings is not None else RetrySettings()),
            telemetry_emit=self._ceremony.emit_telemetry,
            shutdown_event=shutdown_event,
            coordination_token=coordination_token,
            run_mode=runtime_mode.mode,
            replay_from=runtime_mode.replay_from,
            call_mode_session=call_mode_session,
            audited_sources=factory.audited_sources,
        )

        # Set node_id on context for source validation error attribution
        # This must be set BEFORE source.load() so that any validation errors
        # (e.g., malformed CSV rows) can be attributed to the source node
        ctx.node_id = source_id

        started_sources: dict[str, SourceProtocol] = {}
        started_transforms: list[TransformProtocol] = []
        started_sinks: dict[str, SinkProtocol] = {}
        try:
            if include_source_on_start and runtime_mode.mode is not RunMode.REPLAY:
                for source_name, source in config.sources.items():
                    with plugin_node_scope(ctx, source.node_id), uncapped_calls(run_id, check_coordination_latch):
                        source.on_start(ctx)
                    started_sources[source_name] = source
                ctx.node_id = source_id
            if runtime_mode.mode is RunMode.VERIFY:
                if coordination_token is None or factory.audited_sources is None:
                    raise RuntimeError("Verify source preflight lacks coordination or audited source evidence")
                ctx.verified_sources = prepare_verified_sources(
                    factory,
                    run_id,
                    cast("Mapping[str, AuditedSource]", factory.audited_sources),
                    config.sources,
                    ctx,
                    coordination_token,
                )
            for transform in transforms:
                with plugin_node_scope(ctx, transform.node_id), uncapped_calls(run_id, check_coordination_latch):
                    transform.on_start(ctx)
                started_transforms.append(transform)
            if runtime_mode.mode is RunMode.LIVE:
                for sink_name, sink in config.sinks.items():
                    with plugin_node_scope(ctx, sink.node_id), uncapped_calls(run_id, check_coordination_latch):
                        sink.on_start(ctx)
                    started_sinks[sink_name] = sink

            processor, coalesce_node_map, coalesce_executor = self._processor_factory.build_processor(
                graph=graph,
                config=config,
                settings=settings,
                factory=factory,
                run_id=run_id,
                source_id=source_id,
                edge_map=edge_map,
                route_resolution_map=route_resolution_map,
                config_gate_id_map=config_gate_id_map,
                coalesce_id_map=coalesce_id_map,
                payload_store=payload_store,
                answered_beats=answered_beats,
                barrier_restore=barrier_restore,
                coordination_token=coordination_token,
                check_coordination_latch=check_coordination_latch,
                stop_cause=stop_cause,
            )
        except BaseException as pending_exc:
            cleanup_plugins(
                config,
                ctx,
                include_source=include_source_on_start,
                pending_exc=pending_exc,
                started_sources=started_sources,
                started_transforms=tuple(started_transforms),
                started_sinks=started_sinks,
            )
            raise

        # Pre-compute aggregation transform lookup for O(1) access per timeout check
        agg_transform_lookup = build_agg_transform_lookup(config)

        return RunContext(
            ctx=ctx,
            processor=processor,
            coalesce_executor=coalesce_executor,
            coalesce_node_map=coalesce_node_map,
            agg_transform_lookup=agg_transform_lookup,
            transforms=transforms,
        )
