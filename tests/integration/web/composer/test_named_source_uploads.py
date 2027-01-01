"""Two independent uploads through chat. Only provider answers are scripted."""

import asyncio
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import litellm
import pytest
import pytest_asyncio
import yaml
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from elspeth.web.app import create_app
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.service import ComposerAvailability
from elspeth.web.config import WebSettings
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.composer_operations import (
    SettledComposerOperation,
    current_head_state_id,
    message_body,
    settle_composer_operation,
)

pytestmark = pytest.mark.asyncio
PROPOSAL_EVENTS = {"proposal.created", "proposal.accepted", "proposal.rejected"}

PAIR = "put these two together"
FIRST = "Use orders.csv only. Read it through a queue named inbound, pass the rows through unchanged and write processed.jsonl."
MORE = "Keep orders.csv. Add refunds.csv as a separate CSV input named refunds feeding the same inbound queue. Keep all rows."
FILES = {"orders": b"item,kind\nA,order\nB,order\n", "refunds": b"kind,item\nrefund,C\nrefund,D\n"}
FIXTURE = Path(__file__).resolve().parents[4] / "evals/composer-parity/fixtures/multi_source_queue.json"
EMIT = "emit_pipeline_proposal"
READ = ("get_pipeline_state", {"component": "set_pipeline_arguments"})
LIST = ("list_blobs", {})
ONLY = "Only orders.csv is connected. Refunds still needs to be added."


class Script:
    def __init__(self):
        self.actions = []
        self.offers = []
        self.answers = {}
        self.sent = []
        self.reply = "Done."

    async def respond(self, **kw):
        tools = {t["function"]["name"] for t in kw.get("tools") or ()}
        message = {"role": "assistant", "content": self.reply}
        fmt = kw.get("response_format") or {}
        schema = fmt.get("json_schema", {}).get("name", "")
        if schema in {"advisor_checkpoint_response", "advisor_end_response", "advisor_abandonment_response"} or (
            not tools and kw["model"] == "anthropic/claude-sonnet-4-6"
        ):
            verdict = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
            if schema == "advisor_end_response":
                verdict["publication_verdict"] = "ADMIT"
            message["content"] = json.dumps(verdict)
        else:
            self.offers.append(tools)
            for msg in kw["messages"]:
                if (
                    msg["role"] == "tool"
                    and msg["tool_call_id"] in {key for key, _, _ in self.sent}
                    and msg["tool_call_id"] not in self.answers
                ):
                    self.answers[msg["tool_call_id"]] = msg["content"]
            if tools and self.actions:
                action = self.actions.pop(0)
                if callable(action):
                    action = action(self)
                    message["content"] = self.reply
                if action is not None:
                    name, args = action
                    call_id = "case_" + uuid4().hex
                    self.sent.append((call_id, name, name in tools))
                    wire = {"pipeline": args} if name in (EMIT, "set_pipeline") else args
                    fn = {"name": name, "arguments": json.dumps(wire)}
                    message = {
                        "role": "assistant",
                        "content": self.reply if self.reply == ONLY and name == EMIT else None,
                        "tool_calls": [{"type": "function", "id": call_id, "function": fn}],
                    }
        return litellm.ModelResponse(
            model=kw["model"],
            choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )

    def result(self, name):
        [call_id] = [key for key, tool, _ in self.sent if tool == name]
        assert call_id in self.answers, (name, self.sent, self.answers)
        return json.loads(self.answers[call_id])


