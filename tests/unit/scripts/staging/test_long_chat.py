"""Compaction through the signed-in web app. Only the model is scripted.

Observe the request at LiteLLM, independently of what the server records.
An omission repeated on later calls counts once, on the turn it first occurs.
"""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import litellm
import pytest
from litellm.exceptions import ContextWindowExceededError
from scripts.staging import large_graph_fixture as lgf
from scripts.staging.fixture_setup import setup_fixture

from elspeth.web.config import WebSettings
from tests.unit.scripts.staging.guide_following_planner import FIRST_SECRET, SECOND_SECRET, Answer, JsonObject
from tests.unit.scripts.staging.test_gold_plan_real_server import (
    PLUGINS,
    ScriptedBattery,
    ScriptedModel,
    running_app,
    server_settings,
)


@dataclass
class Dispatch:
    surface: str
    messages: list[JsonObject]

    def check_current(self, question: str) -> None:
        if self.surface == "advisor":
            assert f"BEGIN_UNTRUSTED_PIPELINE_SUMMARY\n{question}\nEND_UNTRUSTED_PIPELINE_SUMMARY" in self.messages[1]["content"]
        elif self.surface in ("planner", "hatch"):
            assert json.loads(self.messages[2]["content"])["intent"] == question
        else:
            assert question in [m["content"] for m in self.messages if m["role"] == "user"]

    def transcript(self) -> JsonObject:
        assert self.surface == "advisor"
        (line,) = [s for s in self.messages[1]["content"].splitlines() if s.startswith("{") and '"earlier_turns_shown_by_age"' in s]
        document: JsonObject = json.loads(line)
        return document


class RecordingModel(ScriptedModel):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[Dispatch] = []
        self.reject_once: str | None = None

    async def __call__(self, **request: Any) -> litellm.ModelResponse:
        messages = request["messages"]
        if "response_format" in request and request["response_format"]["json_schema"]["name"].startswith("advisor_"):
            surface = "advisor"
        elif messages[-1]["content"].startswith("You are a senior advisor model"):
            surface = "hatch"
        elif messages[2]["content"].startswith("{") and "intent" in json.loads(messages[2]["content"]):
            surface = "planner"
        elif {tool["function"]["name"] for tool in request["tools"]} == {"handoff_to_user", "restore_parked_graph"}:
            surface = "reply"
        else:
            surface = "compose_loop"
        self.sent.append(Dispatch(surface, messages))
        if surface == self.reject_once:
            self.reject_once = None
            # A real size refusal includes the provider response behind the SDK exception.
            sent = httpx.Request("POST", "https://example.invalid")
            response = httpx.Response(400, request=sent, json={"error": {"code": "context_length_exceeded"}})
            rejection = httpx.HTTPStatusError("request rejected", request=sent, response=response)
            raise ContextWindowExceededError(message="prompt is too long", model=request["model"], llm_provider="openrouter") from rejection
        return await super().__call__(**request)


def call_records(rows: list[JsonObject]) -> list[JsonObject]:
    return [e["call"] for row in rows if row["role"] == "audit" for e in row["tool_calls"] or () if e["_kind"] == "llm_call_audit"]


@dataclass
class Chat:
    run: ScriptedBattery
    model: RecordingModel
    history: list[str] = field(default_factory=list)

    def submit(self, question: str) -> JsonObject:
        operation = str(uuid4())
        self.run.client.post_json(
            f"/api/sessions/{self.run.session_id}/messages",
            {"operation_id": operation, "state_id": self.run.state()["id"], "content": question},
        )
        result, _ = self.run.wait_for(operation, None)
        return result

    def ask(self, question: str, *answers: Answer) -> list[Dispatch]:
        sent, reply = self.exchange(question, *answers)
        assert "Done as you asked." in reply, reply
        return sent

    def exchange(self, question: str, *answers: Answer) -> tuple[list[Dispatch], str]:
        start = len(self.model.sent)
        self.model.answers = list(answers)
        result = self.submit(question)
        assert result["status"] == "completed", result["error"]
        assert result["error"] is None
        assert not self.model.answers
        sent = self.model.sent[start:]
        assert sent and sent[0].surface != "advisor"
        for call in sent:
            call.check_current(question)
        reply = result["result"]["message"]["content"]
        self.history.extend((question, reply))
        return sent, reply

    def warm_up(self, count: int, size: int = 0) -> None:
        for i in range(count):
            self.ask(f"Describe archive {i:03}. " + "x" * size + f" End {i:03}.")


