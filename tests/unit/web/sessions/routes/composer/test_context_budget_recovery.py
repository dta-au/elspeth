"""A refused request leaves completed work current until an explicit restore."""

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.unit.web.composer._helpers import _make_llm_response
from tests.unit.web.composer.test_compose_loop_context_budget import _state_context
from tests.unit.web.composer.test_gateway_capacity_rejection import _too_long
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import RENAME, _client, _session

from elspeth.contracts.composer_progress import CONTEXT_BUDGET_PROVIDER_REFUSAL_DETAIL
from elspeth.web.required_work import RequiredWorkSource
from elspeth.web.sessions import service


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["gateway_saved", "gateway_no_edit", "bytes", "failed_recovery"])
async def test_restore_then_continue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    h = await _session(tmp_path, monkeypatch)
    path = f"/api/sessions/{h.session_id}"
    original = h.composer._context_budget_policy
    calls = h.provider.calls
    if case == "bytes":
        h.composer._context_budget_policy = replace(original, max_request_bytes=1)
    if case == "failed_recovery":
        run = service.run_required_sql_in_worker

        def fail(*args: Any, **kwargs: Any) -> None:
            raise OperationalError("recovery insert", {}, RuntimeError("test"))

        async def recovery(ticket: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
            return await run(ticket, fail if ticket.key.source is RequiredWorkSource.RECOVERY_PARTIAL_STATE_SQL else fn, *args, **kwargs)

        monkeypatch.setattr(service, "run_required_sql_in_worker", recovery)

    def too_large(_messages: Any) -> None:
        raise _too_long()

    edit = case in {"gateway_saved", "failed_recovery"}
    name, arguments = RENAME
    script = [_make_llm_response(tool_calls=[{"id": str(uuid4()), "name": name, "arguments": arguments}])] if edit else []
    h.provider.load(*script, too_large)
    async with _client(h) as client:

        async def read(resource: str) -> Any:
            return (await client.get(f"{path}/{resource}")).raise_for_status().json()

        before = await read("state")
        failed = await submit_and_settle(
            client, h.app, path=path + "/messages", body=message_body("Name the pipeline Rated rows", state_id=before["id"])
        )
        h.composer._context_budget_policy = original
        status, error = failed.error()
        assert (await read("state"))["id"] == before["id"]
        operation = failed.accepted.json()["operation_id"]
        [fact] = [x for x in (await read("operations"))["items"] if x["operation_id"] == operation]
        saved = fact["saved_revisions"]
        assert saved["attribution"] == "fenced"
        if case == "failed_recovery":
            assert status == 503 and fact["error_type"] == "database_unavailable"
        else:
            assert status == 422 and fact["error_type"] == "context_budget_exceeded"
            detail = error["detail"]
            assert detail["failure_code"] == "context_budget_exceeded"
            assert (
                detail["recovery_text"]
                == "Check this turn's saved progress. Then shorten your message, upload long text as a file, or ask for less at once."
            )
            if case == "bytes":
                assert calls == h.provider.calls and "context_ceiling_bytes" in detail["detail_codes"]
                assert detail["detail"] == "The request for this turn exceeded ELSPETH's byte limit."
            else:
                assert detail["detail"] == CONTEXT_BUDGET_PROVIDER_REFUSAL_DETAIL
        if edit:
            assert saved["count"] >= 1
            [unfinished] = [x for x in await read("state/versions") if x["id"] == saved["latest_state_id"]]
            assert unfinished["is_unfinished"] and unfinished["metadata"]["name"] == "Rated rows"
            assert saved["latest_version"] == unfinished["version"]
            if case == "gateway_saved":
                assert error["detail"]["partial_state"]["id"] == unfinished["id"]
            restored = (
                (
                    await client.post(
                        path + "/state/revert",
                        json={
                            "operation_id": str(uuid4()),
                            "state_id": unfinished["id"],
                            "expected_current_state_id": before["id"],
                        },
                    )
                )
                .raise_for_status()
                .json()
            )
            assert restored["derived_from_state_id"] == unfinished["id"]
        else:
            assert saved["count"] == 0 and saved["latest_state_id"] is None and saved["latest_version"] is None

        seen = []

        def capture(messages: Any) -> Any:
            seen.append(_state_context(messages)["current_state"]["metadata"]["name"])
            return _make_llm_response(content="Which change next?")

        h.provider.load(capture)
        head = await read("state")
        continued = await submit_and_settle(client, h.app, path=path + "/messages", body=message_body("continue", state_id=head["id"]))
        continued.result()
        expected = "Rated rows" if edit else before["metadata"]["name"]
        assert seen == [expected]
        assert (await read("state"))["metadata"]["name"] == expected
        [reloaded] = [x for x in (await read("operations"))["items"] if x["operation_id"] == operation]
        assert reloaded == fact
