"""One SDK conversation. Check every transition before comparing any recording."""

import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from mcp.types import JSONRPCResponse, TextContent

from elspeth.composer_mcp import server, session
from elspeth.composer_mcp.audit import verify_events_sidecar_integrity
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.web.composer.state import CompositionState
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.tool_contracts.test_contracts import HERE, REDACTED, Row
from tests.unit.web.composer.tool_dictionary import blocks
from tests.unit.web.composer.tool_dictionary import mcp_cases as mcp
from tests.unit.web.composer.tool_dictionary.observations import _json
from tests.unit.web.composer.tool_dictionary.reference_sentences import sentences
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import _unique_json_object

NEW, SAVE, LOAD, LIST, DELETE, YAML = TOOLS = (
    "new_session",
    "save_session",
    "load_session",
    "list_sessions",
    "delete_session",
    "generate_yaml",
)
A, B, GRAPH, BAD, MISSING = ("a" * 12, "b" * 12, "012345abcdef", "d" * 12, "0" * 12)
OTHER = "999999999999"
DEFAULT = "Untitled Pipeline"


def empty(name: str = DEFAULT, version: int = 1) -> Row:
    return {"version": version, "metadata": {"name": name, "description": ""}, "sources": {}, "nodes": [], "edges": [], "outputs": []}


def graph() -> Row:
    schema = {"mode": "observed"}
    source = {
        "plugin": "text",
        "on_success": "mapper_in",
        "options": {"path": "in.txt", "column": "text", "schema": schema},
        "on_validation_failure": "discard",
    }
    options = {"schema": dict(schema, guaranteed_fields=["text"], required_fields=["text"]), "mapping": {"text": "body"}}
    node = {
        "id": "map_body",
        "node_type": "transform",
        "plugin": "field_mapper",
        "input": "mapper_in",
        "on_success": "main",
        "on_error": "discard",
        "options": options,
    }
    sink = {"path": "out.csv", "schema": dict(schema, required_fields=["body"]), "mode": "write", "collision_policy": "auto_increment"}
    output = {"name": "main", "plugin": "csv", "options": sink, "on_write_failure": "discard"}
    spare = dict(output, name="spare", options=dict(sink, path="spare.csv"))
    return empty("Mail", 7) | {"sources": {"inbox": source}, "nodes": [node], "outputs": [output, spare]}


def check_yaml(draft: Row, wire: Row) -> None:
    public = deepcopy(draft)
    source = public["sources"]["inbox"]
    (sink,) = public["outputs"]
    del source["options"]["path"], sink["options"]["path"]
    assert wire["state"] == public
    # The unsaved mapper has no open decisions. The separate list still travels with the YAML.
    assert wire["open_decisions"] == []
    settings = load_settings_from_yaml_string(wire["data"])
    (node,) = public["nodes"]
    source["options"]["on_validation_failure"] = source.pop("on_validation_failure")
    node["name"] = node.pop("id")
    assert node.pop("node_type") == "transform"
    expected = {"sources": {"inbox": source}, "transforms": [node], "sinks": {sink.pop("name"): sink}}
    assert _json(settings.model_dump(exclude_unset=True)) == _json(expected)


def stored(draft: Row) -> bytes:
    return json.dumps(draft, ensure_ascii=False, separators=(",", ":")).encode()


def files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.iterdir()}


def check_event(line: bytes, step: Row, seen: set[str], owner: str) -> None:
    event = json.loads(line, object_pairs_hook=_unique_json_object)
    call_id = event["tool_call_id"]
    assert UUID(hex=call_id).version == 4 and call_id not in seen
    seen.add(call_id)
    assert datetime.fromisoformat(event["started_at"]) <= datetime.fromisoformat(event["finished_at"])
    assert event["latency_ms"] >= 0 and event["actor"] == "composer-mcp:cli"
    assert event["cache_hit"] is False and event["strict_sent"] is event["wire_conformant"] is None
    assert event["tool_name"] == step["tool"] and event["status"] == step["status"]
    assert (event["version_before"], event["version_after"]) == step["versions"]
    args = step["arguments"]
    if step["status"] == "arg_error":
        args = REDACTED | {"field_count": len(args)}
        assert event["error_class"] == "ToolArgumentError"
    assert event["arguments_canonical"] == _json(args)
    assert event["arguments_hash"] == sha256(_json(args).encode()).hexdigest()
    if step["status"] == "plugin_crash":
        assert event["error_class"] == step["case"]
        assert event["result_canonical"] is event["result_hash"] is None
    else:
        assert event["result_canonical"] == _json(step["answer"])
        assert event["result_hash"] == sha256(_json(step["answer"]).encode()).hexdigest()
    step["receipt"] = {"owner": owner, "args": json.loads(event["arguments_canonical"]), "variant": event["display_result_variant"]}


