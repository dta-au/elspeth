"""A damaged run record blocks its own session, not the server, on PostgreSQL."""

from __future__ import annotations

import asyncio
from typing import Literal

import pytest
from tests.helpers.composer_pg_http import pg_http_settings
from tests.helpers.damaged_run_records import (
    DamageKind,
    a_pass_that_cannot_look_keeps_the_run_damaged,
    a_run_without_its_coordination_seat_blocks_only_itself,
    damaged_run_beside_a_healthy_one,
    stale_landscape_epoch_still_stops_the_start,
)
from tests.testcontainer.web.test_cross_process_run_reconciliation_postgres import recovery_databases
from tests.testcontainer.web.test_web_recovery_dead_owner_seat_postgres import _bootstrap_schemas, _prepare_data_dir

from elspeth.web.config import WebSettings

pytestmark = pytest.mark.testcontainer
__all__ = ["recovery_databases"]


@pytest.fixture
def settings(recovery_databases, tmp_path, monkeypatch) -> WebSettings:
    session_url, landscape_url = recovery_databases
    monkeypatch.setenv("OPENAI_API_KEY", "offline-pg-http-test-only-not-a-provider-credential")
    _bootstrap_schemas(session_url, landscape_url)
    _prepare_data_dir(tmp_path)
    return pg_http_settings(session_url, landscape_url, tmp_path)


@pytest.mark.parametrize("found", ["at start-up", "while serving"])
@pytest.mark.parametrize("kind", ["run_row", "run_status", "leadership_event", "session_row", "fence_missing", "permit_missing"])
def test_a_damaged_run_blocks_only_its_own_session(
    settings: WebSettings, kind: DamageKind, found: Literal["at start-up", "while serving"]
) -> None:
    asyncio.run(damaged_run_beside_a_healthy_one(settings, kind, found=found))


def test_a_pass_that_cannot_look_keeps_the_run_damaged(settings: WebSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(a_pass_that_cannot_look_keeps_the_run_damaged(settings, monkeypatch, "run_row", "another server's lease"))


def test_a_run_without_its_coordination_seat_blocks_only_itself(settings: WebSettings) -> None:
    asyncio.run(a_run_without_its_coordination_seat_blocks_only_itself(settings))


def test_a_store_of_another_epoch_still_stops_the_start(settings: WebSettings) -> None:
    asyncio.run(stale_landscape_epoch_still_stops_the_start(settings))
