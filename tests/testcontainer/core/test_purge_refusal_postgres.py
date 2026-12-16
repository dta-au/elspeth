"""PostgreSQL proof: payload purge refuses at both entries and leaves a PostgreSQL audit store unchanged.

Payload purge is not available in this release. The scenarios in
``tests/unit/cli/test_purge_command.py`` run here unchanged against a real
PostgreSQL Landscape. Each seeds an expired run whose payload a purge would
delete, then:

* CLI entry: ``elspeth purge`` reaches PostgreSQL only through the
  ``landscape.url`` in ``settings.yaml`` (``--database`` always builds an SQLite
  URL), so the CLI scenario names the store in ``settings.yaml``. The command
  must exit non-zero.
* Library entry: ``PurgeManager.purge_payloads`` on a PostgreSQL
  ``LandscapeDB`` must raise ``PurgeUnavailableError`` before any store read.

Either way, every audit table row and every payload file must be as it was.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.cli.test_purge_command import (
    PURGE_ARGUMENT_SETS,
    assert_library_purge_refuses_and_changes_nothing,
    assert_purge_refuses_and_changes_nothing,
)

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as postgres_url:
        yield postgres_url


@pytest.mark.parametrize("purge_args", list(PURGE_ARGUMENT_SETS.values()), ids=list(PURGE_ARGUMENT_SETS))
def test_cli_purge_named_by_settings_refuses_and_leaves_a_postgres_store_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, postgres_url: str, purge_args: tuple[str, ...]
) -> None:
    assert_purge_refuses_and_changes_nothing(tmp_path, monkeypatch, db_url=postgres_url, purge_args=purge_args)


def test_library_purge_refuses_and_leaves_a_postgres_store_unchanged(tmp_path: Path, postgres_url: str) -> None:
    assert_library_purge_refuses_and_changes_nothing(tmp_path, db_url=postgres_url)