class Walk:
    def __init__(self, ask: mcp._Ask, root: Path) -> None:
        self.ask, self.root = ask, root
        self.draft = empty()
        self.active: str | None = None
        self.seen: set[str] = set()
        self.steps: dict[str, list[Row]] = {n: [] for n in TOOLS}

    def audit(self, before: dict[str, bytes], step: Row) -> None:
        tool = step["tool"]
        if tool in (LOAD, SAVE, DELETE):
            selector = step["arguments"].get("session_id")
            owner = selector if selector in (A, B, GRAPH, BAD, MISSING) else "sessionless"
        elif tool == LIST or (tool == NEW and step["status"] != "success"):
            owner = "sessionless"
        else:
            owner = self.active or "sessionless"
        after = files(self.root)
        name = f"{owner}.events.jsonl"
        old = before.get(name, b"")
        assert after[name].startswith(old) and after[name].endswith(b"\n")
        (line,) = after[name][len(old) :].splitlines()
        check_event(line, step, self.seen, owner)
        before[name] = after[name]
        assert after == before, step["case"]

    async def call(self, n: str, case: str, args: Row, *, draft: Row | None = None, status: str = "success") -> Row:
        before = files(self.root)
        result = mcp._result(await self.ask("tools/call", {"name": n, "arguments": args}))
        (block,) = result.content
        assert isinstance(block, TextContent) and result.isError is (status != "success"), (n, case, block)
        prior = self.draft["version"]
        if draft is not None:
            self.draft = draft
        after = self.draft["version"] if status in ("success", "failed") else None
        step: Row = {"tool": n, "case": case, "arguments": args, "status": status, "versions": (prior, after)}
        if n in self.steps:
            self.steps[n].append(step)
        sid = args.get("session_id")
        if status == "plugin_crash":
            assert isinstance(sid, str) and sid in block.text
            if n == LOAD:
                assert block.text.startswith(f"Corrupt session file for {BAD}: invalid JSON")
                before[f".{BAD}.lock"] = b""
            else:
                assert prior == 5
                assert block.text == (
                    f"Refusing stale save for {sid}: both copies are version 5 but their contents differ. Reload the session before saving."
                )
            step["answer"] = block.text
            self.audit(before, step)
            return {}
        wire: Row = json.loads(block.text, object_pairs_hook=_unique_json_object)
        step["answer"] = wire
        assert wire["success"] is (status == "success")
        if status == "arg_error":
            assert wire["error_code"] == ("semantic_rule" if case in ("foreign", "malformed") else "schema_validation")
            assert "state" not in wire
        elif status == "failed" and n == SAVE:
            assert wire["code"] == "session_checkout_mismatch" and "state" not in wire
            assert (wire["requested_session_id"], wire["active_session_id"]) == (sid, self.active)
        elif n == YAML and status == "success":
            check_yaml(self.draft, wire)
        else:
            if n in (LIST, DELETE) or (n == LOAD and status == "failed"):
                assert set(wire) == {"success", "error" if status == "failed" else "data"}
            else:
                assert _json(wire["state"]) == _json(self.draft), (n, case)
            if status == "failed":
                if n == YAML:
                    assert wire["validation"]["is_valid"] is False and wire["validation"]["errors"]
                else:
                    assert wire["error"] == f"Session not found: {sid}"
            elif n in (NEW, SAVE, LOAD, DELETE):
                if n == NEW:
                    sid = A if case == "default" else B
                    assert wire["data"] == {"session_id": sid, "name": self.draft["metadata"]["name"]}
                else:
                    assert wire["data"] == args
                if n in (NEW, LOAD):
                    self.active = sid
                    before[f".{sid}.lock"] = b""
                if n in (NEW, SAVE):
                    before[f"{sid}.json"] = stored(self.draft)
                elif n == DELETE:
                    del before[f"{sid}.json"]
        self.audit(before, step)
        if n == DELETE and status == "success" and self.active == sid:
            self.active = None
        return wire

    async def diff(self, version: int, changed: bool) -> None:
        data = (await self.call("diff_pipeline", "baseline", {}))["data"]
        assert data["from_version"] == version and data["metadata_changed"] is changed

    async def rename(self, name: str) -> None:
        draft = self.draft | {"metadata": dict(self.draft["metadata"], name=name), "version": self.draft["version"] + 1}
        await self.call("set_metadata", "edit", {"patch": {"name": name}}, draft=draft)


