"""Readiness serves a recent CURRENT schema-shape verdict instead of reflecting on every probe.

Every test counts calls on the REAL schema probes (``probe_session_schema`` /
``probe_landscape_schema`` from ``elspeth.web.schema_probe``) through a
counting wrapper installed where readiness looks them up, against real
SQLite stores, so a count is the number of schema reflections readiness ran.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretBytes
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import Connection

import elspeth.web.app as web_app
import elspeth.web.readiness as readiness
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.app import create_app
from elspeth.web.config import WebSettings
from elspeth.web.schema_probe import (
    SchemaState,
    init_landscape_schema,
    probe_landscape_schema,
    probe_session_schema,
)
from tests.helpers.readiness_deadlines import raise_readiness_deadlines


class _ProbeSpy:
    """Count calls to a real schema probe, optionally holding or overriding one call."""

    def __init__(self, real: Callable[[Engine | Connection], SchemaState]) -> None:
        self._real = real
        self.calls = 0
        self.answers: list[SchemaState] = []
        self.before_call: Callable[[int], None] | None = None

    def __call__(self, bind: Engine | Connection) -> SchemaState:
        self.calls += 1
        if self.before_call is not None:
            self.before_call(self.calls)
        state = self.answers.pop(0) if self.answers else self._real(bind)
        return state


def _settings(tmp_path: Path) -> WebSettings:
    # The directories a deployment provides, so the only checks that can fail
    # are the database ones under test.
    for directory in (tmp_path / "payloads", tmp_path / "blobs"):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    return WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        operator_metrics_bearer_token="operator-metrics-token-for-tests-0001",
    )


@pytest.fixture
def spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, _ProbeSpy]:
    session = _ProbeSpy(probe_session_schema)
    landscape = _ProbeSpy(probe_landscape_schema)
    monkeypatch.setattr(readiness, "probe_session_schema", session)
    monkeypatch.setattr(readiness, "probe_landscape_schema", landscape)
    return {"session": session, "landscape": landscape}


def _counts(spies: dict[str, _ProbeSpy]) -> dict[str, int]:
    return {kind: spy.calls for kind, spy in spies.items()}


def _get_ready(client: TestClient, app: FastAPI) -> Any:
    # Expire the route's two-second report cache so every request is a real
    # probe; only the schema-shape verdict may be reused.
    app.state.readiness_cache._completed_at = float("-inf")
    return client.get("/api/ready")


# The shipped deadlines, read at import, before any fixture raises them.
_LONGEST_SHIPPED_READY_DEADLINE = max(
    web_app._READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS,
    readiness.READINESS_REQUEST_TIMEOUT_SECONDS,
    readiness.PROBE_DEADLINE_SECONDS,
)


class TestRouteReusesShapeVerdict:
    @pytest.fixture(autouse=True)
    def _deadlines_out_of_play(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # These tests count schema reflections through the real route; a slow
        # first reflection must not turn a count into a timing result.
        raise_readiness_deadlines(monkeypatch)

    def test_slow_first_reflection_still_counts_as_ready(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Model a starved runner at a small scale: every deadline in the path
        # starts far shorter than the first reflection, then the class helper
        # runs. Any deadline it leaves in play fires and the route answers 503.
        monkeypatch.setattr(web_app, "_READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS", 0.2)
        monkeypatch.setattr(readiness, "READINESS_REQUEST_TIMEOUT_SECONDS", 0.2)
        monkeypatch.setattr(readiness, "PROBE_DEADLINE_SECONDS", 0.2)
        raise_readiness_deadlines(monkeypatch)
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        # The slow work itself: the first session reflection outlasts every
        # shortened deadline three times over.
        spies["session"].before_call = lambda call: time.sleep(0.6) if call == 1 else None

        response = _get_ready(client, app)

        assert response.status_code == 200, response.json()
        assert _counts(spies) == {"session": 1, "landscape": 1}

    def test_class_fixture_outlasts_a_reflection_past_every_shipped_deadline(self, tmp_path: Path, spies: dict[str, _ProbeSpy]) -> None:
        # Pins this class's own fixture, at the shipped values: the first
        # reflection runs past the longest shipped deadline, so a fixture that
        # leaves any of them in play answers 503. The test above pins the
        # helper; this one pins that the class still applies it. A real sleep
        # is used because asyncio.timeout reads the event loop's own clock,
        # which TestClient runs on its own thread; the raised deadlines are an
        # order of magnitude longer, so there is no race.
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        delay = _LONGEST_SHIPPED_READY_DEADLINE + 0.3
        spies["session"].before_call = lambda call: time.sleep(delay) if call == 1 else None

        response = _get_ready(client, app)

        assert response.status_code == 200, response.json()
        assert _counts(spies) == {"session": 1, "landscape": 1}

    def test_probes_within_the_interval_do_not_reflect_again(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        # One instant, so a slow runner cannot carry the requests past the refresh interval.
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: 1000.0)

        responses = [_get_ready(client, app) for _ in range(4)]

        assert [response.status_code for response in responses] == [200, 200, 200, 200]
        assert all(response.json() == responses[0].json() for response in responses)
        assert _counts(spies) == {"session": 1, "landscape": 1}

    def test_probe_after_the_interval_reflects_again(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        clock = [1000.0]
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: clock[0])

        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 1}

        clock[0] += readiness.SCHEMA_SHAPE_REFRESH_SECONDS - 0.001
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 1}

        clock[0] += 0.001
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 2, "landscape": 2}

    def test_failed_connectivity_check_forces_a_refresh_inside_the_interval(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: 1000.0)
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 1}

        def unreachable(*_args: object, **_kwargs: object) -> Engine:
            raise ConnectionRefusedError("landscape unreachable")

        with monkeypatch.context() as patch:
            patch.setattr(LandscapeDB, "sqlite_inspection_engine", unreachable)
            failed = _get_ready(client, app)
        assert failed.status_code == 503
        by_name = {check["name"]: check for check in failed.json()["checks"]}
        assert by_name["landscape_db"] == {"name": "landscape_db", "ok": False, "detail": "probe failed (ConnectionRefusedError)"}
        assert by_name["landscape_schema"]["detail"] == "not checked: connectivity probe failed"

        recovered = _get_ready(client, app)
        assert recovered.status_code == 200
        # The landscape verdict was discarded by the failed probe; the session
        # database stayed reachable throughout and keeps its verdict.
        assert _counts(spies) == {"session": 1, "landscape": 2}

    @pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
    def test_encrypted_landscape_is_read_on_every_connection(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch, driver: str
    ) -> None:
        sqlcipher3 = pytest.importorskip("sqlcipher3")
        path = tmp_path / "encrypted # audit.db"
        url = f"{driver}:///{path}"
        settings = _settings(tmp_path).model_copy(update={"landscape_url": url, "landscape_passphrase": "test-audit-key"})
        with LandscapeDB.from_url(url, passphrase=settings.landscape_passphrase):
            pass
        app = create_app(settings)
        client = TestClient(app)
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: 1000.0)
        real_connect = sqlcipher3.connect
        opens: list[str] = []

        def record_open(filename: str, **kwargs: object) -> Any:
            assert kwargs["uri"] is True
            opens.append(filename)
            return real_connect(filename, **kwargs)

        monkeypatch.setattr(sqlcipher3, "connect", record_open)
        before = path.read_bytes()
        assert _get_ready(client, app).status_code == 200
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 1}

        # A fresh keyed connection must read the store even with a warm shape verdict.
        app.state.settings = settings.model_copy(update={"landscape_passphrase": "test-different-key"})
        failed = _get_ready(client, app)
        assert failed.status_code == 503
        assert "test-different-key" not in failed.text
        assert [check["name"] for check in failed.json()["checks"] if not check["ok"]] == ["landscape_db", "landscape_schema"]
        app.state.settings = settings
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 2}
        assert opens == [f"file:{quote(str(path.resolve()), safe='/:')}?mode=ro"] * 4
        assert path.read_bytes() == before

    def test_missing_local_landscape_is_not_recreated(self, tmp_path: Path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        missing = tmp_path / "absent.db"
        app.state.settings = app.state.settings.model_copy(update={"landscape_url": f"sqlite:///{missing}"})
        failed = _get_ready(client, app)
        assert failed.status_code == 503
        assert not missing.exists()
        assert [check["name"] for check in failed.json()["checks"] if not check["ok"]] == ["landscape_db", "landscape_schema"]

    @pytest.mark.parametrize(("stamped", "state"), [(False, "MISSING"), (True, "STALE")])
    def test_empty_landscape_catalog_discards_cached_shape(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch, stamped: bool, state: str
    ) -> None:
        settings = _settings(tmp_path)
        app = create_app(settings)
        client = TestClient(app)
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: 1000.0)
        assert _get_ready(client, app).status_code == 200

        empty = tmp_path / "empty.db"
        empty.touch()
        url = f"sqlite+pysqlite:///{empty}"
        if stamped:
            engine = create_engine(url)
            try:
                with engine.connect() as connection:
                    connection.exec_driver_sql("PRAGMA user_version = 1")
            finally:
                engine.dispose()
        before = empty.read_bytes()
        app.state.settings = settings.model_copy(update={"landscape_url": url})
        failed = _get_ready(client, app)
        assert failed.status_code == 503
        checks = {check["name"]: check for check in failed.json()["checks"]}
        assert checks["landscape_db"]["ok"] is True
        assert checks["landscape_schema"] == {"name": "landscape_schema", "ok": False, "detail": f"schema state: {state}"}
        assert empty.read_bytes() == before
        app.state.settings = settings
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 1, "landscape": 3}

    def test_cached_failure_does_not_mask_recovery(
        self, tmp_path: Path, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        monkeypatch.setattr(app.state.readiness_probe_runner.schema_verdicts, "_now", lambda: 1000.0)
        spies["session"].answers.append(SchemaState.STALE)

        stale = _get_ready(client, app)
        assert stale.status_code == 503
        by_name = {check["name"]: check for check in stale.json()["checks"]}
        assert by_name["session_schema"] == {"name": "session_schema", "ok": False, "detail": "schema state: STALE"}

        # Same instant: a not-current verdict is never served from cache.
        assert _get_ready(client, app).status_code == 200
        assert _get_ready(client, app).status_code == 200
        assert _counts(spies) == {"session": 2, "landscape": 1}

    def test_response_body_shape_is_unchanged_for_ready_and_not_ready(self, tmp_path: Path, spies: dict[str, _ProbeSpy]) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)

        fresh = _get_ready(client, app)
        cached = _get_ready(client, app)
        spies["landscape"].answers.append(SchemaState.PARTIAL)
        app.state.readiness_probe_runner.schema_verdicts.invalidate("landscape")
        not_ready = _get_ready(client, app)

        assert (fresh.status_code, cached.status_code, not_ready.status_code) == (200, 200, 503)
        assert fresh.content == cached.content
        for response in (fresh, not_ready):
            body = response.json()
            assert list(body) == ["ready", "checks"]
            assert [check["name"] for check in body["checks"]] == list(readiness.READINESS_CHECK_NAMES)
            assert all(list(check) == ["name", "ok", "detail"] for check in body["checks"])
        by_name = {check["name"]: check for check in fresh.json()["checks"]}
        assert by_name["session_schema"] == {"name": "session_schema", "ok": True, "detail": "schema state: CURRENT"}
        assert by_name["landscape_db"] == {"name": "landscape_db", "ok": True, "detail": "connected"}
        assert not_ready.json()["ready"] is False
        failed = [check for check in not_ready.json()["checks"] if not check["ok"]]
        assert failed == [{"name": "landscape_schema", "ok": False, "detail": "schema state: PARTIAL"}]


@pytest.fixture
def landscape_engine(tmp_path: Path) -> Any:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}")
    init_landscape_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _state_in_thread(engine: Engine, verdicts: Any, results: list[SchemaState]) -> threading.Thread:
    def body() -> None:
        with engine.connect() as conn:
            results.append(verdicts.state("landscape", conn))

    thread = threading.Thread(target=body)
    thread.start()
    return thread


class TestSchemaShapeVerdicts:
    def test_overlapping_probes_run_one_reflection(self, landscape_engine: Engine, spies: dict[str, _ProbeSpy]) -> None:
        verdicts = readiness.SchemaShapeVerdicts()
        first_inside = threading.Event()
        second_started = threading.Event()

        def hold_first(call: int) -> None:
            if call == 1:
                first_inside.set()
                assert second_started.wait(90)
                # Give the second probe time to reach the refresh it must wait on.
                time.sleep(0.2)

        spies["landscape"].before_call = hold_first
        results: list[SchemaState] = []
        first = _state_in_thread(landscape_engine, verdicts, results)
        assert first_inside.wait(60)
        second_started.set()
        second = _state_in_thread(landscape_engine, verdicts, results)
        first.join(10)
        second.join(10)

        assert results == [SchemaState.CURRENT, SchemaState.CURRENT]
        assert spies["landscape"].calls == 1

    def test_reflection_running_when_invalidated_is_not_cached(self, landscape_engine: Engine, spies: dict[str, _ProbeSpy]) -> None:
        verdicts = readiness.SchemaShapeVerdicts()
        inside = threading.Event()
        release = threading.Event()

        def hold(call: int) -> None:
            if call == 1:
                inside.set()
                assert release.wait(90)

        spies["landscape"].before_call = hold
        results: list[SchemaState] = []
        running = _state_in_thread(landscape_engine, verdicts, results)
        assert inside.wait(60)
        verdicts.invalidate("landscape")
        release.set()
        running.join(10)
        assert results == [SchemaState.CURRENT]

        with landscape_engine.connect() as conn:
            assert verdicts.state("landscape", conn) is SchemaState.CURRENT
        assert spies["landscape"].calls == 2

    def test_reflection_that_raises_leaves_no_verdict(
        self, landscape_engine: Engine, spies: dict[str, _ProbeSpy], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        verdicts = readiness.SchemaShapeVerdicts()
        clock = [1000.0]
        monkeypatch.setattr(verdicts, "_now", lambda: clock[0])
        with landscape_engine.connect() as conn:
            assert verdicts.state("landscape", conn) is SchemaState.CURRENT
            clock[0] += readiness.SCHEMA_SHAPE_REFRESH_SECONDS

            def fail(call: int) -> None:
                if call == 2:
                    raise TimeoutError("statement timeout")

            spies["landscape"].before_call = fail
            with pytest.raises(TimeoutError):
                verdicts.state("landscape", conn)
            assert verdicts.state("landscape", conn) is SchemaState.CURRENT
        assert spies["landscape"].calls == 3

    @pytest.mark.parametrize("detail", ["probe timed out", "probe already in flight"])
    def test_report_with_failed_database_probe_discards_that_verdict(
        self, tmp_path: Path, landscape_engine: Engine, spies: dict[str, _ProbeSpy], detail: str
    ) -> None:
        verdicts = readiness.SchemaShapeVerdicts()
        with landscape_engine.connect() as conn:
            assert verdicts.state("landscape", conn) is SchemaState.CURRENT

        class StaticRunner:
            """A probe runner whose database probes did not complete in time."""

            schema_verdicts = verdicts

            async def run(self, label: str, check_names: tuple[str, ...], *_args: object) -> tuple[readiness.ReadinessCheck, ...]:
                ok = label not in {"session", "landscape"}
                return tuple(readiness.ReadinessCheck(name, ok, "ok" if ok else detail) for name in check_names)

        report = asyncio.run(
            readiness.readiness_report(
                _settings(tmp_path),
                landscape_engine,
                StaticRunner(),
                "sqlite-single",
                instance_draining=threading.Event(),
            )
        )
        assert report.ready is False

        with landscape_engine.connect() as conn:
            assert verdicts.state("landscape", conn) is SchemaState.CURRENT
        assert spies["landscape"].calls == 2
