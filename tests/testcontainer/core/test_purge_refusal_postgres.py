"""PostgreSQL proof: ``elspeth purge`` refuses and leaves a PostgreSQL audit store unchanged.

Payload purge is not available in this release. The scenario in
``tests/unit/cli/test_purge_command.py`` runs here unchanged against a real
PostgreSQL Landscape named by ``settings.yaml``: an expired run whose payload a
purge would delete is seeded, the command must exit non-zero, and every audit
table row and every payload file must be as it was.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.cli.test_purge_command import PURGE_ARGUMENT_SETS, assert_purge_refuses_and_changes_nothing

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.mark.parametrize("purge_args", list(PURGE_ARGUMENT_SETS.values()), ids=list(PURGE_ARGUMENT_SETS))
def test_purge_refuses_and_leaves_a_postgres_store_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_url: str, purge_args: tuple[str, ...]
) -> None:
    assert_purge_refuses_and_changes_nothing(tmp_path, monkeypatch, db_url=postgres_url, purge_args=purge_args)
