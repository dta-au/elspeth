"""On PostgreSQL too, a cancel that finds a run waiting for a held lock ends it as with the lock free."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_a_cancelled_run_waits_for_held_locks import cancel_ends_as_with_the_lock_free, shorten_payload_steps
from tests.integration.pipeline.test_barrier_hold_payload import run_pipeline
from tests.integration.pipeline.test_run_waits_for_held_locks import _LIFT, _build_resumable
from tests.testcontainer.core.test_start_waits_for_held_locks_postgres import _Holder, new_schema

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target() as url:
        yield url


@pytest.fixture
def audits(postgres_url: str) -> Iterator[Callable[[], tuple[str, LandscapeDB]]]:
    opened: list[LandscapeDB] = []

    def audit() -> tuple[str, LandscapeDB]:
        url = new_schema(postgres_url)
        opened.append(LandscapeDB(url))
        return url, opened[-1]

    yield audit
    for db in opened:
        db.close()


@pytest.mark.parametrize("step", ["content", "record"])
def test_a_cancel_waits_for_the_release_and_then_decides_and_writes(
    audits: Callable[[], tuple[str, LandscapeDB]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The run asks again for the lock of a payload step. Its other writes wait inside the server."""
    shorten_payload_steps(monkeypatch)
    envs: list[dict[str, Any]] = []
    urls: list[str] = []
    for name in ("held", "free"):
        (tmp_path / name).mkdir()
        url, db = audits()
        urls.append(url)
        envs.append(_build_resumable(tmp_path / name, monkeypatch, _LIFT, db=db))
    cancel_ends_as_with_the_lock_free(envs[0], envs[1], _Holder(urls[0]), monkeypatch, run_pipeline, step)
