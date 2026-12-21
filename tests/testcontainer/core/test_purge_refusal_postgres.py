"""The managed command must honor the same activation and preview rules on PostgreSQL."""

from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.cli.test_managed_purge_recovery import assert_managed_purge_recovery
from tests.unit.cli.test_purge_command import assert_managed_purge, assert_purge_journal

pytestmark = pytest.mark.testcontainer


def test_managed_purge_postgres(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as postgres_url:
        assert_managed_purge(tmp_path, postgres_url)


def test_purge_journal_postgres(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as postgres_url:
        assert_purge_journal(tmp_path, postgres_url)


def test_managed_purge_recovery_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as postgres_url:
        assert_managed_purge_recovery(postgres_url, tmp_path, monkeypatch)