@pytest_asyncio.fixture
async def chat(tmp_path, monkeypatch, request, dotenv_free_environment, clean_provider_environment):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    for name in ("blobs", "outputs", "runs", "payloads"):
        (tmp_path / name).mkdir(mode=0o700)
    remote = request.node.name == "test_two_remote"
    settings = WebSettings(
        data_dir=tmp_path,
        session_db_url=f"sqlite:///{tmp_path}/sessions.sqlite3",
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_boot_probe_enabled=False,
        composer_strict_tools="off",
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=100,
        shareable_link_signing_key=bytes(32),
        plugin_allowlist=("transform:passthrough", "source:aws_s3") if remote else ("transform:passthrough", "transform:truncate"),
        deployment_aws_region="ap-southeast-2" if remote else None,
        aws_s3_source_profiles=[{"alias": "files", "bucket": "operator-input"}] if remote else [],
    )
    script = Script()
    monkeypatch.setattr(litellm, "acompletion", script.respond)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kw: ComposerAvailability(available=True, model=kw["model"], provider="test"),
    )
    # No external calls, including a live S3 client during remote preflight.
    if remote:
        from elspeth.plugins.sources import aws_s3_source

        def unexpected_read(*args, **kwargs):
            pytest.fail("A graph-only proposal tried to read S3")

        monkeypatch.setattr(aws_s3_source, "_download_s3_object", unexpected_read)
    app = create_app(settings=settings)
    app.state.auth_provider.create_user("testuser", "testpass123", display_name="Test User")
    wire_test_pipeline_user_authority(app, identity_id="testuser", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        response = await client.post("/api/sessions", json={"title": "Orders and refunds"})
        response.raise_for_status()
        yield Chat(app, client, response.json()["id"], tmp_path, script)


class Chat:
    def __init__(self, app, client, sid, folder, script):
        self.app = app
        self.client = client
        self.sessions = app.state.session_service
        self.sid = sid
        self.url = "/api/sessions/" + sid
        self.folder = folder
        self.output = folder / "outputs" / sid / "processed.jsonl"
        self.output.parent.mkdir(exist_ok=True, parents=True)
        self.script = script
        self.ids = {}

    async def upload(self, *names):
        for name in names:
            response = await self.client.post(self.url + "/blobs", files={"file": (name + ".csv", FILES[name], "text/csv")})
            assert response.status_code == 201, response.text
            blob = response.json()
            assert blob["status"] == "ready" and blob["content_hash"] == sha256(FILES[name]).hexdigest()
            self.ids[name] = blob["id"]

    async def get(self, path):
        response = await self.client.get(self.url + path)
        response.raise_for_status()
        return response.json()

    async def head(self, sid=None):
        record = await self.sessions.get_current_state(UUID(sid or self.sid))
        return state_from_record(record) if record is not None else None

    def graph(self, *, single=False, remote=False):
        doc = json.loads(FIXTURE.read_text())["canonical_arguments"]
        doc["outputs"][0]["options"].update(path=str(self.output), format="jsonl", collision_policy="fail_if_exists")
        if single:
            doc["source"] = doc.pop("sources")["orders"]
            doc["metadata"] = {"name": "Orders", "description": ONLY if len(self.ids) > 1 else "Orders only."}
            items = [("orders", doc["source"])]
        else:
            items = doc["sources"].items()
        for name, source in items:
            source["plugin"] = "csv"
            source["options"] = {"schema": {"mode": "observed"}}
            if remote:
                source["plugin"] = "aws_s3"
                source["options"].update(profile="files", key=name + ".csv", format="csv")
            else:
                source["blob_id"] = self.ids[name]
        return doc

    async def answer(self, text, *actions, reply="Done."):
        self.script.actions = list(actions)
        self.script.sent.clear()
        self.script.offers.clear()
        self.script.answers.clear()
        self.script.reply = reply
        body = message_body(text, state_id=await current_head_state_id(self.client, self.sid))
        submitted = await self.client.post(self.url + "/messages", json=body)
        assert submitted.status_code == 202, submitted.text
        final = await settle_composer_operation(self.client, session_id=self.sid, operation_id=body["operation_id"], timeout_seconds=110)
        op = SettledComposerOperation(submitted, final)
        done = final.json()["status"] == "completed"
        answer = op.result()["message"]["content"] if done else op.error()
        return done, answer

    async def wait_for_release(self):
        # Separate sessions per case. No other writer until this turn's close.
        holder = self.sessions.session_operation_authority.unreleased_holder
        async with asyncio.timeout(60):
            while await asyncio.to_thread(holder, UUID(self.sid)) is not None:
                await asyncio.sleep(0.01)

    async def send(self, text, *actions, reply="Done."):
        done, answer = await self.answer(text, *actions, reply=reply)
        await self.wait_for_release()
        state = await self.get("/state")
        pending = await self.get("/proposals?status=pending")
        cards = (await self.get("/interpretations?status=pending"))["events"]
        assert self.script.sent and all(offered for _, _, offered in self.script.sent), self.script.sent
        if actions[0] == LIST:
            inventory = self.script.result("list_blobs")
            assert inventory["success"] and set(self.ids.values()) <= {item["id"] for item in inventory["data"]}
        return done, answer, state, pending, cards

    async def check_inputs(self, ids):
        state = await self.head()
        assert state is not None
        assert {k: v.options["blob_ref"] for k, v in state.sources.items()} == ids
        assert list(state.sources) == list(ids)
        assert all(v.plugin == "csv" and v.on_success == "inbound" for v in state.sources.values())
        assert state.validate().is_valid, state.validate().errors

    async def run(self, names):
        started = await self.client.post(self.url + "/execute")
        assert started.status_code == 202, started.text
        async with asyncio.timeout(120):
            while True:
                result = await self.client.get("/api/runs/" + started.json()["run_id"])
                result.raise_for_status()
                status = result.json()
                if status["status"] in SESSION_TERMINAL_RUN_STATUS_VALUES:
                    break
                await asyncio.sleep(0.1)
        assert status["status"] == "completed", status
        rows = [json.loads(line) for line in self.output.read_text().splitlines()]
        expected = [
            dict(zip(FILES[name].decode().splitlines()[0].split(","), line.split(","), strict=True))
            for name in names
            for line in FILES[name].decode().splitlines()[1:]
        ]
        assert sorted(rows, key=lambda row: row["item"]) == sorted(expected, key=lambda row: row["item"])


def attempts(chat):
    first = chat.graph()
    stripped = deepcopy(first)
    for source in stripped["sources"].values():
        del source["blob_id"]
    paths = deepcopy(stripped)
    for name, source in paths["sources"].items():
        source["options"]["path"] = str(chat.folder / "blobs" / chat.sid / (chat.ids[name] + "_" + name + ".csv"))
    mixed = deepcopy(first)
    mixed["source"] = mixed["sources"].pop("orders")
    return [(EMIT, candidate) for candidate in (first, stripped, paths, mixed)]


async def assert_held(chat, proposal, name):
    blob = chat.ids[name]
    held = await chat.client.delete(chat.url + "/blobs/" + blob)
    assert held.status_code == 409, held.text
    detail = held.json()["detail"]
    assert proposal["id"] in detail and blob in detail
    assert (await chat.get("/blobs/" + blob))["status"] == "ready"
    assert [p["id"] for p in await chat.get("/proposals?status=pending")] == [proposal["id"]]


async def test_single_card_holds_only_its_input(chat):
    pref = await chat.client.patch(chat.url + "/composer/preferences", json={"trust_mode": "explicit_approve", "density_default": "high"})
    pref.raise_for_status()
    await chat.upload(*FILES)
    done, answer, state, pending, cards = await chat.send(FIRST, LIST, (EMIT, chat.graph(single=True)))
    assert done and state is None and not cards and len(pending) == 1, answer
    await assert_held(chat, pending[0], "orders")
    removed = await chat.client.delete(chat.url + "/blobs/" + chat.ids["refunds"])
    assert removed.status_code == 204, removed.text


@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_one_message(chat, mode):
    pref = await chat.client.patch(chat.url + "/composer/preferences", json={"trust_mode": mode, "density_default": "high"})
    pref.raise_for_status()
    await chat.upload(*FILES)
    assert await chat.head() is None
    steps = [LIST, *(("inspect_source", {"blob_id": blob}) for blob in chat.ids.values()), *attempts(chat)]
    done, answer, state, pending, cards = await chat.send(PAIR, *steps, reply="I could not connect both files.")
    assert all("set_source_from_blob" not in tools for tools in chat.script.offers)
    sent = [key for key, tool, _ in chat.script.sent if tool == EMIT]
    assert done and (state or pending), ("No pipeline or approval for two uploads", answer, chat.script.answers)
    assert len(sent) == 1, "The first valid pair should be accepted without repair"
    assert not cards
    if mode == "explicit_approve":
        assert state is None
        [proposal] = pending
        assert proposal["declared_order"]["sources"] == list(FILES)
        assert proposal["tool_name"] == "set_pipeline"
        assert proposal["pipeline_metadata"]["repair_count"] == 0
        for name, blob in chat.ids.items():
            assert proposal["arguments_redacted_json"]["sources"][name]["blob_id"] == blob
            await assert_held(chat, proposal, name)
        accepted = await chat.client.post(
            chat.url + "/proposals/" + proposal["id"] + "/accept",
            json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]},
        )
        assert accepted.status_code == 200 and accepted.json()["status"] == "committed", accepted.text
    else:
        assert not pending
    events = [e["event_type"] for e in await chat.get("/proposal-events") if e["event_type"] in PROPOSAL_EVENTS]
    assert sorted(events) == ["proposal.accepted", "proposal.created"]
    await chat.check_inputs(chat.ids)
    await chat.run(FILES)


