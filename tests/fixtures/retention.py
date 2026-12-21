"""A disposable, enrolled Landscape and payload root for public retention tests."""

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from elspeth.contracts import Determinism, NodeType, ReproducibilityGrade, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import SeatReleaseOutcome
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.discovery import PurgeProjection
from elspeth.core.payload_ledger.executor import PurgePass
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.retention.purge import PurgeManager
from tests.fixtures.landscape import make_factory
from tests.fixtures.run_payload_admission import active_run_payload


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