@contextmanager
def chat_server(
    settings: WebSettings, monkeypatch: pytest.MonkeyPatch, *, graph: bool = True, session: str | None = None
) -> Iterator[Chat]:
    model = RecordingModel()
    with running_app(settings, monkeypatch, model) as app:
        if session is None:
            session = app.session_with_the_graph() if graph else app.new_session()[1]
        run = app.battery(session, {})
        run.client = app.client("tester")
        yield Chat(run, model)


def settings_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: int, **options: Any) -> WebSettings:
    return server_settings(
        tmp_path, monkeypatch, PLUGINS, composer_context_max_prompt_tokens=cap, composer_async_poll_after_ms=100, **options
    )


def check_retry(sent: list[Dispatch], records: list[JsonObject], surface: str, earlier: list[str], limit: int) -> None:
    attempts = [(request, record) for request, record in zip(sent, records, strict=True) if request.surface == surface]
    assert len(attempts) == 2, "expected one retry"
    (first, failed), (retry, success) = attempts
    assert failed["status"] == "bad_request_error" and success["status"] == "success"
    assert failed["error_message"] == "context_length_exceeded"
    assert sent[-1].surface == "advisor"
    before, after = failed["context_budget"], success["context_budget"]
    assert before["surface"] == after["surface"] == surface
    assert before["estimated_tokens_after"] <= limit
    assert after["retry_after_provider_rejection"]
    rejected_prompt = json.dumps(first.messages)
    retried_prompt = json.dumps(retry.messages)
    assert any(question in rejected_prompt for question in earlier)
    assert not any(question in retried_prompt for question in earlier)
    assert "Done as you asked." not in retried_prompt
    assert after["shed_history_indices"]
    if surface == "hatch":
        assert after["shed_hatch_event_indices"]


def before_failure(chat: Chat, surface: str) -> list[Answer]:
    if surface == "hatch":
        # A second discovery exceeds this server's one-round allowance.
        return [[("get_pipeline_state", {})], [("list_sources", {})]]
    if surface == "reply":
        node = next(n["id"] for n in chat.run.state()["nodes"] if n["plugin"] == "llm")
        # Setup has resolved the shield decision. A new term in the prompt needs its own review.
        term = {"kind": "vague_term", "user_term": "brief"}
        patch = {
            "prompt_template": "Summarise {{ row.cs1_findings }} in two sentences.",
            "prompt_template_parts": [
                {"kind": "text", "text": "Summarise {{ row.cs1_findings }} in "},
                {"kind": "interpretation_ref", "requirement_id": f"brief:{node}"},
            ],
            "interpretation_requirements": [{**term, "draft": "two sentences."}],
        }
        return [
            [("patch_node_options", {"node_id": node, "patch": patch})],
            [("request_interpretation_review", {"affected_node_id": node, **term})],
        ]
    return []


@pytest.mark.parametrize("surface", ["planner", "hatch", "compose_loop", "reply"])
def test_size_retry_and_next_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str) -> None:
    """A single size rejection on each path resends the whole request without history and the next question succeeds."""
    settings = settings_for(tmp_path, monkeypatch, 160_000, composer_max_discovery_turns=1)
    with chat_server(settings, monkeypatch, graph=surface in ("compose_loop", "reply")) as chat:
        chat.warm_up(5, 1000)
        earlier = chat.history[::2]
        answers = before_failure(chat, surface)
        chat.model.reject_once = surface
        sent, reply = chat.exchange(f"Review the options for {surface}. Give me the whole answer.", *answers)
        assert chat.model.reject_once is None
        records = call_records(chat.run.rows_from(0))[-len(sent) :]
        check_retry(sent, records, surface, earlier, settings.composer_context_max_prompt_tokens)
        chat.ask(f"What comes after {surface}?")
        with pytest.raises(AssertionError, match="expected one retry"):
            index = max(i for i, call in enumerate(sent) if call.surface == surface)
            check_retry(sent[:index], records[:index], surface, earlier, settings.composer_context_max_prompt_tokens)
        assert "Done as you asked." in reply, reply


