"""Integration regressions for row payload corruption at query boundaries."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from tests.fixtures.retention import enrolled_landscape

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore


def test_corrupted_row_payload_raises_with_row_and_ref_context(tmp_path: Path) -> None:
    """Real payload-store corruption must crash both row-data read surfaces."""
    with enrolled_landscape(tmp_path) as deployment:
        run = deployment.start("run")
        run_id = run.leader.run_id
        data = {"field": "value", "number": 42}
        source_data_ref = run.row(0, data)
        run.finish()
        root = deployment.store.base_path
        reader = DiagnosticPayloadStore(deployment.db, root, run_id=run_id)
        factory = RecorderFactory.read_only(deployment.db, payload_store=reader)
        (row,) = factory.query.get_rows(run_id)
        row_id = row.row_id
        assert row.source_data_ref == source_data_ref
        assert factory.query.get_row_data(row_id).data == data
        lineage = factory.query.explain_row(run_id, row_id)
        assert lineage is not None and lineage.source_data == data
        payload_path = root / source_data_ref[:2] / source_data_ref
        payload_path.write_bytes(b"tampered payload bytes")

        read_paths: dict[str, Callable[[], object]] = {
            "get_row_data": lambda: factory.query.get_row_data(row_id),
            "explain_row": lambda: factory.query.explain_row(run_id, row_id),
        }

        for read_path, read in read_paths.items():
            with pytest.raises(AuditIntegrityError) as exc_info:
                read()

            message = str(exc_info.value)
            assert "Payload integrity check failed" in message, read_path
            assert f"row {row_id}" in message, read_path
            assert f"ref={source_data_ref}" in message, read_path
