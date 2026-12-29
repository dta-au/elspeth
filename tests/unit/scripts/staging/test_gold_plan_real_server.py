"""The 50-edit plan, whole, against the real web app, with only the language model stood in for.

The battery's own client signs in, sends each message and judges each turn as
it does in a live run. The app, the compose loop, the tools, the validation and
the review cards are real. ``litellm.acompletion`` is the one seam replaced:
:class:`~tests.unit.scripts.staging.guide_following_planner.Planner` gives the
tool calls, and the advisor's reviews come back clean.

So a green run says that every edit of the plan can be made with the current
tools and is judged as passed. It goes red when a tool, a plugin or a rule of
the graph changes in a way the plan does not follow. It does not say that a
model makes the change: the live battery measures that.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import litellm
import pytest
from fastapi.testclient import TestClient
from scripts.staging import composer_edit_battery as battery
from scripts.staging import large_graph_fixture as lgf
from scripts.staging.edit_plan import DEFAULT_PLAN, decision_error, decision_row, load_plan
from scripts.staging.fixture_setup import setup_fixture
from scripts.staging.opslib import AccountAuth, CheckpointStore, HttpResponse, OperationFailed, WebClient
from typer.testing import CliRunner

from elspeth.cli import app as cli
from elspeth.web import app as web_app
from elspeth.web.config import WebSettings
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.unit.scripts.staging.guide_following_planner import FIRST_SECRET, PROFILE, SECOND_SECRET, Answer, Planner

BASE = "http://127.0.0.1:8451"
MODEL = "openrouter/deepseek/deepseek-v4.1-flash"
PROVIDER_KEY = "TEST_PROVIDER_KEY"
PLUGINS = ("transform:truncate", "transform:passthrough", "source:blob_rows", "sink:database")
# The acceptance graph's shape, cut to 8 steps (3 LLM steps): the plan's changes are the same, each turn is quicker.
SMALL_GRAPH = lgf.preset_spec("acceptance", steps=8, llm_steps=3, total_prompt_bytes=30_000, large_queries=2, queries_per_llm_step=2)


class ScriptedModel:
    """``litellm.acompletion``: the queued planner answers, then a closing reply; every advisor review clean and admitted."""

    def __init__(self) -> None:
        self.answers: list[Answer] = []
        self.calls = 0

    async def __call__(self, **request: Any) -> litellm.ModelResponse:
        self.calls += 1
        response_format = request["response_format"] if "response_format" in request else None
        tool_calls = None
        if type(response_format) is dict and response_format["json_schema"]["name"].startswith("advisor_"):
            review: dict[str, Any] = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
            if response_format["json_schema"]["name"] == "advisor_end_response":
                review["publication_verdict"] = "ADMIT"
            content = json.dumps(review)
        elif self.answers:
            answer = self.answers.pop(0)
            content = ""
            tool_calls = [
                {"id": f"call-{self.calls}-{index}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
                for index, (name, arguments) in enumerate(answer(request["messages"]) if callable(answer) else answer)
            ]
        else:
            content = "Done as you asked."
        message = {"role": "assistant", "content": content, "tool_calls": tool_calls}
        return litellm.ModelResponse(
            id=f"scripted-{self.calls}",
            model=request["model"],
            choices=[{"index": 0, "finish_reason": "tool_calls" if tool_calls else "stop", "message": message}],
            usage={"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        )


class ScriptedBattery(battery.EditBattery):
    """The battery, telling the scripted model which edit the message it is about to send belongs to."""

    model: ScriptedModel

    def send(self, operation_id: str, state_id: str, message: str) -> dict[str, Any]:
        checkpoint = self.store.read(self.name)
        assert checkpoint is not None
        edit = next(item for item in checkpoint["edits"] if item["applicable"] and item["message"] == message)
        planner = Planner(
            session_id=self.session_id,
            state=self.state(),
            baseline=checkpoint["baseline"],
            files={item["filename"]: item["id"] for item in self.session_files()},
            targets=checkpoint["targets"]["resolved"],
            read_file=lambda file_id: self.read_text({"blob_ref": file_id}),
        )
        self.model.answers = planner.answers(edit["id"])
        return super().send(operation_id, state_id, message)


class Deployment:
    """A running app with one signed-in user, whose session holds the small acceptance graph."""

    def __init__(self, server: TestClient, model: ScriptedModel, tmp_path: Path) -> None:
        self.server = server
        self.model = model
        self.tmp_path = tmp_path

    def send(self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        response = self.server.request(method, url.removeprefix(BASE), headers=dict(headers), content=body)
        return HttpResponse(status=response.status_code, body=response.content, headers=dict(response.headers))

    def client(self, username: str) -> WebClient:
        login = self.server.post("/api/auth/login", json={"username": username, "password": "test-password"})
        assert login.status_code == 200, login.text
        client = WebClient(BASE, transport=self.send)
        client.use_token(login.json()["access_token"])
        return client

    def session_with_the_graph(self) -> str:
        client, session = self.new_session()
        graph = lgf.load_fixture(lgf.write_fixture(lgf.build_fixture(SMALL_GRAPH), self.tmp_path / "graph"))
        setup_fixture(client, session, graph, emit=lambda *_args, **_fields: None)
        return session

    def new_session(self) -> tuple[WebClient, str]:
        admin, user = self.client("admin"), self.client("tester")
        identity = user.get_json("/api/auth/me")["user_id"]
        admin.post_json("/api/auth/admin/roles", {"identity_id": identity, "role": "user", "note": "test"})
        client = self.client("tester")
        session: str = client.post_json("/api/sessions", {"title": "battery"})["id"]
        return client, session

    def battery(self, session_id: str, overrides: Mapping[str, str]) -> ScriptedBattery:
        run = ScriptedBattery(
            client=WebClient(BASE, transport=self.send),
            auth=AccountAuth(username="tester", password_env="TEST_BATTERY_PASSWORD"),
            store=CheckpointStore(self.tmp_path / "checkpoints"),
            session_id=session_id,
            attempt="1",
            plan=load_plan(DEFAULT_PLAN),
            overrides=overrides,
            poll_seconds=0.05,
            settle_reads=100,
        )
        run.model = self.model
        return run


@pytest.fixture
def plugins() -> tuple[str, ...]:
    return PLUGINS


def server_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: tuple[str, ...], **overrides: Any) -> WebSettings:
    # The working directory is empty, so neither the command line nor the app finds a .env file.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", secrets.token_urlsafe(40))
    monkeypatch.setenv("TEST_BATTERY_PASSWORD", "test-password")
    # Composer checks its own provider setting before dispatching to the scripted model.
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-composer-key")
    monkeypatch.setenv(PROVIDER_KEY, "invented-provider-key")
    # Without a key for its model the server refuses every turn.
    monkeypatch.setenv("OPENROUTER_API_KEY", "invented-composer-key")
    for name in (FIRST_SECRET, SECOND_SECRET):
        monkeypatch.setenv(name, f"postgresql+psycopg://writer:invented@database.invalid/{name.lower()}")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    runner = CliRunner()
    for arguments, answers in (
        (["add", "admin"], "test-password\ntest-password\n"),
        (["add", "tester"], "test-password\ntest-password\n"),
        (["bootstrap-admin", "local", "admin", "--note", "test"], None),
    ):
        result = runner.invoke(cli, ["composer", "users", *arguments, "--data-dir", str(data_dir)], input=answers)
        assert result.exit_code == 0, result.output
    settings = WebSettings.model_validate(
        {
            "data_dir": data_dir,
            "secret_key": secrets.token_urlsafe(48),
            "shareable_link_signing_key": secrets.token_bytes(32),
            "composer_prompt_guard_mode": "debug-when-unconfigured",
            "composer_model": MODEL,
            "composer_advisor_model": MODEL,
            "composer_allow_same_advisor_model": True,
            "composer_max_composition_turns": 10,
            "composer_max_discovery_turns": 24,
            "composer_timeout_seconds": 600.0,
            "composer_rate_limit_per_minute": 1000,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_boot_probe_enabled": False,
            "llm_profiles": {
                PROFILE: {
                    "provider": "openrouter",
                    "model": MODEL.removeprefix("openrouter/"),
                    "credential_scope": "server",
                    "credential_ref": PROVIDER_KEY,
                }
            },
            "default_llm_profile": PROFILE,
            "plugin_allowlist": plugins,
            "server_secret_allowlist": (PROVIDER_KEY, FIRST_SECRET, SECOND_SECRET),
            "secret_wiring_allowlist": [
                {"secret": name, "component_type": "sink", "plugin": "database", "option_key": "url"}
                for name in (FIRST_SECRET, SECOND_SECRET)
            ],
            **overrides,
        }
    )

    async def no_live_price_list(**_request: object) -> bool:
        return False

    monkeypatch.setattr(web_app, "prime_openrouter_catalog_from_live", no_live_price_list)
    return settings


@contextmanager
def running_app(settings: WebSettings, monkeypatch: pytest.MonkeyPatch, model: ScriptedModel) -> Iterator[Deployment]:
    monkeypatch.setattr(litellm, "acompletion", model)
    app = web_app.create_app(settings, process_watchdog_factory=OwnedTestProcessWatchdog)
    with TestClient(app, base_url=BASE) as server:
        try:
            yield Deployment(server, model, settings.data_dir.parent)
        finally:
            # A terminal operation can be readable before its worker releases the lease.
            assert server.portal is not None
            server.portal.call(app.state.composer_async_worker.run_until_idle)


@pytest.fixture
def deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: tuple[str, ...]) -> Iterator[Deployment]:
    with running_app(server_settings(tmp_path, monkeypatch, plugins), monkeypatch, ScriptedModel()) as app:
        yield app


def test_every_edit_of_the_plan_passes_in_a_row_with_the_current_tools(deployment: Deployment) -> None:
    run = deployment.battery(deployment.session_with_the_graph(), {"first_secret": FIRST_SECRET, "second_secret": SECOND_SECRET})
    summary = run.run()
    checkpoint = run.store.read(run.name)
    assert checkpoint is not None
    assert [(result["id"], result["findings"]) for result in checkpoint["results"] if result["findings"]] == []
    assert summary["line"] == f"longest run in a row: {len(run.plan.edits)} of {len(run.plan.edits)}"
    assert summary["gold"] is True
    assert summary["as_found_differences"] == []
    # The new LLM step opened two cards, its prompt and the decision about a shield, and both were approved.
    note = next(result for result in checkpoint["results"] if result["id"] == "insert-note")
    assert {card["kind"] for card in note["approvals"]} == {"llm_prompt_template", "pipeline_decision"}
    # set_pipeline rebuilds the whole pipeline, so the plan forbids it; every other editing tool made a change.
    assert summary["tool_coverage"]["not_used"] == ["set_pipeline"]
    assert summary["byte_exact"]["edits_checked"] == summary["byte_exact"]["exact"] == 3


@pytest.mark.parametrize("plugins", [("transform:truncate", "transform:passthrough")])
def test_a_server_without_a_plugin_the_plan_adds_is_refused_before_the_first_message(deployment: Deployment) -> None:
    run = deployment.battery(deployment.session_with_the_graph(), {})
    calls = deployment.model.calls
    with pytest.raises(OperationFailed, match="does not offer: source:blob_rows"):
        run.run()
    assert deployment.model.calls == calls
    assert run.store.read(run.name) is None


def test_only_a_decision_the_plan_lists_is_the_plans_own() -> None:
    listed = {"decisions": ["prompt_injection_shield_recommendation"]}

    def key(kind: str, term: str) -> str:
        return json.dumps(["interpretation_review_pending", "step", f"{kind} review pending for transform 'step': {term}"])

    shield = key("pipeline_decision", "prompt_injection_shield_recommendation")
    assert decision_error(listed, shield)
    assert not decision_error({}, shield)
    assert not decision_error(listed, key("pipeline_decision", "gate_condition_authored"))
    assert not decision_error(listed, key("llm_prompt_template", "llm_prompt_template:step"))

    def view(term: str) -> dict[str, Any]:
        row = {"kind": "pipeline_decision", "user_term": term, "status": "pending"}
        return {"nodes": {"step": {"options": {"interpretation_requirements": {"id=row": row}, "schema": {}}}}}

    path = "/nodes/step/options/interpretation_requirements/id=row"
    before: dict[str, Any] = {"nodes": {"step": {"options": {"schema": {}}}}}
    assert decision_row(listed, before, view("prompt_injection_shield_recommendation"), path)
    assert not decision_row({}, before, view("prompt_injection_shield_recommendation"), path)
    assert not decision_row(listed, before, view("gate_condition_authored"), path)
    assert not decision_row(listed, before, view("prompt_injection_shield_recommendation"), "/nodes/step/options/schema/mode")