def test_missing_audit_field_stops_only_its_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One missing field on a prior call stops that chat before dispatch and the same worker serves another chat."""
    settings = settings_for(tmp_path, monkeypatch, 160_000)
    model = RecordingModel()
    with running_app(settings, monkeypatch, model) as app:
        client, session = app.new_session()
        run = app.battery(session, {})
        run.client = client
        damaged = Chat(run, model)
        damaged.ask("Describe my draft.")
        row = next(row for row in run.rows_from(0) if call_records([row]))
        with closing(sqlite3.connect(settings.data_dir / "sessions.db")) as db, db:
            (raw,) = db.execute("SELECT tool_calls FROM chat_messages WHERE id = ?", (row["id"],)).fetchone()
            envelopes = json.loads(raw)
            (call,) = [e["call"] for e in envelopes if e["_kind"] == "llm_call_audit"]
            del call["context_budget"]
            assert db.execute("UPDATE chat_messages SET tool_calls = ? WHERE id = ?", (json.dumps(envelopes), row["id"])).rowcount == 1
        before = len(model.sent)
        result = damaged.submit("What should I do next?")
        assert result["status"] == "failed" and result["error"]["error_type"] == "audit_integrity_error"
        assert len(model.sent) == before
        other = app.battery(client.post_json("/api/sessions", {"title": "independent"})["id"], {})
        other.client = client
        Chat(other, model).ask("Can I use a CSV file?")


def check_only_current(call: Dispatch, earlier: Sequence[str], current: str) -> None:
    call.check_current(current)
    assert earlier
    assert all(message["content"] not in earlier for message in call.messages), "history survived"
    assert all(message["role"] != "assistant" for message in call.messages)


def test_only_current_fits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When no earlier request fits under the byte limit, only the complete current question reaches the compose loop."""
    settings = settings_for(tmp_path, monkeypatch, 130_000, composer_planner_max_request_bytes=338_000)
    with chat_server(settings, monkeypatch) as chat:
        chat.warm_up(2, 4000)
        earlier = chat.history.copy()
        question = "Explain " + "x" * 9000 + " in full."
        call, review = chat.ask(question)
        assert review.surface == "advisor"
        check_only_current(call, earlier, question)
        budget = call_records(chat.run.rows_from(0))[-2]["context_budget"]
        assert set(budget["shed_history_indices"]) == set(range(len(earlier)))
        available = settings.composer_planner_max_request_bytes - budget["request_wire_bytes"]
        assert 0 <= available < min(len(question.encode()) for question in earlier[::2])
        assert settings.composer_context_shed_above * 130_000 < budget["estimated_tokens_after"] <= 130_000
        with pytest.raises(AssertionError, match="history survived"):
            check_only_current(Dispatch(call.surface, [*call.messages, {"role": "user", "content": earlier[0]}]), earlier, question)


def check_refusal(result: JsonObject) -> None:
    assert result["status"] == "failed", result["status"]
    error = result["error"]
    assert error["http_status"] == 422 and error["error_type"] == "context_budget_exceeded"
    detail = error["body"]["detail"]
    assert detail["failure_code"] == "context_budget_exceeded"
    assert "context_ceiling_bytes" in detail["detail_codes"]
    assert "byte limit" in detail["detail"] or "too large" in detail["detail"], "missing size cause"
    assert "shorten" in detail["recovery_text"], "missing size advice"


