"""JoinAdmissionService: §B.1 atomic follower admission (ADR-030).

Extracted from ``Orchestrator.join_run`` / ``Orchestrator._join_preflight``
(archived issue elspeth-9e71ae82a4). ``Orchestrator.join_run`` remains the public
entry point and delegates here verbatim.

Behaviour-preserving: preflight ordering (filesystem checks BEFORE touching
the registry), the config-hash recipe (``stable_hash(resolve_config(settings))``),
and the single-transaction ``admit_follower`` call are unchanged. Tests that
previously patched ``…orchestrator.core.resolve_config`` / ``.stable_hash`` /
``.os.access`` patch this module instead.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from elspeth.contracts import RunStatus, hashing
from elspeth.contracts import errors as contract_errors
from elspeth.contracts.coordination import (
    DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
    WorkerMembershipToken,
    mint_worker_id,
)
from elspeth.contracts.enums import NodeType, RoutingMode, RunMode
from elspeth.contracts.errors import AuditIntegrityError, JoinNotReadyError, JoinRefusedError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.sink_effects import SinkEffectAuditContextCapability
from elspeth.core.canonical import stable_hash
from elspeth.core.config import resolve_config
from elspeth.core.landscape.factory import LandscapeReadRepositories, RecorderFactory
from elspeth.core.landscape.held_locks import RunLockWaits
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.payload_ledger.arbitration import repeat_while_held
from elspeth.engine.orchestrator.implementation_compatibility import check_implementation_compatibility
from elspeth.engine.orchestrator.run_mode_policy import configured_run_mode

if TYPE_CHECKING:
    from elspeth.contracts.audit import Run
    from elspeth.contracts.payload_identity import PayloadBinding
    from elspeth.contracts.rate_limit import RateLimitPolicy
    from elspeth.core.config import ElspethSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape import LandscapeDB
    from elspeth.engine.orchestrator.types import PipelineConfig


def _departure_summary(error: Exception) -> str:
    """One line naming a departure failure, from typed attributes only.

    A DBAPI error carries the driver's message in ``orig``; any other SQLAlchemy
    error's text can echo the SQL statement, so only its class is kept. Errors
    outside the database layer keep their message.
    """
    if isinstance(error, DBAPIError):
        return f"{type(error).__name__}: {error.orig}"
    if isinstance(error, SQLAlchemyError):
        return type(error).__name__
    return f"{type(error).__name__}: {error}"


def _arrival_risk(settings: ElspethSettings, config: PipelineConfig, graph: ExecutionGraph) -> str | None:
    names = [f'"{step.name}"' for step in settings.aggregations if step.trigger.groups_by_count]
    if names:
        subject = f"The step {names[0]} groups" if len(names) == 1 else f"The steps {', '.join(names[:-1])} and {names[-1]} group"
        return f"{subject} rows by count. A second worker could change the groups and the results"
    for merge in settings.coalesce:
        if not merge.has_all_branch_semantics:
            return f'The step "{merge.name}" can finish before all branches arrive. A second worker could change which branches it uses'
    if settings.collectors:
        return f'The step "{settings.collectors[0].name}" collects parts of a split row. A second worker could change their arrival order'
    if settings.aggregations or settings.transforms or settings.gates:
        groups = {str(node): name for name, node in graph.get_aggregation_id_map().items()}
        # A fork can feed a transform by MOVE as well as a barrier by COPY.
        branches = set(graph.get_branch_first_nodes().values())
        splits = {node for i, node in graph.get_transform_id_map().items() if config.transforms[i].creates_tokens}
        releases = set(groups) | splits
        # A group flush straight to an output leaves only pending sink writes for the leader.
        claimable: set[str] = set(splits)
        for node in graph.topological_order():
            if node in branches or any(edge.from_node in releases for edge in graph.get_incoming_edges(node)):
                if node in groups:
                    return f'The step "{groups[node]}" groups rows released together. A second worker could change their order'
                releases.add(node)
                claimable.add(node)
        for name, sink_id in graph.get_sink_id_map().items():
            sink = config.sinks[name]
            # Local CSV requests terminal paths precisely when ordinary rows set the columns.
            if not isinstance(sink, SinkEffectAuditContextCapability) or not sink.requires_terminal_path:
                continue
            if any(
                edge.mode is RoutingMode.COPY or (edge.from_node in claimable and edge.mode is not RoutingMode.DIVERT)
                for edge in graph.get_incoming_edges(sink_id)
            ):
                return (
                    f'The output "{name}" takes its columns from the first ordinary row it writes to a new file. '
                    "A fixed schema declaring all its fields allows several workers. "
                    "A second worker could change which row arrives first"
                )
    return None


class JoinAdmissionService:
    """Owns the cooperative follower attach path (NOT a ``resume()`` variant)."""

    def __init__(self, *, db: LandscapeDB, rate_limit_policy: RateLimitPolicy) -> None:
        self._db = db
        self._rate_limit_policy = rate_limit_policy

    def _check_join_compatibility(
        self,
        read_factory: LandscapeReadRepositories,
        run: Run,
        run_id: str,
        config: PipelineConfig,
        graph: ExecutionGraph,
        settings: ElspethSettings,
        *,
        defer_to_admission_on_dead_leader: bool = True,
    ) -> None:
        if run.run_mode is not RunMode.LIVE:
            raise JoinRefusedError(run_id, f"{run.run_mode.value} runs require a single worker")
        if risk := _arrival_risk(settings, config, graph):
            raise JoinRefusedError(
                run_id,
                f"{risk}, "
                "so this run takes one worker only. The worker that is running finishes it alone. "
                f"If that worker has stopped, wait {DEFAULT_RUN_LIVENESS_WINDOW_SECONDS:.0f} seconds, then use `elspeth resume {run_id} --settings <settings_file>`.",
            )
        if run.canonical_version != hashing.CANONICAL_VERSION:
            raise JoinRefusedError(
                run_id,
                f"canonical version changed from {run.canonical_version!r} to {hashing.CANONICAL_VERSION!r}",
            )
        # The leader seeds every source READY before it registers any edge, and
        # moves a source past READY only in the source loop, after the last edge
        # commits. A source past READY therefore marks graph registration
        # complete. Read it before the edges so the edge read sees every edge
        # committed before the marker.
        records = read_factory.run_lifecycle.get_run_source_lifecycle_records(run_id)
        try:
            states = {node_id: RunSourceLifecycleState(record.lifecycle_state) for node_id, record in records.items()}
        except ValueError as exc:
            # The column's CHECK admits only RunSourceLifecycleState values.
            raise AuditIntegrityError(f"run {run_id!r} has a run_sources lifecycle state outside RunSourceLifecycleState") from exc
        graph_registered = any(state is not RunSourceLifecycleState.READY for state in states.values())
        if graph_registered:
            # One registration wrote the source nodes and their run_sources rows
            # from one graph, nodes first, so the two sets must agree once the
            # marker is set. A follower-graph difference is skew, refused by the
            # implementation check below.
            source_node_ids = {node.node_id for node in read_factory.data_flow.get_nodes(run_id) if node.node_type is NodeType.SOURCE}
            if set(states) != source_node_ids:
                raise AuditIntegrityError(f"run {run_id!r} run_sources rows do not cover its recorded source nodes")
        else:
            if defer_to_admission_on_dead_leader:
                leader = RunCoordinationRepository(self._db.engine).seat_holder(run_id=run_id)
                if leader is None or not leader.seat_live:
                    return
            raise JoinNotReadyError(run_id, "the run's leader has not finished registering its graph; retry the join")
        recorded_edges = {
            (edge.from_node_id, edge.to_node_id, edge.label, edge.default_mode) for edge in read_factory.data_flow.get_edges(run_id)
        }
        expected_edges = {(edge.from_node, edge.to_node, edge.label, edge.mode) for edge in graph.get_edges()}
        if recorded_edges != expected_edges:
            raise JoinRefusedError(run_id, "recorded graph edges do not match follower graph")
        implementation_check = check_implementation_compatibility(read_factory, run_id, config, graph)
        if not implementation_check.can_resume:
            assert implementation_check.reason is not None
            raise JoinRefusedError(run_id, implementation_check.reason)

    @staticmethod
    def _join_preflight(db: LandscapeDB, run_id: str) -> None:
        """§B.1 step 0: filesystem write-access preflight for the join path.

        Verifies that the joining process can write to the DB file, its
        containing directory, and any existing ``-wal`` / ``-shm`` sidecars
        BEFORE touching the registry.  Raises :class:`JoinRefusedError` with
        an actionable path and description on any failure so the operator
        knows exactly what permission is missing.

        SQLCipher: passphrase is verified implicitly by LandscapeDB's PRAGMA
        probe at open time (the engine construction that precedes this call
        fails with an opaque SQLite error if the passphrase is wrong).  This
        preflight only handles filesystem-level write access.

        Non-SQLite (Postgres): no filesystem sidecars exist; skip silently.
        """
        url = db.connection_string
        if not url.startswith("sqlite"):
            # Postgres / other backends: no filesystem sidecars to check.
            return

        # Extract the SQLite database path
        # (handles sqlite:///path, sqlite:////abs/path, and :memory: forms).
        from elspeth.contracts.database_url import parse_database_url

        parsed_url = parse_database_url(url)
        db_file = parsed_url.database
        if db_file is None or db_file in ("", ":memory:"):
            return  # in-memory: no filesystem checks needed

        db_path = Path(db_file)
        if not db_path.is_absolute():
            db_path = Path.cwd() / db_path

        checks: list[tuple[Path, str]] = [
            (db_path, "write access to the audit DB file"),
            (db_path.parent, "write access to the audit DB directory"),
        ]
        for sidecar_suffix in ("-wal", "-shm"):
            sidecar = db_path.parent / (db_path.name + sidecar_suffix)
            if sidecar.exists():
                checks.append((sidecar, f"write access to {sidecar_suffix} sidecar"))

        for path, description in checks:
            if not os.access(path, os.W_OK):
                raise JoinRefusedError(
                    run_id,
                    f"filesystem preflight failed: {description} at {path} — "
                    "ensure the joining process has write permission "
                    "(shared group + group-writable state directory required for "
                    "cross-uid joins; see ADR-030 §B.1 step 0 and the slice-6 runbook)",
                )

    def join_run(
        self,
        run_id: str,
        settings: ElspethSettings,
        *,
        config: PipelineConfig,
        graph: ExecutionGraph,
        window_seconds: float | None = None,
        payload_binding: PayloadBinding | None = None,
    ) -> WorkerMembershipToken:
        """§B.1: atomic follower admission — new public entry point (ADR-030).

        NOT a ``resume()`` variant.  ``resume()`` keeps refusing
        RUNNING-with-live-leader; ``join_run`` is the cooperative follower
        attach path.

        Steps performed (design §B.1):

        0. Filesystem preflight — write access to DB file + dir + any
           existing ``-wal``/``-shm`` sidecars.  Raises :class:`JoinRefusedError`
           naming the path if the joining process cannot write.

        1. DB is already open through ``self._db`` (the caller's
           ``LandscapeDB`` carries the PRAGMA probe + epoch check — G28
           cross-process uniformity by construction).

        2. Read the run before admission. A matching, RUNNING run must use the
           current canonical version, have finished registering its graph
           (some source has left ``ready``, which the leader does only after
           its last edge commits), record exactly the follower graph's edges,
           and match the follower's plugin implementation evidence.
           Unfinished registration is retryable while the leader seat is live;
           an absent or still-expired seat receives the admission
           transaction's seat refusal. After registration, any edge difference
           is a refusal.

        3. Atomic admission (one ``BEGIN IMMEDIATE`` transaction via
           :meth:`RunCoordinationRepository.admit_follower`):

           - read the run header — status must be
             ``RUNNING``, else :class:`JoinRefusedError`;
           - joiner's resolved settings hash must equal ``config_hash``,
             else refused (different pipeline ⇒ different graph + barrier
             keys);
           - the injected rate limit policy must match the run header;
           - ``run_coordination`` seat must be live against the Landscape
             database clock (``leader_heartbeat_expires_at >= database_now``,
             ADR-047), else refused ("no live leader — use ``elspeth resume``");
           - ``INSERT run_workers`` (role='follower', status='active') +
             ``worker_register`` event.  COMMIT.

        After every admission, the run's version, graph, and plugin evidence
        are checked again. A refusal then records registration and departure
        for that follower.

        Args:
            run_id: Landscape run ID to join.
            settings: The joining process's resolved ``ElspethSettings``.
                Its ``stable_hash(resolve_config(settings))`` is compared
                to ``runs.config_hash``; they must be equal.
            window_seconds: Heartbeat liveness window (defaults to
                :data:`~elspeth.contracts.coordination.DEFAULT_RUN_LIVENESS_WINDOW_SECONDS`).

        Returns:
            The follower's :class:`WorkerMembershipToken` — ``(run_id,
            worker_id)`` with the minted ``worker:{run_id}:{uuid4().hex}``
            identity — exactly as ``admit_follower`` established it. The
            caller threads it by value into ``build_follower_processor``; it is
            the follower's only authority (ADR-030 D4; ADR-048 amendment) and
            is never constructed outside the repository.

        Raises:
            JoinRefusedError: Filesystem preflight failed, version, graph edge
                identity or plugin implementation differs, run is not RUNNING,
                config hash mismatches, or no live leader seat.
            JoinNotReadyError: The leader is live but has not finished registering the graph.
        """

        runtime_mode = configured_run_mode(config, settings)
        if runtime_mode.mode is not RunMode.LIVE:
            raise JoinRefusedError(run_id, f"{runtime_mode.mode.value} runs require a single worker")

        _window = window_seconds if window_seconds is not None else DEFAULT_RUN_LIVENESS_WINDOW_SECONDS

        # Step 0: filesystem preflight BEFORE touching the registry.
        self._join_preflight(self._db, run_id)

        # Step 1: DB already open through self._db (PRAGMA probe + epoch
        # check inherited at LandscapeDB construction — G28 uniformity).

        # Step 2: atomic admission via the slice-5 RunCoordinationRepository
        # surface.  The joiner computes its own config_hash from its settings
        # using the same stable_hash(resolve_config(settings)) recipe that
        # begin_run stored.
        joiner_config_hash = stable_hash(resolve_config(settings))
        worker_id = mint_worker_id(run_id)

        read_factory = RecorderFactory.read_only(self._db)
        run = read_factory.run_lifecycle.get_run(run_id)
        if run is not None and run.status is RunStatus.RUNNING and run.config_hash == joiner_config_hash:
            self._check_join_compatibility(read_factory, run, run_id, config, graph, settings)

        factory = RecorderFactory(self._db, payload_store=None)
        # A joiner waits for a held lock as a run does. Ctrl-C ends the command, and nobody is admitted.
        lock_waits = RunLockWaits(self._db.engine, run_id=run_id, stop=None)
        lock_waits.start()
        try:
            token = repeat_while_held(
                self._db,
                lambda: factory.run_coordination.admit_follower(
                    run_id=run_id,
                    worker_id=worker_id,
                    config_hash=joiner_config_hash,
                    rate_limit_policy=self._rate_limit_policy,
                    window_seconds=_window,
                    payload_binding=payload_binding,
                ),
                policy=RunPayloadPolicy(),
            )
        finally:
            lock_waits.end()
        try:
            current_factory = RecorderFactory.read_only(self._db)
            current_run = current_factory.run_lifecycle.get_run(run_id)
            if current_run is None:
                raise AuditIntegrityError(f"Admitted follower's run {run_id!r} is missing from the Landscape")
            self._check_join_compatibility(
                current_factory, current_run, run_id, config, graph, settings, defer_to_admission_on_dead_leader=False
            )
        except contract_errors.TIER_1_ERRORS as error:
            try:
                factory.run_coordination.depart_worker(member_token=token)
            except Exception as departure_error:
                error.add_note(f"follower {token.worker_id} departure failed: {_departure_summary(departure_error)}")
            raise
        except JoinRefusedError as refusal:
            try:
                factory.run_coordination.depart_worker(member_token=token)
            except contract_errors.TIER_1_ERRORS as departure_error:
                # Bare raise keeps any cause of its own; the refusal is its context,
                # and the note keeps it visible when that cause suppresses context.
                departure_error.add_note(f"follower {token.worker_id} departure followed join refusal: {refusal.reason}")
                raise
            except Exception as departure_error:
                refusal.departure_failure = _departure_summary(departure_error)
            raise
        except Exception as error:
            try:
                factory.run_coordination.depart_worker(member_token=token)
            except contract_errors.TIER_1_ERRORS as departure_error:
                departure_error.add_note(f"follower {token.worker_id} departure followed post-admission error: {_departure_summary(error)}")
                raise
            except Exception as departure_error:
                error.add_note(f"follower {token.worker_id} departure failed: {_departure_summary(departure_error)}")
            raise
        return token
