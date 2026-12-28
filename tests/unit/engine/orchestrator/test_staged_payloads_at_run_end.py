"""What a run leaves on disk when a plugin stored payloads that no record ever named."""

from __future__ import annotations

import re
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.enums import Determinism
from elspeth.contracts.payload_identity import PayloadAuthorityError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings, ElspethSettings, GateSettings, RetrySettings, SinkSettings, SourceSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table, runs_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.factories import wire_transforms
from tests.fixtures.payload_source import _SharedContractListSource
from tests.fixtures.plugins import CollectSink, PassTransform
from tests.fixtures.run_payload_admission import WEB_POLICY, finish_run, promoted, staged
from tests.helpers.payload_writes import owner_uses

# More than one bind page of payloads that nothing names.
ROWS = 130


class _StoresAside(PassTransform):
    """Stores one payload per row and names it nowhere, as a call that was retried or cancelled leaves one."""

    name = "stores_aside"
    determinism = Determinism.DETERMINISTIC
    fail_at: int | None = None
    retried = False
    on_error = "discard"

    def __init__(self) -> None:
        super().__init__()
        self.attempts: dict[int, int] = {}

    def process(self, row: Any, ctx: Any) -> TransformResult:
        value = row["value"]
        attempt = self.attempts[value] = self.attempts.get(value, 0) + 1
        ctx.payload_store.store(f"aside {value} attempt {attempt}".encode())
        if value == self.fail_at:
            raise RuntimeError("plugin code error")
        if self.retried and value % 3 == 0 and attempt == 1:
            raise ConnectionError("transient failure")
        return TransformResult.success(row, success_reason={"action": "passed"})


def _run(db: LandscapeDB, root: Path, *, fail_at: int | None, retried: bool) -> tuple[str, int]:
    data = [{"value": index} for index in range(ROWS)]
    source = _SharedContractListSource(data, on_success="gate_in")
    source_settings = SourceSettings(plugin="list_source", on_success="gate_in", options={})
    output, other = CollectSink(name="output"), CollectSink(name="other")
    transform = _StoresAside()
    transform.fail_at, transform.retried = fail_at, retried
    gate = GateSettings(
        name="linear_gate", input="gate_in", condition="True", on_error="discard", routes={"true": "transform_in", "false": "other"}
    )
    wired = wire_transforms([as_transform(transform)], source_connection="transform_in", final_sink="output")
    sinks = {"output": as_sink(output), "other": as_sink(other)}
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[as_transform(transform)], sinks=sinks, gates=[gate])
    graph = ExecutionGraph.from_plugin_instances(
        sources=config.sources, source_settings_map={"primary": source_settings}, transforms=wired, sinks=config.sinks, gates=[gate]
    )
    sink_settings = SinkSettings(plugin="collect", on_write_failure="discard", options={})
    checkpoint = CheckpointSettings(enabled=True, frequency="every_row")
    settings = ElspethSettings(
        sources={"primary": source_settings},
        sinks={"output": sink_settings, "other": sink_settings},
        gates=[gate],
        checkpoint=checkpoint,
        retry=RetrySettings(max_attempts=3, initial_delay_seconds=0.01, max_delay_seconds=0.1, exponential_base=2.0),
    )
    orchestrator = Orchestrator(
        db,
        checkpoint_manager=CheckpointManager(db),
        checkpoint_config=RuntimeCheckpointConfig.from_settings(settings.checkpoint),
        clock=MockClock(start=time.time()),
    )
    try:
        result = orchestrator.run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(root / "payloads"))
    except RuntimeError as exc:
        return str(exc), sum(transform.attempts.values())
    return result.status.value, sum(transform.attempts.values())


def _assert_no_file_without_a_row(db: LandscapeDB, root: Path, kind: str) -> None:
    fail_at = ROWS - 10 if kind == "failed" else None
    outcome, stored = _run(db, root, fail_at=fail_at, retried=kind == "retried")
    with db.read_only_connection() as conn:
        run = conn.execute(select(runs_table.c.run_id)).scalar_one()
        u = payload_uses_table.c
        rows = set(conn.scalars(select(u.digest).where(u.owner_kind == "RUN", u.owner_id == run, u.purpose == "CONTENT")))
    assert outcome == ("plugin code error" if kind == "failed" else "completed")
    # Every third row is attempted twice in the retried kind, and each attempt stores a payload of its own.
    assert stored == {"completed": ROWS, "failed": ROWS - 9, "retried": ROWS + len(range(0, ROWS, 3))}[kind]
    files = {path.name for path in (root / "payloads").rglob("*") if path.is_file() and re.fullmatch(r"[0-9a-f]{64}", path.name)}
    assert len(files) >= stored
    assert files == rows
    expected = {
        sha256(f"aside {i} attempt {n}".encode()).hexdigest()
        for i in range(ROWS if fail_at is None else fail_at + 1)
        for n in ([1, 2] if kind == "retried" and i % 3 == 0 else [1])
    }
    assert expected <= rows and len(expected) == stored


def test_orderly_end_registers_local_supply_only_under_live_authority(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        stage = staged(db, tmp_path, policy=WEB_POLICY)
        store = stage.activate(token=promoted(stage))
        body = b"deferred"
        key = sha256(body).hexdigest()
        store.verify([key], content={key: body})
        with pytest.raises(PayloadNotFoundError):
            store.read_registered(key, declared=False)
        assert not owner_uses(db, "RUN", store.run_id)
        assert store.settle_staged() == (1, 0)
        assert store.settle_staged() == (0, 0)
        assert store.retrieve(key) == body
        other = sha256(b"orphan").hexdigest()
        store.verify([other], content={other: b"orphan"})
        finish_run(store)
        with pytest.raises(PayloadAuthorityError):
            store.settle_staged()
        assert owner_uses(db, "RUN", store.run_id) == {
            (store.binding.namespace, "RUN", store.run_id, purpose, "", key) for purpose in ("CONTENT", "SUPPLIED")
        }


@pytest.mark.parametrize("kind", ["completed", "failed", "retried"])
def test_every_payload_file_has_a_digest_row_when_the_run_has_ended(tmp_path: Path, kind: str) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        _assert_no_file_without_a_row(db, tmp_path, kind)


@pytest.mark.testcontainer
@pytest.mark.parametrize("kind", ["completed", "failed", "retried"])
def test_every_payload_file_has_a_digest_row_when_the_run_has_ended_on_postgres(tmp_path: Path, kind: str) -> None:
    from tests.helpers.postgres_target import postgres_test_target

    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            _assert_no_file_without_a_row(db, tmp_path, kind)
        finally:
            db.close()