def test_oversize_does_not_end_the_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An over-byte-limit request returns sizing advice, preserves the draft and conversation, and permits a smaller request."""
    settings = settings_for(tmp_path, monkeypatch, 150_000, composer_planner_max_request_bytes=340_000)
    with chat_server(settings, monkeypatch) as chat:
        chat.ask("What does my draft do?")
        before, rows = chat.run.state(), chat.run.rows_from(0)
        count = len(chat.model.sent)
        refused = chat.submit("Explain " + "界" * 9000)
        assert len(chat.model.sent) == count
        assert chat.run.state() == before
        assert chat.run.rows_from(0)[: len(rows)] == rows
        chat.ask("Explain briefly.")
        check_refusal(refused)
        refused["error"]["body"]["detail"]["recovery_text"] = "Try again."
        with pytest.raises(AssertionError, match="missing size advice"):
            check_refusal(refused)


def check_reopened(questions: list[str], after: Dispatch) -> None:
    # Only the reply to the inspection is new. The four earlier replies remain omitted.
    assert [m["content"] for m in after.messages if m["role"] == "assistant"] == ["Done as you asked."], "old prose came back"
    assert [m["content"] for m in after.messages if m["content"] in questions] == questions, "missing earlier request"


@pytest.mark.parametrize("byte_pressure", [False, True])
def test_restart_between_compactions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, byte_pressure: bool) -> None:
    """On restart prose stays out between the marks, and user messages return when they fit."""
    # The inspection alone pushes the request above high. With a byte cap it also displaces user messages.
    # Measured: 346,150 to 348,275 bytes work, and the temporary path stands in the request four times.
    # The guidance on encodings, columns a source names and the name discard added 758 bytes,
    # the text on files of named sources 490.
    options = {"composer_planner_max_request_bytes": 347_248} if byte_pressure else {}
    settings = settings_for(tmp_path, monkeypatch, 133_000, **options)
    with chat_server(settings, monkeypatch) as chat:
        chat.warm_up(4, 500)
        questions = chat.history[::2]
        session = chat.run.session_id
        first, pressure, _ = chat.ask("Inspect the graph.", [("get_pipeline_state", {})])
        assert all(q in [m["content"] for m in first.messages] for q in questions)
        old = call_records(chat.run.rows_from(0))[-2]["context_budget"]["shed_history_indices"]
        omitted = {2 * i for i, q in enumerate(questions) if q not in [m["content"] for m in pressure.messages]}
        assert bool(omitted) is byte_pressure
        assert omitted == set(range(0, 2 * len(omitted), 2))
        prose = set(range(1, 2 * len(questions), 2))
        assert set(old) == prose | omitted
        state = chat.run.state()
    with chat_server(settings, monkeypatch, session=session) as reopened:
        assert reopened.run.state() == state
        resumed, _ = reopened.ask("Which sources does it have?")
        check_reopened(questions, resumed)
        budget = call_records(reopened.run.rows_from(0))[-2]["context_budget"]
        assert 0.60 * 133_000 < budget["estimated_tokens_before"] < 0.85 * 133_000
        assert set(budget["shed_history_indices"]) == prose
        reopened.ask("Inspect again.", [("get_pipeline_state", {})])
        latest = call_records(reopened.run.rows_from(0))[-2]["context_budget"]
        assert set(old) < set(latest["shed_history_indices"])
        with pytest.raises(AssertionError, match="old prose came back"):
            check_reopened(questions, first)
        with pytest.raises(AssertionError, match="missing earlier request"):
            check_reopened(questions, Dispatch(resumed.surface, [m for m in resumed.messages if m["content"] != questions[0]]))


def tools(call: Dispatch) -> list[str]:
    return [m["content"] for m in call.messages if m["role"] == "tool"]


def check_both_results(call: Dispatch, result: str) -> None:
    assert tools(call) == [result, result], "incomplete inspection"


def test_large_results_survive_the_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both real graph inspections arrive intact above the high mark and leave the prompt on the following turn."""
    settings = settings_for(tmp_path, monkeypatch, 133_000)
    read: Answer = [("get_pipeline_state", {})]
    # Establish the exact bytes on the same graph with room to spare, then re-open under pressure.
    spacious = settings.model_copy(update={"composer_context_max_prompt_tokens": 200_000})
    with chat_server(spacious, monkeypatch) as baseline:
        session = baseline.run.session_id
        baseline.warm_up(2)
        _, reference, _ = baseline.ask("Inspect once.", read)
        (expected,) = tools(reference)
        assert not call_records(baseline.run.rows_from(0))[-2]["context_budget"]["shed_history_indices"]
    with chat_server(settings, monkeypatch, session=session) as chat:
        first, one, two, _ = chat.ask("Read the full graph twice and compare.", read, read)
        assert not tools(first)
        (result,) = tools(one)
        assert result == expected and len(result) > 10_000 and json.loads(result)["success"]
        check_both_results(two, result)
        records = call_records(chat.run.rows_from(0))
        for record in records[-3:-1]:
            budget = record["context_budget"]
            assert budget["estimated_tokens_after"] > 0.85 * 133_000
            assert budget["shed_history_indices"] and not budget["stubbed_tool_call_ids"]
        following, _ = chat.ask("What is the output?")
        assert not tools(following)
        changed = list(two.messages)
        index = next(i for i, m in enumerate(changed) if m["role"] == "tool")
        changed[index] = {**changed[index], "content": result[:-1]}
        with pytest.raises(AssertionError, match="incomplete inspection"):
            check_both_results(Dispatch(two.surface, changed), result)


