"""A disposable, enrolled Landscape and payload root for ledger retirement tests."""

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event

from elspeth.contracts import Determinism, NodeType, ReproducibilityGrade, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import SeatReleaseOutcome
from elspeth.core.landscape.schema import runs_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import effects
from elspeth.core.payload_ledger.activation import ActivationTarget, ActiveDeployment
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.discovery import PurgeCursor, PurgeProjection, preview_purge
from elspeth.core.payload_ledger.executor import PurgePass, PurgePolicy, PurgeQualification, execute_purge_pass
from elspeth.core.payload_ledger.provisioning import provision_payload_root, require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.supervision import LocalSupervisor
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import make_factory
from tests.fixtures.run_payload_admission import active_run_payload

# Exercise the ledger directly on disposable test deployments while its schema is still present.
_LOCAL = RunPayloadPolicy.for_storage(shared=False)
# Provisional until measured. A purge batch announces itself with a preference
# ticket that lasts preference_seconds, so its budget stays inside that time
# and does not follow the longer budget of a payload acquisition.
_BATCH_SECONDS = _LOCAL.limits.preference_seconds
_POLICY = PurgePolicy(
    arbitration=_LOCAL.limits,
    page_size=100,
    max_pages=80,
    batch_seconds=_BATCH_SECONDS,
    disposition_seconds=_BATCH_SECONDS,
    disposition_attempts=3,
)


class PurgeManager:
    """One already opened deployment. Keep the operator launch lease through DB close."""

    def __init__(self, db: LandscapeDB, payload_store: FilesystemPayloadStore) -> None:
        if not isinstance(db, LandscapeDB) or not isinstance(payload_store, FilesystemPayloadStore):
            raise PayloadBindingError("Expected a Landscape and a local filesystem store")
        self._db = db
        self._root = payload_store.base_path

    def _admit(self, active: ActiveDeployment, retention_days: int) -> tuple[PayloadBinding, datetime]:
        if not isinstance(active, ActiveDeployment) or type(retention_days) is not int or retention_days < 1:
            raise PayloadBindingError("Expected an enrolled deployment and a positive retention period in whole days")
        require_no_active_transaction(self._db.engine)
        active.require_payload_root(self._root)
        active.require_open_database(self._db)
        binding = require_ready_payload_root(self._db, self._root)
        active.require_binding(binding)
        with self._db.read_only_connection() as conn:
            now = read_landscape_decision_time(conn)
        try:
            cutoff = now - timedelta(days=retention_days)
        except OverflowError as exc:
            raise PayloadLedgerError("Retention period is outside the supported calendar") from exc
        return binding, cutoff

    def preview(self, *, active: ActiveDeployment, retention_days: int) -> PurgeProjection:
        """Keep target.launch(inspect_only=True) open through the inspection DB close."""
        if type(active) is not ActiveDeployment:
            raise PayloadBindingError("Expected an enrolled deployment for inspection")
        active.require_inspection()
        binding, cutoff = self._admit(active, retention_days)
        return preview_purge(self._db, binding, cutoff=cutoff, cursor=PurgeCursor(), limit=_POLICY.page_size)

    def purge_payloads(
        self,
        *,
        target: ActivationTarget,
        retention_days: int,
        actor_id: str,
        stop: Event | None = None,
        supervisor: LocalSupervisor | None = None,
    ) -> PurgePass:
        """Retire from one fixed DB cutoff. Only confirmed receipts count toward completion."""
        if type(actor_id) is not str or not 1 <= len(actor_id) <= 128 or "\x00" in actor_id:
            raise PayloadLedgerError("Expected a purge actor")
        if not isinstance(target, ActivationTarget):
            raise PayloadBindingError("Expected an enrolled deployment")
        with target.launch() as active:
            binding, cutoff = self._admit(active, retention_days)
            activation_id = active.activation_id
            mount = effects.observe_mount(binding)
            if supervisor is not None and (
                type(supervisor) is not LocalSupervisor or not supervisor.matches(binding=binding, activation_id=activation_id, mount=mount)
            ):
                raise PayloadBindingError("The supervisor does not match this activated store")
            qualification = PurgeQualification(
                db=self._db,
                binding=binding,
                storage=effects.StorageProfile.LOCAL,
                mount=mount,
                activation_id=activation_id,
                supervisor=supervisor,
            )
            return execute_purge_pass(
                self._db, binding, cutoff=cutoff, actor_id=actor_id, policy=_POLICY, qualification=qualification, max_batches=10, stop=stop
            )