async def check_saves(w: Walk) -> None:
    target = {"session_id": A}
    await w.call(SAVE, "unattached", target, status="failed")
    assert (await w.call(LIST, "empty", {}))["data"] == {"sessions": []}
    await w.call(NEW, "default", {}, draft=empty())
    await w.call(YAML, "incomplete", {}, status="failed")
    await w.call(SAVE, "unchanged", target)
    await w.rename("Café")
    await w.call(SAVE, "edited", target)
    await w.diff(1, True)

    other = session.SessionManager(w.root)
    path = w.root / f"{A}.json"

    def write(state: Row) -> None:
        other.save_if_current(A, CompositionState.from_dict(state), expected_token=other.checkout(A).token)
        assert path.read_bytes() == stored(state)

    await w.rename("Together")
    write(empty("Together", 3))
    inode = path.stat().st_ino
    await w.call(SAVE, "identical", target)
    assert path.stat().st_ino == inode
    await w.rename("Next")
    await w.call(SAVE, "refreshed", target)
    await w.rename("Mine")
    winner = empty("Theirs", 5)
    write(winner)
    await w.call(SAVE, "StaleSessionVersionError", target, status="plugin_crash")
    await w.diff(1, True)
    await w.call(LOAD, "winner", target, draft=winner)
    await w.diff(5, False)


async def check_directory(w: Walk) -> None:
    target = {"session_id": GRAPH}
    full = graph()
    (w.root / f"{OTHER}.json").write_bytes(stored(empty("Archive", 2)))
    (w.root / f"{GRAPH}.json").write_bytes(stored(full))
    (w.root / "notes.json").write_bytes(stored(empty("Unrelated")))
    await w.rename("Unsaved")
    expected = [
        {"session_id": GRAPH, "name": "Mail", "version": 7},
        {"session_id": OTHER, "name": "Archive", "version": 2},
        {"session_id": A, "name": "Theirs", "version": 5},
    ]
    assert (await w.call(LIST, "manual", {}))["data"]["sessions"] == expected
    (w.root / f"{BAD}.json").write_bytes(b"{")
    listed = await w.call(LIST, "mixed", {})
    assert listed["data"]["sessions"] == expected
    for n in TOOLS:
        selector = n in (LOAD, SAVE, DELETE)
        args = {"session_id": A if n == SAVE else GRAPH} if selector else {}
        await w.call(n, "extra", dict(args, extra=True), status="arg_error")
        if selector or n == NEW:
            await w.call(n, "type", {"session_id" if selector else "name": 123}, status="arg_error")
        if selector:
            await w.call(n, "absent", {}, status="arg_error")
            await w.call(n, "foreign", {"session_id": "notes"}, status="arg_error")
            await w.call(n, "malformed", {"session_id": GRAPH.upper()}, status="arg_error")
        await w.diff(5, True)
    await w.call(LOAD, "CorruptSessionFileError", {"session_id": BAD}, status="plugin_crash")
    await w.call(LOAD, "missing", {"session_id": MISSING}, status="failed")
    await w.diff(5, True)
    await w.call(SAVE, "wrong", target, status="failed")
    await w.call(SAVE, "retained", {"session_id": A})
    await w.call(LOAD, "manual", target, draft=full)
    await w.diff(7, False)
    edited = full | {"outputs": full["outputs"][:1], "version": 8}
    await w.call("remove_output", "edit", {"sink_name": "spare"}, draft=edited)
    await w.call(YAML, "unsaved", {})
    await w.call(LOAD, "reload", target, draft=full)
    await w.diff(7, False)