@pytest.mark.parametrize(
    "variant,code",
    [("paths", "source_path_policy_invalid"), ("mixed", "canonical_schema"), ("yaml", "canonical_schema"), ("inline", "canonical_schema")],
)
async def test_closed_alternatives(chat, variant, code):
    """The file selector belongs on the input and the root forms remain exclusive."""
    await chat.upload(*FILES)
    _, (_, bare), (_, paths), (_, mixed) = attempts(chat)
    inline = deepcopy(bare)
    inline["sources"]["refunds"]["inline_blob"] = None
    document = {"paths": paths, "mixed": mixed, "yaml": {**bare, "source_blob_ids": chat.ids}, "inline": inline}[variant]
    done, answer, state, pending, cards = await chat.send(
        PAIR, LIST, (EMIT, document), reply="I cannot use this form to connect the two files."
    )
    assert state is None and not pending and not cards and await chat.head() is None, answer
    feedback = chat.script.result(EMIT)
    assert not feedback["success"] and code in {e["error_code"] for e in feedback["validation"]["errors"]}, feedback
    assert done, answer


@pytest.mark.parametrize("single", [True, False], ids=["single_control", "second"])
@pytest.mark.parametrize("reason", ["plugin_options_invalid", "source_blob_unavailable"])
async def test_rejected_second(chat, single, reason):
    await chat.upload(*FILES)
    # Invalid CSV options are a binding refusal. A row rejected at run time is a different case.
    graph = chat.graph(single=single)
    target = graph["source"] if single else graph["sources"]["refunds"]
    if reason == "plugin_options_invalid":
        target["options"]["delimiter"] = "||"
    else:
        # The proposal uses a real selector from before the person removed the file.
        removed = await chat.client.delete(chat.url + "/blobs/" + target["blob_id"])
        assert removed.status_code == 204, removed.text
        del chat.ids["orders" if single else "refunds"]

    def report_failure(script):
        # Use only the attribution that the planner actually received.
        error = script.result(EMIT)["validation"]["errors"][0]
        script.reply = f"I could not connect {error['component']}. Please check this input."

    done, answer, state, pending, cards = await chat.send(FIRST if single else PAIR, LIST, (EMIT, graph), report_failure)
    assert done, answer
    assert state is None and not pending and not cards and await chat.head() is None
    assert await chat.get("/proposals") == []
    assert not [e for e in await chat.get("/proposal-events") if e["event_type"] in PROPOSAL_EVENTS]
    for blob in chat.ids.values():
        assert (await chat.get("/blobs/" + blob))["status"] == "ready"
    feedback = chat.script.result(EMIT)
    component = "source" if single else "source:refunds"
    assert not feedback["success"] and any(
        error["error_code"] == reason and error["component"] == component for error in feedback["validation"]["errors"]
    ), feedback
    assert feedback["validation"]["errors"][0]["component"] == component
    assert answer == f"I could not connect {component}. Please check this input."


