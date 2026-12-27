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
from elspeth.core import service_waits
from elspeth.core.service_waits import ModelWait, model_wait_of_run
from elspeth.web.execution.routes import _say_whether_it_waits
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
        assert set(frame["wait"]) == {"kind", "since", "until"}
        assert frame["wait"]["kind"] == "service_away"
        assert datetime.fromisoformat(frame["wait"]["until"]) > datetime.fromisoformat(frame["wait"]["since"])
    assert await _say_whether_it_waits(ws, "run", said) == (None, None)
    assert socket.sent_json[1:] == [{"run_id": "run", "event_type": "model_wait", "wait": None}]
