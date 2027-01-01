"""The live stream describes the first waiting query, only in its own process."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import WebSocket

from elspeth.contracts.generation import ModelWaitNotice
from elspeth.contracts.limiter_wait import cancel_limiter_waits_on
from elspeth.contracts.secrets import AdmittedSecretSite, AdmittedSecretSites, NamedListEntry
from elspeth.core import service_waits
from elspeth.core.config import TransformSettings
from elspeth.core.dag.wiring import WiredTransform
from elspeth.core.service_waits import ModelWait, model_wait_of_run
from elspeth.web.execution.routes import _say_whether_it_waits
from elspeth.web.execution.secret_sites import bind_model_wait_entries
from tests.unit.plugins.llm.test_transform import _make_config, _make_transform_with_mock_provider
from tests.unit.web.execution.test_websocket import FakeWebSocket, _create_ws_test_app


def test_another_step_and_run_keep_their_own_times(monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 3, 4, 14, 3, tzinfo=UTC)
    later = start + timedelta(minutes=1)
    now = start
    monkeypatch.setattr(service_waits, "datetime", SimpleNamespace(now=lambda zone: now))
    cancelled = Event()
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        closing(ModelWait("a")) as first,
        closing(ModelWait("a")) as second,
        closing(ModelWait("b")) as other,
    ):
        first.retry(away=False, remaining=600)
        now = later
        pool.submit(second.retry, away=True, remaining=3600).result()
        with cancel_limiter_waits_on(cancelled):
            other.retry(away=True, remaining=120)
        first.retry(away=False, remaining=540)
        assert model_wait_of_run("a") == ModelWaitNotice("one_request", start, start + timedelta(minutes=10))
        assert model_wait_of_run("b") == ModelWaitNotice("service_away", later, later + timedelta(minutes=2))
        cancelled.set()
        assert model_wait_of_run("b") is None
        first.close()
        assert model_wait_of_run("a") == ModelWaitNotice("service_away", later, later + timedelta(hours=1))
    assert model_wait_of_run("a") is None and model_wait_of_run("b") is None


@pytest.mark.asyncio
async def test_only_the_serving_process_with_a_wait_speaks(monkeypatch: pytest.MonkeyPatch) -> None:
    socket = FakeWebSocket(_create_ws_test_app())
    ws = cast(WebSocket, socket)
    with closing(ModelWait("run")) as query:
        query.retry(away=True, remaining=3600)
        # The same run served with a different process's empty registry.
        with monkeypatch.context() as peer:
            peer.setattr(service_waits, "_waiting", {})
            assert await _say_whether_it_waits(ws, "run", (None, None)) == (None, None)
            assert socket.sent_json == []
        said = await _say_whether_it_waits(ws, "run", (None, None))
        assert await _say_whether_it_waits(ws, "run", said) == said
        (frame,) = socket.sent_json
        assert frame == {"run_id": "run", "event_type": "model_wait", "wait": frame["wait"]}
        assert set(frame["wait"]) == {"kind", "since", "until", "step"}
        assert frame["wait"]["step"] is None
        assert frame["wait"]["kind"] == "service_away"
        assert datetime.fromisoformat(frame["wait"]["until"]) > datetime.fromisoformat(frame["wait"]["since"])
    assert await _say_whether_it_waits(ws, "run", said) == (None, None)
    assert socket.sent_json[1:] == [{"run_id": "run", "event_type": "model_wait", "wait": None}]


@pytest.mark.asyncio
async def test_wait_sends_only_the_refused_entry_name_and_only_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 3, 4, 14, 3, 0, 123000, tzinfo=UTC)
    monkeypatch.setattr(service_waits, "datetime", SimpleNamespace(now=lambda zone: now))
    transform, _ = _make_transform_with_mock_provider(_make_config(api_key="private-runtime-material"))
    settings = TransformSettings(name="score", plugin="llm", input="in", on_success="out", on_error="discard", options={})
    sites = AdmittedSecretSites(
        tuple(
            AdmittedSecretSite(("transforms", NamedListEntry(step), "options", "api_key"), name, "server", "marker", "operator_profile")
            for step, name in (("other", "OTHER"), ("score", "MODEL"))
        )
    )
    socket = FakeWebSocket(_create_ws_test_app())
    bind_model_wait_entries([WiredTransform(transform, settings)], sites)
    with closing(transform), closing(ModelWait("run", step="score", key_entry=transform.key_entry)) as wait:
        wait.retry(away=True, remaining=3060)
        previous = await _say_whether_it_waits(cast(WebSocket, socket), "run", (None, None))
        assert "key_entry" not in socket.sent_json.pop()["wait"]
        now += timedelta(minutes=50)
        wait.retry(away=True, remaining=60, refusal="key_refused")
        deadline = now.replace(microsecond=0) + timedelta(minutes=1)
        assert model_wait_of_run("run") == ModelWaitNotice("key_refused", now, deadline, "score", "MODEL")
        said = await _say_whether_it_waits(cast(WebSocket, socket), "run", previous)
        now += timedelta(seconds=1, microseconds=20)
        wait.retry(away=True, remaining=59, refusal="key_refused")
        assert await _say_whether_it_waits(cast(WebSocket, socket), "run", said) == said
    (frame,) = socket.sent_json
    notice = frame["wait"]
    assert notice == {"kind": "key_refused", "step": "score", "key_entry": "MODEL", "since": notice["since"], "until": notice["until"]}
    assert "private-runtime-material" not in str(frame)
    assert datetime.fromisoformat(notice["until"]) == deadline
    assert datetime.fromisoformat(notice["since"]) == deadline - timedelta(minutes=1) + timedelta(microseconds=123000)