async def check_delete(w: Walk) -> None:
    await w.call(NEW, "named", {"name": "Fresh"}, draft=empty("Fresh"))
    await w.diff(1, False)
    await w.rename("Keep")
    await w.call(DELETE, "inactive", {"session_id": A})
    await w.call(SAVE, "still active", {"session_id": B})
    await w.call(DELETE, "active", {"session_id": B})
    await w.call(SAVE, "detached", {"session_id": B}, status="failed")
    await w.call(DELETE, "missing", {"session_id": B}, status="failed")
    await w.diff(1, True)
    await w.call(LOAD, "reattach", {"session_id": GRAPH}, draft=graph())
    for sid in (A, B, GRAPH, BAD, MISSING, "sessionless"):
        verify_events_sidecar_integrity(w.root / f"{sid}.events.jsonl")


def document(n: str, offer: Row, steps: list[Row]) -> Row:
    field = "session_id" if n in (LOAD, SAVE, DELETE) else "name" if n == NEW else None
    schema = offer["inputSchema"]
    props = schema["properties"]
    assert set(props) == ({field} if field else set())
    assert schema == {
        "type": "object",
        "properties": props,
        "additionalProperties": False,
        "required": ["session_id"] if field == "session_id" else [],
    }
    taught = list(sentences(offer["description"]))
    if field:
        assert props[field] == {"type": "string", "description": props[field]["description"]}
        taught.extend(sentences(props[field]["description"]))
    proofs = {
        NEW: [
            (check_saves.__name__, "Empty saved draft"),
            (check_saves.__name__, "Issued filename"),
            (check_delete.__name__, "Default and named drafts"),
        ],
        SAVE: [
            (check_saves.__name__, "File bytes after edits and competing writes"),
            (check_directory.__name__, "Only the checked out ID"),
        ],
        LOAD: [(check_directory.__name__, "Handwritten graph and diff baseline"), (check_directory.__name__, "Selected file")],
        LIST: [(check_directory.__name__, "Readable sessions listed, invalid JSON excluded")],
        DELETE: [(check_delete.__name__, "Selected file removed"), (check_delete.__name__, "Other files and event history retained")],
        YAML: [(check_yaml.__name__, "Runtime settings after an unsaved graph edit")],
    }
    teaching = [[text, check, source] for text, (check, source) in zip(taught, proofs[n], strict=True)]
    variants, shared = blocks.fold([{"steps": steps}])
    return {"teaching": teaching, "mcp": {"variants": variants, "blocks": shared}}


@pytest.mark.asyncio
async def test_mcp_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    live = snapshot_live_registrars()
    assert set(live.mcp_management) == set(TOOLS) == set(live.mcp) - set(live.flat)
    root = tmp_path / "sessions"
    root.mkdir()
    ids = iter(UUID(hex=sid + "0" * 20, version=4) for sid in (A, B))
    monkeypatch.setattr(session, "uuid", SimpleNamespace(uuid4=lambda: next(ids)))
    sdk = server.create_server(create_catalog_service(), root, runtime_preflight=None, runtime_preflight_settings_hash=None)
    async with mcp._client(sdk) as ask:
        listing = await ask("tools/list", {})
        assert isinstance(listing, JSONRPCResponse)
        w = Walk(ask, root)
        await check_saves(w)
        await check_directory(w)
        await check_delete(w)
    changed = []
    for n in TOOLS:
        (offer,) = [tool for tool in listing.result["tools"] if tool["name"] == n]
        doc = document(n, offer, w.steps[n])
        saved = HERE / f"{n}.json"
        if not saved.exists() or _json(json.loads(saved.read_bytes(), object_pairs_hook=_unique_json_object)) != _json(doc):
            (tmp_path / saved.name).write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            changed.append(n)
    assert not changed, f"Review MCP candidates for {changed} in {tmp_path}"