@dataclass(frozen=True, slots=True)
class RetentionRun:
    store: RunPayloadStore
    factory: RecorderFactory
    leader: CoordinationToken

    def row(self, index: int, data: Mapping[str, object]) -> str:
        """Publish a source row and give its token a terminal outcome."""
        row, token = self.factory.data_flow.create_row_with_token(
            "source", index, data, source_row_index=index, ingest_sequence=index, coordination_token=self.leader
        )
        self.factory.data_flow.record_token_outcome_leader(
            TokenRef(token_id=token.token_id, run_id=self.leader.run_id),
            TerminalOutcome.SUCCESS,
            TerminalPath.FILTER_DROPPED,
            coordination_token=self.leader,
        )
        assert row.source_data_ref is not None
        return row.source_data_ref

    def finish(
        self,
        status: RunStatus = RunStatus.COMPLETED,
        *,
        grade: ReproducibilityGrade | None = ReproducibilityGrade.FULL_REPRODUCIBLE,
    ) -> None:
        self.factory.run_lifecycle.complete_run(status, coordination_token=self.leader, reproducibility_grade=grade)
        assert self.factory.run_coordination.release_seat(token=self.leader) is SeatReleaseOutcome.RELEASED


@dataclass(frozen=True, slots=True)
class RetentionLandscape:
    db: LandscapeDB
    store: FilesystemPayloadStore
    target: ActivationTarget
    clients: ExitStack

    def start(
        self, run_id: str, *, determinism: Determinism = Determinism.DETERMINISTIC, graph: ExecutionGraph | None = None
    ) -> RetentionRun:
        if graph is None:
            graph = ExecutionGraph()
            graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="loader")
        store = active_run_payload(self.db, self.store.base_path, run_id, dependencies=PayloadDependencyPlan.from_graph(graph))
        leader = store.authority.token
        assert leader is not None
        factory = make_factory(self.db, payload_store=store)
        factory.data_flow.register_node(
            plugin_name="loader",
            node_type=NodeType.SOURCE,
            plugin_version="1",
            config={},
            node_id="source",
            determinism=determinism,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=leader,
        )
        return RetentionRun(store, factory, leader)

    def preview(self, days: int) -> PurgeProjection:
        # End the simulated service, including pooled connections. Keep the
        # engine object so existing test writers can reconnect after restart.
        self.db.engine.dispose()
        self.clients.close()
        try:
            with (
                self.target.launch(inspect_only=True) as active,
                LandscapeDB.from_url(self.db.connection_string, read_only=True, create_tables=False) as inspection,
            ):
                return PurgeManager(inspection, self.store).preview(active=active, retention_days=days)
        finally:
            self.clients.enter_context(self.target.launch())

    def purge(self, days: int) -> PurgePass:
        return PurgeManager(self.db, self.store).purge_payloads(target=self.target, retention_days=days, actor_id="retention-test")

    def age(self, run_id: str, elapsed: timedelta) -> None:
        """Backdate only a completed fixture. Purge itself always uses the database clock."""
        with self.db.write_connection() as conn:
            completed = read_landscape_decision_time(conn) - elapsed
            result = conn.execute(
                runs_table.update()
                .where(runs_table.c.run_id == run_id, runs_table.c.completed_at.is_not(None))
                .values(started_at=completed - timedelta(seconds=1), completed_at=completed)
            )
            assert result.rowcount == 1


@contextmanager
def enrolled_landscape(directory: Path) -> Iterator[RetentionLandscape]:
    url = f"sqlite:///{directory / 'audit.db'}"
    root = directory / "payloads"
    control = directory / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "retention-test", 1)
    with target.provision(url, root, fresh_only=True) as cold, LandscapeDB.from_url(url) as db:
        parent = provision_payload_root(db, root)
        cold.bind(parent)
    with ExitStack() as clients:
        clients.enter_context(target.launch())
        with LandscapeDB.from_url(url, create_tables=False) as db:
            yield RetentionLandscape(db, FilesystemPayloadStore.open_existing(parent), target, clients)