class AdvisorModel(RecordingModel):
    """Return usage at three content bytes per token to make the next advisor price independently checkable."""

    async def __call__(self, **request: Any) -> litellm.ModelResponse:
        from litellm.types.utils import Usage

        response = await super().__call__(**request)
        if self.sent[-1].surface == "advisor":
            size = sum(len(m["content"].encode()) for m in request["messages"])
            tokens = (size + 2) // 3
            response.usage = Usage(prompt_tokens=tokens, completion_tokens=10, total_tokens=tokens + 10)
        return response


def request_price(transcript: JsonObject) -> int:
    """Tokens of one shown request with everything that is sent beside its text."""
    return len(json.dumps(next(event for event in transcript["events"] if event["authorship"] == "human"))) // 3


def check_advisor(transcript: JsonObject, earlier: list[str], limit: int) -> None:
    counts = transcript["earlier_turns_shown_by_age"]
    size = counts["request_size"]
    assert size["estimate_source"] == "advisor_call"
    assert size["declared_limit_tokens"] == limit
    shown = [event["content"] for event in transcript["events"] if event["authorship"] == "human" and "content" in event]
    assert counts["earlier_turns"] == len(earlier)
    assert counts["shown_whole_request_and_reply"] == 3
    assert counts["shown_request_only"] > 0 and counts["request_only_shortened"] == 0
    assert 1 < counts["not_shown"] == len(earlier) - len(shown)
    assert shown == earlier[counts["not_shown"] :]
    # All requests are short enough to go whole, and together fit the older-request allowance.
    # Adding the next one would leave both gap notices in place. It is as long as the ones shown,
    # with one token more for its separator, and must cost more than the remaining space.
    remaining = limit - size["estimated_prompt_tokens"]
    assert 0 <= remaining < request_price(transcript) + 2, "unnecessary omission"
    print("advisor", counts)


def test_advisor_keeps_the_longest_recent_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The advisor drops oldest requests only until its measured prompt fits, retaining all three recent exchanges."""
    # Three older requests fit and three do not, so the fixed text may grow or shrink by one request's size.
    limit = 64_800
    settings = settings_for(tmp_path, monkeypatch, limit)
    model = AdvisorModel()
    with running_app(settings, monkeypatch, model) as app:
        client, session = app.new_session()
        run = app.battery(session, {})
        run.client = client
        chat = Chat(run, model)
        chat.warm_up(10, 1600)
        review = model.sent[-1].transcript()
        earlier = chat.history[:-2:2]
        check_advisor(review, earlier, limit)
        # Drop one extra older request, updating the reported counts and price to match.
        price = request_price(review)
        counts = review["earlier_turns_shown_by_age"]
        event = next(e for e in review["events"] if e["authorship"] == "human")
        review["events"].remove(event)
        counts["shown_request_only"] -= 1
        counts["not_shown"] += 1
        counts["request_size"]["estimated_prompt_tokens"] -= price
        with pytest.raises(AssertionError, match="unnecessary omission"):
            check_advisor(review, earlier, limit)


def check_record(history: list[str], rows: list[JsonObject], sent: list[Dispatch]) -> None:
    dialogue = [row["content"] for row in rows if row["role"] in ("user", "assistant")]
    assert dialogue == history
    assert len(sent) == len(history)
    omissions = []
    for i, (dispatch, record) in enumerate(zip(sent, call_records(rows), strict=True)):
        assert record["status"] == "success"
        budget = record["context_budget"]
        if i % 2:
            assert dispatch.surface == "advisor" and budget is None
            if i > 1:
                transcript = dispatch.transcript()
                counts = transcript["earlier_turns_shown_by_age"]
                visible = [event["content"] for event in transcript["events"] if event["authorship"] == "human" and "content" in event]
                assert visible == history[: i - 1 : 2][counts["not_shown"] :]
            continue
        assert dispatch.surface == budget["surface"] == "planner"
        visible_indices: dict[int, str] = {}
        if i:
            context = json.loads(dispatch.messages[2]["content"])["conversation_context"]
            for key in ("prior_user_requests", "prior_assistant_messages"):
                for item in context[key] if key in context else ():
                    visible_indices[item["history_index"]] = item["content"]
        omitted = set(budget["shed_history_indices"])
        assert omitted <= set(range(i))
        assert visible_indices == {j: history[j] for j in range(i) if j not in omitted}, "wire disagrees with audit"
        omissions.append(len(omitted))
    assert 0 in omissions and max(omissions) > 0


def test_complete_chat_and_exact_call_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every question and reply remains stored and every planner omission index agrees exactly with the provider request."""
    settings = settings_for(tmp_path, monkeypatch, 106_000)
    with chat_server(settings, monkeypatch, graph=False) as chat:
        chat.warm_up(8, 1000)
        rows = chat.run.rows_from(0)
        check_record(chat.history, rows, chat.model.sent)
        record = call_records(rows)[-2]
        record["context_budget"]["shed_history_indices"] = []
        with pytest.raises(AssertionError, match="wire disagrees"):
            check_record(chat.history, rows, chat.model.sent)


