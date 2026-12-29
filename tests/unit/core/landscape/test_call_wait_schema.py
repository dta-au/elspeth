"""Landscape admission and SQL invariants for separately measured limiter waits."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint, Float, create_engine
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError

from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, calls_table, metadata
from tests.fixtures.landscape import make_recorder_with_run


def test_every_bound_on_a_float_column_names_the_type_postgresql_reflects() -> None:
    """PostgreSQL stores ``>= 0`` on a float column with a cast. Without it a new store counts as outdated."""
    checked = []
    for table in metadata.tables.values():
        for column in (column for column in table.columns if isinstance(column.type, Float)):
            for constraint in table.constraints:
                if not isinstance(constraint, CheckConstraint):
                    continue
                condition = str(constraint.sqltext.compile(dialect=postgresql.dialect()))
                for bound in re.findall(rf"\b{column.name}\s*(?:<=|>=|<>|=|<|>)\s*(-?[\d.]+\S*)", condition):
                    checked.append(constraint.name)
                    assert bound.endswith("::double"), f"{constraint.name}: {condition}"
                    assert "::" not in str(constraint.sqltext.compile(dialect=sqlite.dialect()))
    assert {"calls_limiter_wait_nonnegative", "ck_secret_resolutions_latency"} <= set(checked)


@pytest.mark.parametrize("missing", ["column", "check", "policy"])
def test_current_epoch_requires_wait_evidence(tmp_path: Path, missing: str) -> None:
    url = f"sqlite:///{tmp_path / 'wait.db'}"
    LandscapeDB(url).close()
    engine = create_engine(url)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == SQLITE_SCHEMA_EPOCH
        if missing == "column":
            conn.exec_driver_sql("ALTER TABLE calls RENAME COLUMN limiter_wait_ms TO other_wait")
            expected = "calls.limiter_wait_ms"
        elif missing == "policy":
            conn.exec_driver_sql("ALTER TABLE runs RENAME COLUMN rate_limit_policy_json TO other_policy")
            expected = "runs.rate_limit_policy_json"
        else:
            ddl = conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='calls'").scalar_one()
            indexes = (
                conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE tbl_name='calls' AND type='index' AND sql IS NOT NULL")
                .scalars()
                .all()
            )
            conn.exec_driver_sql("DROP TABLE calls")
            conn.exec_driver_sql(ddl.replace("calls_limiter_wait_nonnegative", "other_check"))
            for index in indexes:
                conn.exec_driver_sql(index)
            expected = "calls.calls_limiter_wait_nonnegative"
    engine.dispose()
    with pytest.raises(SchemaCompatibilityError) as refused:
        LandscapeDB(url)
    assert expected in str(refused.value)


def test_epoch_51_cannot_be_opened_as_current(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'old.db'}"
    LandscapeDB(url).close()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA user_version = 51")
        conn.exec_driver_sql("UPDATE elspeth_schema_identity SET schema_epoch = 51")
    engine.dispose()
    with pytest.raises(SchemaCompatibilityError, match="epoch"):
        LandscapeDB(url)


def test_direct_insert_rejects_negative_wait() -> None:
    setup = make_recorder_with_run()
    operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
    statement = calls_table.insert().values(
        effect_class="reads",
        settled_at=datetime.now(UTC),
        operation_id=operation.operation_id,
        call_type="http",
        status="success",
        request_hash="a" * 64,
        created_at=datetime.now(UTC),
    )
    with setup.db.write_connection() as conn:
        conn.execute(statement.values(call_id="zero", call_index=0, limiter_wait_ms=0.0))
        conn.execute(statement.values(call_id="absent", call_index=1, limiter_wait_ms=None))
        with pytest.raises(IntegrityError, match="calls_limiter_wait_nonnegative"):
            conn.execute(statement.values(call_id="negative", call_index=2, limiter_wait_ms=-0.1))
