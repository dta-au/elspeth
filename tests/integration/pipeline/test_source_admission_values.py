"""Source admission must isolate bad values before strict row hashing."""

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import rows_table, validation_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.plugins.sources.dataverse import DataverseSource
from elspeth.plugins.sources.json_source import JSONSource
from elspeth.plugins.sources.llm.source import LLMSource
from elspeth.plugins.sources.text_source import TextSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.factories import make_source_context
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_quarantine_unstorable_value import _quarantine_reasons
from tests.integration.plugins.test_dataverse_statistics import _page

_LIMIT = 2**53 - 1
_DATAVERSE = {"environment_url": "https://test.crm.dynamics.com", "auth": {"method": "managed_identity"}, "entity": "contact"}


@pytest.mark.parametrize("reader", ["jsonl", "snapshot", "dataverse"])
def test_distinct_source_failures_survive_identical_quarantine_payloads(tmp_path: Path, landscape_db: LandscapeDB, reader: str) -> None:
    # Both bad numbers become null at the same path. The row and the recorded
    # rejection must still identify which original value was refused where.
    numbers = [_LIMIT, _LIMIT + 1, -_LIMIT - 1, -_LIMIT]
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    rows: list[dict[str, object]] = [{"details": [{"n": n}]} for n in numbers]
    options = {"on_validation_failure": "bad", "schema": {"mode": "observed"}}
    source: DataverseSource | JSONSource
    if reader == "dataverse":
        source = DataverseSource({**options, **_DATAVERSE})
    else:
        path = tmp_path / "rows.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        source = JSONSource({**options, "path": str(path), "format": "jsonl", "snapshot_for_resume": reader == "snapshot"})
    source.on_success = "good"
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    with ExitStack() as stack:
        if reader == "dataverse":
            stack.enter_context(patch("azure.identity.ManagedIdentityCredential", autospec=True))
            client = stack.enter_context(patch("elspeth.plugins.sources.dataverse.DataverseClient", autospec=True))
            client.return_value.get_page.return_value = _page([{"LogicalName": "contact", "EntitySetName": "contacts"}])
            client.return_value.paginate_odata.return_value = iter([_page(rows)])
        run = Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)

    assert run.status is RunStatus.COMPLETED_WITH_FAILURES
    assert run.rows_quarantined == 2
    assert good.results == [rows[0], rows[3]]
    assert bad.results == [{"details": [{"n": None}]}] * 2
    with landscape_db.connection() as conn:
        stored = conn.execute(
            select(rows_table, validation_errors_table.c.error_id, validation_errors_table.c.row_hash, validation_errors_table.c.error)
            .outerjoin(validation_errors_table, rows_table.c.row_id == validation_errors_table.c.row_id)
            .where(rows_table.c.run_id == run.run_id)
            .order_by(rows_table.c.source_row_index)
        ).all()
        decisions = _quarantine_reasons(conn, payload_store)
    assert [row.source_row_index for row in stored] == [0, 1, 2, 3]
    for index in (0, 3):
        assert stored[index].error_id is None
        assert stored[index].source_data_hash == stable_hash(rows[index])
    assert stored[1].row_id != stored[2].row_id
    assert stored[1].error_id != stored[2].error_id
    assert stored[1].row_hash != stored[2].row_hash
    assert stored[1].source_data_ref == stored[2].source_data_ref
    assert json.loads(payload_store.retrieve(stored[1].source_data_ref)) == bad.results[0]
    assert [i for i, _ in decisions] == [1, 2]
    for index, decision in decisions:
        assert "[non_canonical_number]" in stored[index].error
        assert str(numbers[index]) not in stored[index].error
        assert decision["substitutions"] == [{"path": "/details/0/n", "type": "builtins.int", "repr": str(numbers[index])}]


@pytest.mark.parametrize("reader", ["csv", "text"])
def test_source_quarantines_after_coercion_but_keeps_original_text(tmp_path: Path, landscape_db: LandscapeDB, reader: str) -> None:
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    path = tmp_path / f"rows.{reader}"
    values = f"{_LIMIT}\n{_LIMIT + 1}\n0\n"
    path.write_text("n\n" + values if reader == "csv" else values)
    options = {"path": str(path), "schema": {"mode": "fixed", "fields": ["n: int"]}, "on_validation_failure": "bad"}
    source = CSVSource(options) if reader == "csv" else TextSource({**options, "column": "n"})
    good, bad = CollectSink("good"), CollectSink("bad")
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"good": as_sink(good), "bad": as_sink(bad)})
    run = Orchestrator(landscape_db).run(config, graph=build_production_graph(config), payload_store=payload_store)
    assert run.status is RunStatus.COMPLETED_WITH_FAILURES
    assert good.results == [{"n": _LIMIT}, {"n": 0}]
    assert bad.results == [{"n": str(_LIMIT + 1)}]


def test_registered_source_admission_values(tmp_path: Path) -> None:
    """Exercise each constructed source's row schema without invoking its transport."""
    manager = get_shared_plugin_manager()
    readers = {
        "csv": {"path": str(tmp_path / "rows.csv")},
        "json": {"path": str(tmp_path / "rows.jsonl"), "format": "jsonl"},
        "text": {"path": str(tmp_path / "rows.txt"), "column": "value"},
        "dataverse": _DATAVERSE,
        "aws_s3": {"bucket": "input-bucket", "key": "incoming/data.csv"},
        "azure_blob": {
            "use_managed_identity": True,
            "account_url": "https://fakestorage.blob.core.windows.net",
            "container": "test-container",
            "blob_path": "data/input.csv",
        },
        "power_automate": {
            "auth": {"method": "managed_identity", "client_id": "approved-principal"},
            "trigger_url": "https://flows.example.org/read?api-version=1",
            "allowed_origin": "https://flows.example.org",
        },
        "llm": LLMSource.probe_config(),
    }
    assert {cls.name for cls in manager.get_sources()} == {*readers, "blob_rows", "null"}
    config = {"schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    for name, options in readers.items():
        source = manager.get_source_by_name(name)({**config, **options})
        schema = source.output_schema
        assert schema.model_validate({"value": _LIMIT}).to_row() == {"value": _LIMIT}, name
        for value, code in [(_LIMIT + 1, "non_canonical_number"), (float("nan"), "non_canonical_number"), ("\ud800", "string_unicode")]:
            with pytest.raises(ValidationError) as caught:
                schema.model_validate({"value": value})
            assert [error["type"] for error in caught.value.errors()] == [code], name

    # Custody values arrive through configuration. The resume placeholder never ingests.
    blob_rows = manager.get_source_by_name("blob_rows")
    entry = {
        "blob_id": "00000001-1111-1111-1111-111111111111",
        "payload_ref": "a" * 64,
        "mime_type": "image/png",
        "size_bytes": 1,
        "filename": "page.png",
    }
    blob_rows({**config, "blobs": [entry]})
    for field, invalid in [("size_bytes", _LIMIT + 1), ("size_bytes", float("nan")), ("filename", "page\ud800.png")]:
        with pytest.raises(PluginConfigError, match=field):
            blob_rows({**config, "blobs": [{**entry, field: invalid}]})
    empty = manager.get_source_by_name("null")({})
    assert list(empty.load(make_source_context(plugin_name="null"))) == []