def check_compactions(rows: list[JsonObject], questions: list[str], sent: list[Dispatch]) -> None:
    assert [r["content"] for r in rows if r["role"] == "user"] == questions
    assert len(set(questions)) == len(questions)
    most_omitted = 0
    compacted: set[int] = set()
    authored: set[int] = set()
    requests = iter(sent)
    turn = 0
    estimates, sizes = [], []
    for row in rows:
        if row["role"] == "user":
            turn += 1
        for record in call_records([row]):
            assert record["status"] == "success"
            dispatch = next(requests)
            dispatch.check_current(questions[turn - 1])
            budget = record["context_budget"]
            if dispatch.surface == "advisor":
                assert budget is None
                continue
            assert dispatch.surface == budget["surface"]
            authored.add(turn)
            estimates.append(budget["estimated_tokens_after"])
            sizes.append(budget["request_wire_bytes"])
            # The user's earlier requests fit under this limit, so none may be absent.
            retained = {m["content"] for m in dispatch.messages if m["role"] == "user"}
            assert set(questions[: turn - 1]) <= retained, "missing earlier request"
            # Count earlier replies that are newly absent from the request, never repeated omissions.
            replies = [m for m in dispatch.messages if m["role"] == "assistant" and (m["content"] or "").startswith("Done as you asked.")]
            if (omitted := turn - 1 - len(replies)) > most_omitted:
                assert len(budget["shed_history_indices"]) >= omitted
                compacted.add(turn)
                most_omitted = omitted
    assert next(requests, None) is None
    assert authored == set(range(1, len(questions) + 1))
    print(
        f"edits={turn} calls={len(sent)} first_estimate={estimates[0]} peak={max(estimates)} peak_bytes={max(sizes)} new_omissions={sorted(compacted)}"
    )
    assert len(compacted) >= 5, "fewer than five distinct compactions"


@pytest.mark.slow
def test_whole_plan_compacts_repeatedly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every edit and every earlier request reach each model call whole through at least five fresh compactions, and the graph is restored."""
    settings = settings_for(tmp_path, monkeypatch, 145_000)
    model = RecordingModel()
    with running_app(settings, monkeypatch, model) as app:
        client, session = app.new_session()
        graph = lgf.load_fixture(lgf.write_fixture(lgf.build_fixture(lgf.preset_spec("acceptance")), tmp_path / "graph"))
        setup_fixture(client, session, graph, emit=lambda *_args, **_fields: None)
        run = app.battery(session, {"first_secret": FIRST_SECRET, "second_secret": SECOND_SECRET})
        summary = run.run()
        checkpoint = run.store.read(run.name)
        assert checkpoint is not None
        assert summary["gold"] and not summary["as_found_differences"], summary
        assert summary["line"] == f"longest run in a row: {len(run.plan.edits)} of {len(run.plan.edits)}"
        run.client = client
        questions = [edit["message"] for edit in checkpoint["edits"]]
        rows = run.rows_from(0)
        check_compactions(rows, questions, model.sent)
        # One earlier request taken from the last authoring call must be noticed.
        last = next(d for d in reversed(model.sent) if d.surface != "advisor")
        whole = last.messages
        last.messages = [m for m in whole if m["content"] != questions[0]]
        with pytest.raises(AssertionError, match="missing earlier request"):
            check_compactions(rows, questions, model.sent)
        last.messages = whole
        # Restore all earlier replies on the captured authoring calls only.
        # The omission records still claim compaction, so trusting those alone fails this control.
        turn = 0
        requests = iter(model.sent)
        for row in rows:
            if row["role"] == "user":
                turn += 1
            for _ in call_records([row]):
                dispatch = next(requests)
                if dispatch.surface != "advisor":
                    dispatch.messages = [*[{"role": "assistant", "content": "Done as you asked."}] * (turn - 1), *dispatch.messages]
        with pytest.raises(AssertionError, match="fewer than five"):
            check_compactions(rows, questions, model.sent)
