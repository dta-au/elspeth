"""A 200 can carry an answer and an error. The answer is then not usable."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.enums import CallStatus, CallType
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.generation import generation_pipeline, generation_settings
from tests.unit.plugins.llm.test_provider_gateway import _readyz_body

_CUT = "The first two of the"
_CONTRACT = {"X-ELSPETH-LLM-Gateway-Contract": "1"}
_ERROR = {"code": 502, "message": "Provider disconnected"}
_ROUTES: dict[str, dict[str, Any]] = {
    "openrouter": {"model": "openai/gpt-5"},
    "gateway": {"model": "standard", "endpoint": "https://gateway.example/v1"},
    "azure": {"deployment_name": "deployment", "endpoint": "https://example.openai.azure.com"},
}


def _answer(text: str, finish: str | None, top: object = "absent", choice: object = "absent") -> httpx.Response:
    first: dict[str, object] = {"index": 0, "message": {"role": "assistant", "content": text}}
    body: dict[str, object] = {
        "id": "answer",
        "object": "chat.completion",
        "created": 1,
        "model": "openai/gpt-5",
        "choices": [first],
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    if finish is not None:
        first["finish_reason"] = finish
    if choice != "absent":
        first["error"] = choice
    if top != "absent":
        body["error"] = top
    return httpx.Response(200, json=body, headers=_CONTRACT)


def _run(
    route: str, bad: httpx.Response, bad_answers: int, tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore
) -> tuple[RunStatus, int, int, str, list[tuple[CallType, CallStatus, str | None]]]:
    settings = generation_settings(tmp_path)
    options = {
        **_ROUTES[route],
        "provider": route,
        "api_key": "test-key",
        "required_input_fields": ["text"],
        "schema": {"mode": "observed"},
        "prompt_template": "Summarise {{ row.text }}",
    }
    settings = settings.model_copy(update={"transforms": [settings.transforms[0].model_copy(update={"options": options})]})
    (tmp_path / "input.csv").write_text("text\none\ntwo\nthree\n")
    graph, config = generation_pipeline(settings)
    answers = [_answer("ready", "stop"), *[bad] * bad_answers]

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/readyz"):
            return httpx.Response(200, json=_readyz_body(), headers=_CONTRACT)
        answer = answers.pop(0) if answers else _answer("All good.", "stop")
        return httpx.Response(200, content=answer.content, headers=answer.headers)

    with respx.mock(assert_all_mocked=True) as router:
        router.route().mock(side_effect=reply)
        result = Orchestrator(landscape_db).run(config, graph=graph, payload_store=payload_store, settings=settings)
    with landscape_db.engine.connect() as connection:
        calls = connection.execute(select(calls_table.c.call_type, calls_table.c.status, calls_table.c.response_ref)).all()
    output = tmp_path / "output.json"
    return (
        result.status,
        result.rows_succeeded,
        result.rows_failed,
        output.read_text() if output.exists() else "",
        [(CallType(call_type), CallStatus(status), ref) for call_type, status, ref in calls],
    )


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("finish", ["stop", None])
@pytest.mark.parametrize("place", [{"top": _ERROR}, {"choice": _ERROR}], ids=["on-top", "in-the-choice"])
@pytest.mark.parametrize("bad_answers", [1, 2], ids=["then-a-good-answer", "every-time"])
def test_the_answer_is_not_used(
    tmp_path: Path,
    landscape_db: LandscapeDB,
    payload_store: PayloadStore,
    route: str,
    finish: str | None,
    place: dict[str, object],
    bad_answers: int,
) -> None:
    status, succeeded, failed, output, calls = _run(
        route, _answer(_CUT, finish, **place), bad_answers, tmp_path, landscape_db, payload_store
    )

    assert _CUT not in output
    lost = bad_answers == 2  # the configured number of attempts
    assert (succeeded, failed) == ((2, 1) if lost else (3, 0))
    assert status is (RunStatus.COMPLETED_WITH_FAILURES if lost else RunStatus.COMPLETED)
    assert [call for kind, call, _ in calls if kind is CallType.LLM].count(CallStatus.ERROR) == bad_answers
    # The HTTP routes keep the body with their HTTP call, the SDK route with the model call.
    kept = [payload_store.retrieve(ref) for _, _, ref in calls if ref is not None]
    assert sum(b"Provider disconnected" in body for body in kept) == bad_answers


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("empty", [None, "", {}, {"message": "", "code": None}], ids=["null", "text", "object", "members"])
def test_an_empty_error_field_changes_nothing(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, route: str, empty: object
) -> None:
    status, succeeded, failed, output, calls = _run(
        route, _answer("Good answer.", "stop", top=empty, choice=empty), 1, tmp_path, landscape_db, payload_store
    )
    assert (status, succeeded, failed) == (RunStatus.COMPLETED, 3, 0)
    assert "Good answer." in output
    assert {call for _, call, _ in calls} == {CallStatus.SUCCESS}
