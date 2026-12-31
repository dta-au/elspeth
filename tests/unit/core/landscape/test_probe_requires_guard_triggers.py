"""SQLite Landscape schema classifications for required and unrelated triggers."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from elspeth.core.landscape.database import LandscapeDB, LandscapeSchemaShape, probe_schema_shape
from elspeth.web.schema_probe import SchemaState, probe_landscape_schema


@pytest.fixture
def landscape(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}") as db:
        yield db


@pytest.fixture(params=["trg_run_prompt_inputs_no_update", "trg_audit_export_chunk_immutable"])
def landscape_without_guard(landscape: LandscapeDB, request: pytest.FixtureRequest) -> LandscapeDB:
    assert probe_schema_shape(landscape.engine) is LandscapeSchemaShape.MATCHES
    assert probe_landscape_schema(landscape.engine) is SchemaState.CURRENT
    with landscape.write_connection() as conn:
        conn.exec_driver_sql(f"DROP TRIGGER {request.param}")
    return landscape


def test_shape_is_divergent_without_required_trigger(landscape_without_guard: LandscapeDB) -> None:
    assert probe_schema_shape(landscape_without_guard.engine) is LandscapeSchemaShape.DIVERGENT


def test_web_schema_is_stale_without_required_trigger(landscape_without_guard: LandscapeDB) -> None:
    assert probe_landscape_schema(landscape_without_guard.engine) is SchemaState.STALE


def test_unrelated_trigger_does_not_change_schema_classification(landscape: LandscapeDB) -> None:
    with landscape.write_connection() as conn:
        conn.exec_driver_sql("CREATE TRIGGER trg_test_observer AFTER INSERT ON run_prompt_inputs BEGIN SELECT 1; END")
    assert probe_schema_shape(landscape.engine) is LandscapeSchemaShape.MATCHES
    assert probe_landscape_schema(landscape.engine) is SchemaState.CURRENT

    with landscape.write_connection() as conn:
        conn.exec_driver_sql("DROP TRIGGER trg_test_observer")
    assert probe_schema_shape(landscape.engine) is LandscapeSchemaShape.MATCHES
    assert probe_landscape_schema(landscape.engine) is SchemaState.CURRENT