async def first_file(chat, both=False):
    await chat.upload(*(FILES if both else ("orders",)))
    done, answer, state, pending, _ = await chat.send(
        PAIR if both else FIRST, LIST, (EMIT, chat.graph(single=True)), reply=ONLY if both else "Orders only."
    )
    assert done and state and not pending, answer
    await chat.check_inputs({"source": chat.ids["orders"]})
    if both:
        assert state["metadata"]["description"] == ONLY


async def add_refunds(chat, both=False):
    await first_file(chat, both)
    if not both:
        await chat.upload("refunds")
    add = {"source_name": "refunds", **chat.graph()["sources"]["refunds"]}
    patch = {"source_name": "refunds", "patch": {"delimiter": ","}}
    done, answer, state, pending, _ = await chat.send(
        MORE + " Set the refunds delimiter explicitly to a comma.",
        LIST,
        ("set_source_from_blob", add),
        ("patch_source_options", patch),
        reply="Both inputs feed inbound.",
    )
    assert done and state and not pending, answer
    for name in ("set_source_from_blob", "patch_source_options"):
        result = chat.script.result(name)
        assert result["success"], result
    await chat.check_inputs({"source": chat.ids["orders"], "refunds": chat.ids["refunds"]})
    assert (await chat.head()).sources["refunds"].options["delimiter"] == ","


async def test_one_file(chat):
    await first_file(chat)
    await chat.run(["orders"])


