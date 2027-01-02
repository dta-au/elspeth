"""A run that reads the stored copy of its source after a restart ends as the run without a restart does.

The copy holds the rows and how the source ended. If the source was not read to
its end, the resumed run says so too, with the same reason.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select, update

from elspeth.contracts import Determinism, PipelineRow, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.canonical import stable_hash
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table, run_sources_table, validation_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.quarantine_router import QuarantineRouter
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.landscape import recorded_error_ordinals
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink, PassTransform

_NAMES = ["Alpha", "Beta", "Gamma", "Delta"]


def _utf16_with_a_stray_byte() -> bytes:
    good = "".join(f'{{"query":"{name}"}}\n' for name in _NAMES).encode("utf-16-le")
    return good + b"Z" + '{"query":"Lost"}\n{"query":"Lost too"}\n'.encode("utf-16-le")


_FILES: dict[str, tuple[type[CSVSource] | type[JSONSource], bytes, dict[str, Any], str]] = {
    "csv": (CSVSource, b'query\nAlpha\nBeta\nGamma\nDelta\n"Lost\nLost too\n', {}, "starts at line 6 is never closed"),
    "jsonl": (JSONSource, _utf16_with_a_stray_byte(), {"format": "jsonl", "encoding": "utf-16-le"}, "from line 5 on"),
}


class _StopAfterTwo(PassTransform):
    determinism = Determinism.DETERMINISTIC

    def __init__(self, stop: threading.Event) -> None:
        super().__init__()
        self._stop = stop
        self._seen = 0

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self._seen += 1
        if self._seen == 2:
            self._stop.set()
        return super().process(row, ctx)


class _Pipeline:
    def __init__(self, root: Path, file_format: str, on_validation_failure: str, db: LandscapeDB | None = None) -> None:
        root.mkdir()
        self.source_type, content, options, self.named = _FILES[file_format]
        self.path = root / f"in.{file_format}"
        self.path.write_bytes(content)
        self.options = {
            "path": str(self.path),
            "schema": {"mode": "observed"},
            "on_validation_failure": on_validation_failure,
            "snapshot_for_resume": True,
            **options,
        }
        self.sinks = {"output": CollectSink("output"), "quarantine": CollectSink("quarantine")}
        if on_validation_failure == "discard":
            del self.sinks["quarantine"]
        self.db = LandscapeDB(f"sqlite:///{root / 'audit.db'}") if db is None else db
        self.payloads = FilesystemPayloadStore(root / "payloads")
        self.checkpoints = CheckpointManager(self.db)
        settings = CheckpointSettings(enabled=True, frequency="every_row")
        self.orchestrator = Orchestrator(
            db=self.db, checkpoint_manager=self.checkpoints, checkpoint_config=RuntimeCheckpointConfig.from_settings(settings)
        )

    def config(self, transform: PassTransform) -> PipelineConfig:
        return PipelineConfig(
            sources={"primary": as_source(self.source_type(self.options))},
            transforms=[as_transform(transform)],
            sinks={name: as_sink(sink) for name, sink in self.sinks.items()},
            # A spawned process has no conftest to fill in the mode of a test output, nor the catalog below.
            sink_effect_modes=dict.fromkeys(self.sinks, "write"),
        )

    def run(self, stop: threading.Event | None = None) -> Any:
        config = self.config(PassTransform() if stop is None else _StopAfterTwo(stop))
        return self.orchestrator.run(
            config,
            graph=build_production_graph(config),
            payload_store=self.payloads,
            shutdown_event=stop,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )

    def interrupt(self) -> str:
        with pytest.raises(GracefulShutdownError) as interrupted:
            self.run(threading.Event())
        assert self.lifecycle() == "cut_short"
        self.path.unlink()
        return interrupted.value.run_id

    def resume(self, run_id: str) -> Any:
        config = self.config(PassTransform())
        graph = build_production_graph(config)
        resume_point = RecoveryManager(self.db, self.checkpoints).get_resume_point(run_id, graph)
        assert resume_point is not None
        return self.orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=self.payloads)

    def lifecycle(self) -> str:
        with self.db.engine.connect() as conn:
            return str(conn.execute(select(run_sources_table.c.lifecycle_state)).scalar_one())


def check_declared_column_resume(tmp_path: Path, db: LandscapeDB) -> None:
    pipeline = _Pipeline(tmp_path / "run", "csv", "discard", db)
    pipeline.path.write_bytes(b'2024\n1\n2\n3\n4\n"unfinished\n')
    pipeline.options["schema"] = {"mode": "fixed", "fields": ["_2024: int"]}
    run_id = pipeline.interrupt()
    result = pipeline.resume(run_id)
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    expected = [{"_2024": value} for value in range(1, 5)]
    assert pipeline.sinks["output"].results == expected
    with db.engine.connect() as connection:
        hashes = connection.execute(select(rows_table.c.source_data_hash).order_by(rows_table.c.ingest_sequence)).scalars().all()
    assert hashes == [stable_hash(row) for row in expected]


def test_declared_column_resume(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        check_declared_column_resume(tmp_path, db)


@pytest.mark.parametrize("file_format", ["csv", "jsonl"])
@pytest.mark.parametrize("on_validation_failure", ["discard", "quarantine"])
def test_a_restarted_run_ends_with_the_same_status_and_sentence(tmp_path: Path, file_format: str, on_validation_failure: str) -> None:
    whole = _Pipeline(tmp_path / "whole", file_format, on_validation_failure)
    restarted = _Pipeline(tmp_path / "restarted", file_format, on_validation_failure)

    expected = whole.run()
    result = restarted.resume(restarted.interrupt())

    (cut,) = result.sources_cut_short
    assert isinstance(cut, SourceCutShort)
    assert cut.source_name == "primary"
    assert restarted.named in cut.reason
    assert result.sources_cut_short == expected.sources_cut_short
    assert result.status is expected.status is RunStatus.COMPLETED_WITH_FAILURES
    assert restarted.lifecycle() == whole.lifecycle() == "cut_short"
    assert [row["query"] for row in restarted.sinks["output"].results] == _NAMES
    if on_validation_failure == "quarantine":
        assert len(restarted.sinks["quarantine"].results) == len(whole.sinks["quarantine"].results) == 1


@pytest.mark.parametrize("copied", [True, False], ids=["stored copy", "read directly"])
@pytest.mark.parametrize("file_format", ["csv", "jsonl"])
def test_a_stop_during_the_last_refused_row_does_not_lose_the_end(tmp_path: Path, file_format: str, copied: bool) -> None:
    """The refusal says that no more rows come. A source without an end could not be resumed."""
    pipeline = _Pipeline(tmp_path / "run", file_format, "quarantine")
    pipeline.options["snapshot_for_resume"] = copied
    stop = threading.Event()
    route = QuarantineRouter.route

    def route_then_stop(*args: Any, **kwargs: Any) -> Any:
        routed = route(*args, **kwargs)
        stop.set()
        return routed

    config = pipeline.config(PassTransform())
    with patch.object(QuarantineRouter, "route", route_then_stop):
        result = pipeline.orchestrator.run(
            config, graph=build_production_graph(config), payload_store=pipeline.payloads, shutdown_event=stop
        )

    assert stop.is_set()
    assert pipeline.lifecycle() == "cut_short"
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert pipeline.named in result.sources_cut_short[0].reason
    assert [row["query"] for row in pipeline.sinks["output"].results] == _NAMES
    assert len(pipeline.sinks["quarantine"].results) == 1


@pytest.mark.parametrize("damage", ["read to its end", "another refusal", "different reading"])
def test_a_stored_state_that_disagrees_with_the_copy_is_refused(tmp_path: Path, damage: str) -> None:
    """The copy says that the rest was not read, and which refusal says why; a store that says otherwise is damaged."""
    pipeline = _Pipeline(tmp_path / "run", "csv", "discard")
    run_id = pipeline.interrupt()
    with pipeline.db.engine.begin() as conn:
        if damage == "different reading":
            conn.execute(update(rows_table).values(source_read_ordinal=rows_table.c.source_read_ordinal + 1))
        elif damage == "read to its end":
            conn.execute(update(run_sources_table).values(lifecycle_state="exhausted", cut_short_error_id=None))
        else:
            refusal = conn.execute(select(validation_errors_table)).mappings().one()
            conn.execute(
                insert(validation_errors_table).values(
                    dict(refusal) | {"error_id": "verr_other", "source_error_ordinal": recorded_error_ordinals()[1]}
                )
            )
            conn.execute(update(run_sources_table).values(cut_short_error_id="verr_other"))

    with pytest.raises(AuditIntegrityError, match="primary"):
        pipeline.resume(run_id)
    assert len(pipeline.sinks["output"].results) == 2
