"""A disposable, enrolled Landscape and payload root for restore and file tests."""

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from elspeth.contracts import Determinism, NodeType, ReproducibilityGrade, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import SeatReleaseOutcome
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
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

    def damage_file(self, digest: str, *, replacement: bytes | None = None) -> Path:
        """Remove or alter only a known file in this disposable deployment."""
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        path = self.store.base_path / digest[:2] / digest
        assert sha256(path.read_bytes()).hexdigest() == digest
        if replacement is None:
            path.unlink()
        else:
            path.write_bytes(replacement)
        return path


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