@pytest.mark.parametrize("both", [False, True], ids=["upload_later", "both_up_front"])
async def test_next_message(chat, both):
    await add_refunds(chat, both)
    await chat.run(FILES)


async def test_reopen_fork_export(chat):
    await add_refunds(chat)
    before = await chat.head()
    view = await chat.get("/state")
    assert view["declared_order"]["sources"] == ["source", "refunds"]
    assert set(view["sources"]) == set(before.sources)
    download = await chat.get("/state/yaml")
    assert download["redaction"]["blob_linked_sources"] == ["refunds", "source"]
    exported = download["yaml"]
    doc = yaml.safe_load(exported)
    assert list(doc["sources"]) == ["source", "refunds"]
    for key in before.sources:
        assert doc["sources"][key]["on_success"] == "inbound"
    assert all(value not in exported for value in chat.ids.values())
    assert str(chat.folder) not in exported
    done, answer, _, _, _ = await chat.send(
        "Show the two sources without editing.",
        ("get_pipeline_state", {"component": "source"}),
        reply="There are two CSV sources.",
    )
    assert done and chat.script.result("get_pipeline_state")["success"], answer
    history = await chat.sessions.get_messages(UUID(chat.sid), limit=None)
    point = [m for m in history if m.role == "user" and str(m.composition_state_id) == view["id"]][-1]
    body = {"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Keep both inputs."}
    response = await chat.client.post(chat.url + "/fork", json=body)
    assert response.status_code == 201, response.text
    sid = response.json()["session_id"]
    child = await chat.head(sid)
    assert list(child.sources) == list(before.sources)
    for key, original in before.sources.items():
        source = child.sources[key]
        assert source.options["blob_ref"] not in chat.ids.values()
        assert source.options["path"] != original.options["path"]
        copied = await chat.client.get(f"/api/sessions/{sid}/blobs/{source.options['blob_ref']}/content")
        assert copied.status_code == 200 and copied.content == FILES["orders" if key == "source" else key]
    assert composition_content_hash(await chat.head()) == composition_content_hash(before)


@pytest.mark.parametrize("edit", [False, True], ids=["resend", "edit"])
async def test_full_document(chat, edit):
    await add_refunds(chat)
    before = await chat.head()

    def resend(script):
        response = script.result("get_pipeline_state")
        if not response["success"]:
            script.reply = "I could not read the complete pipeline."
            return None
        document = response["data"]
        if edit:
            document["metadata"]["name"] = "Net transactions"
        return "set_pipeline", document

    text = "Rebuild the whole pipeline from its exact arguments, preserving both files and all steps."
    done, answer, _, pending, _ = await chat.send(
        text + (" Name it Net transactions." if edit else ""), READ, resend, reply="I checked both inputs."
    )
    result = chat.script.result("get_pipeline_state")
    assert result["success"], result
    assert done and not pending, answer
    sources = result["data"]["sources"]
    expected = {"source": chat.ids["orders"], "refunds": chat.ids["refunds"]}
    assert list(sources) == list(expected)
    assert {key: source["blob_id"] for key, source in sources.items()} == expected
    assert all("path" not in source["options"] and "blob_ref" not in source["options"] for source in sources.values())
    assert chat.script.result("set_pipeline")["success"]
    await chat.check_inputs(expected)
    after = await chat.head()
    if edit:
        assert after.metadata.name == "Net transactions"
        assert (
            after.sources == before.sources
            and after.nodes == before.nodes
            and after.outputs == before.outputs
            and after.edges == before.edges
        )
    else:
        assert composition_content_hash(after) == composition_content_hash(before)
    await chat.run(FILES)


async def invent_csv(chat, name, rows):
    filename = "sample-" + name + ".csv"
    done, answer, _, pending, _ = await chat.send(
        f"Invent two sample {name} rows and save them in {filename}. Leave the pipeline alone for now.",
        ("create_blob", {"filename": filename, "mime_type": "text/csv", "content": rows.decode()}),
        reply=f"I generated {filename}.",
    )
    assert done and not pending, answer
    result = chat.script.result("create_blob")
    assert result["success"], result
    blob = result["data"]["blob_id"]
    record = await chat.get("/blobs/" + blob)
    assert record["creation_modality"] == "llm_generated" and record["content_hash"] == sha256(rows).hexdigest()
    chat.ids[name] = blob


