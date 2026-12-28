"""A refusal preserves all records. Only actual file loss changes availability."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import RunStatus
from elspeth.contracts.row_data import RowDataState
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import PassTransform
from tests.fixtures.public_purge import _database_rows, assert_refused, tree_listing
from tests.fixtures.retention import RetentionLandscape, enrolled_landscape


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _run_pipeline(deployment: RetentionLandscape, source_data: list[dict[str, Any]]) -> str:
    """Run a linear pipeline with a passthrough transform."""
    source, tx_list, sinks, graph = build_linear_pipeline(source_data, transforms=[PassTransform()])
    sink = sinks["default"]

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(t) for t in tx_list],
        sinks={"default": as_sink(sink)},
    )

    orchestrator = Orchestrator(deployment.db)
    result = orchestrator.run(config, graph=graph, payload_store=deployment.store)
    assert result.status == RunStatus.COMPLETED
    return result.run_id


def _refuse(deployment: RetentionLandscape) -> None:
    before = _database_rows(deployment.db)
    files = tree_listing(deployment.store.base_path)
    for command in ("purge", "reconcile-payloads"):
        assert_refused(["--managed", command, "--yes"])
        assert tree_listing(deployment.store.base_path) == files
        assert _database_rows(deployment.db) == before


def test_hashes_and_shared_rows_survive_refusal(deployment: RetentionLandscape) -> None:
    data = [{"id": f"row_{i}", "value": i * 100} for i in range(5)]
    first = _run_pipeline(deployment, data)
    recent = _run_pipeline(deployment, data[2:])
    factory = RecorderFactory(deployment.db, payload_store=deployment.store)
    rows = factory.query.get_rows(first)
    shared = factory.query.get_rows(recent)
    assert len(rows) == 5 and len(shared) == 3
    assert [row.source_data_ref for row in shared] == [row.source_data_ref for row in rows[2:]]
    _refuse(deployment)
    for row, value in zip([*rows, *shared], [*data, *data[2:]], strict=True):
        assert row.source_data_hash == row.source_data_ref == stable_hash(value)
        result = factory.query.get_row_data(row.row_id)
        assert result.state == RowDataState.AVAILABLE and result.data == value
    for row in rows[:2]:
        assert row.source_data_ref is not None
        deployment.damage_file(row.source_data_ref)
        assert factory.query.get_row_data(row.row_id).state == RowDataState.MISSING
    for row in [*rows[2:], *shared]:
        assert factory.query.get_row_data(row.row_id).state == RowDataState.AVAILABLE
    assert [r.source_data_hash for r in factory.query.get_rows(first)] == [stable_hash(value) for value in data]


def test_explain_preserves_history_when_files_go_missing(deployment: RetentionLandscape) -> None:
    data = [{"id": f"trace_{i}", "value": i} for i in range(3)]
    run_id = _run_pipeline(deployment, data)
    store = DiagnosticPayloadStore(deployment.db, deployment.store.base_path, run_id=run_id)
    factory = RecorderFactory(deployment.db, payload_store=store)
    _refuse(deployment)
    for row, value in zip(factory.query.get_rows(run_id), data, strict=True):
        before = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
        assert before is not None and before.source_row.payload_available
        assert before.source_row.source_data == value
        assert row.source_data_ref is not None
        deployment.damage_file(row.source_data_ref)
        result = factory.query.get_row_data(row.row_id)
        assert result.state == RowDataState.MISSING and result.data is None
        after = explain(factory.query, factory.data_flow, run_id=run_id, row_id=row.row_id)
        assert after is not None and not after.source_row.payload_available
        assert after.source_row.source_data is None
        assert after.node_states == before.node_states and after.node_states
        assert after.source_row.source_data_hash == stable_hash(value)