@pytest.mark.parametrize("whole", [False, True], ids=["narrow_control", "whole"])
@pytest.mark.parametrize("two_generated", [False, True], ids=["mixed", "independent"])
async def test_file_reviews(chat, whole, two_generated):
    # The existing graph offers create_blob. Each file is created by the real writer.
    await first_file(chat)
    generated = {"refunds": FILES["refunds"]}
    if two_generated:
        generated["orders"] = b"kind,item\norder,A\norder,B\n"
    for name, data in generated.items():
        await invent_csv(chat, name, data)

    graph = chat.graph()
    names = {"orders": "orders" if whole else "source", "refunds": "refunds"}
    if whole:
        pref = await chat.client.patch(
            chat.url + "/composer/preferences", json={"trust_mode": "explicit_approve", "density_default": "high"}
        )
        pref.raise_for_status()
        done, answer, _, pending, _ = await chat.send(
            "Replace the whole pipeline with the two CSV inputs orders and refunds feeding inbound. Use the generated files where present.",
            LIST,
            ("set_pipeline", graph),
            reply="Please review the generated rows.",
        )
        assert done and len(pending) == 1, (answer, chat.script.answers)
        [proposal] = pending
        assert proposal["declared_order"]["sources"] == list(names)
        accepted_proposal = await chat.client.post(
            chat.url + "/proposals/" + proposal["id"] + "/accept",
            json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]},
        )
        assert accepted_proposal.status_code == 200 and accepted_proposal.json()["status"] == "committed", accepted_proposal.text
    else:
        for name in generated:
            args = {"source_name": names[name], **graph["sources"][name]}
            done, answer, _, pending, _ = await chat.send(
                f"Connect sample-{name}.csv as {names[name]} to inbound.",
                LIST,
                ("set_source_from_blob", args),
                reply="Please review the generated rows.",
            )
            assert done and not pending, answer
            assert (await chat.head()).sources[names[name]].options["blob_ref"] == chat.ids[name]

    component = {key: "source" if value == "source" else "source:" + value for key, value in names.items()}
    accepted = {}
    for next_name in [*generated, None]:
        head = await chat.head()
        assert {k: v.options["blob_ref"] for k, v in head.sources.items()} == {names[k]: v for k, v in chat.ids.items()}
        cards = (await chat.get("/interpretations?status=pending"))["events"]
        remaining = set(generated) - accepted.keys()
        assert len(cards) == len(remaining)
        assert {card["affected_node_id"] for card in cards} == {component[k] for k in remaining}
        for key, source_name in names.items():
            options = head.sources[source_name].options
            if key not in generated:
                assert "source_authoring" not in options
                continue
            stamp = options["source_authoring"]
            assert stamp["content_hash"] == sha256(generated[key]).hexdigest()
            assert stamp["review_event_id"] == accepted.get(key)
        checked = await chat.client.post(chat.url + "/validate")
        assert checked.status_code == 200 and checked.json()["readiness"]["execution_ready"] == (not remaining), checked.text
        if next_name is None:
            break
        [card] = [row for row in cards if row["affected_node_id"] == component[next_name]]
        assert card["kind"] == "invented_source" and card["llm_draft"] == generated[next_name].decode()
        resolved = await chat.client.post(chat.url + "/interpretations/" + card["id"] + "/resolve", json={"choice": "accepted_as_drafted"})
        assert resolved.status_code == 200, resolved.text
        accepted[next_name] = card["id"]
    await chat.run(FILES)


async def test_two_remote(chat):
    # Proposal only. No S3 execution or read.
    pref = await chat.client.patch(chat.url + "/composer/preferences", json={"trust_mode": "explicit_approve", "density_default": "high"})
    pref.raise_for_status()
    done, answer, state, pending, _ = await chat.send(
        "Put orders.csv and refunds.csv from the files profile together.", (EMIT, chat.graph(remote=True))
    )
    assert done and state is None and len(pending) == 1, answer
    proposal = pending[0]
    assert proposal["declared_order"]["sources"] == list(FILES)
    assert proposal["pipeline_metadata"]["repair_count"] == 0
    accepted = await chat.client.post(
        chat.url + "/proposals/" + proposal["id"] + "/accept",
        json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]},
    )
    assert accepted.status_code == 200, accepted.text
    state = await chat.head()
    assert list(state.sources) == list(FILES)
    for key, source in state.sources.items():
        assert source.plugin == "aws_s3" and source.options["key"] == key + ".csv"
