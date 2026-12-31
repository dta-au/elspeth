"""MCP exact prompt edits use the revision of the live working snapshot."""

import asyncio
import json
import sys
from hashlib import sha256
from pathlib import Path

import pytest
from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent
from pydantic import JsonValue

from elspeth.composer_mcp.server import create_server
from elspeth.composer_mcp.session import SessionManager
from elspeth.web.composer.state import CompositionState, NodeSpec, PipelineMetadata
from elspeth.web.composer.tools.prompt_target_responses import PromptTargetsResponse
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult

_SESSION_ID = "aabbccddeeff"
_ORIGINAL = "Classify café."


async def _call(server: Server, name: str, arguments: dict[str, JsonValue]) -> str:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    (content,) = result.content
    assert isinstance(content, TextContent)
    return content.text


def _stored_session(tmp_path: Path, target_kind: str = "node_option") -> None:
    options: dict[str, JsonValue] = {
        "provider": "openrouter",
        "model": "openai/gpt-4o",
        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
        "prompt_template": _ORIGINAL,
        "schema": {"mode": "observed"},
    }
    if target_kind == "prompt_part":
        options["prompt_template_parts"] = [{"kind": "text", "text": _ORIGINAL}]
    state = CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    ).with_node(
        NodeSpec(
            id="classifier",
            node_type="transform",
            plugin="llm",
            input="source_out",
            on_success="output",
            on_error="discard",
            options=options,
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
    )
    SessionManager(tmp_path).save(_SESSION_ID, state)


def _server(tmp_path: Path) -> Server:
    return create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)


async def _load(server: Server) -> None:
    result = json.loads(await _call(server, "load_session", {"session_id": _SESSION_ID}))
    assert result["success"], result


async def _inspect(server: Server) -> PromptTargetsResponse:
    result = json.loads(await _call(server, "inspect_prompt_targets", {"node_id": "classifier"}))
    assert result["success"], result
    return PromptTargetsResponse.model_validate_json(json.dumps(result["data"]))


def _edit_args(inspected: PromptTargetsResponse, old: str, replacement: str) -> dict[str, JsonValue]:
    (target,) = inspected.targets
    return {
        "target": target.target.model_dump(mode="json"),
        "expected_sha256": target.sha256,
        "expected_state_id": inspected.state_id,
        "edits": [{"old": old, "replacement": replacement, "replace_all": False}],
    }


def _assert_target_changed(response: str) -> None:
    result = json.loads(response)
    assert result["success"] is False
    assert result["validation"]["errors"][0]["error_code"] == "target_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_kind", ["node_option", "prompt_part"])
async def test_reinspection_ends_revision_refusal_loop(tmp_path: Path, target_kind: str) -> None:
    _stored_session(tmp_path, target_kind)
    server = _server(tmp_path)
    await _load(server)

    initial = await _inspect(server)
    assert initial.targets[0].target.kind == target_kind
    assert initial.targets[0].sha256 == sha256(_ORIGINAL.encode("utf-8")).hexdigest()
    assert initial.targets[0].size_bytes > initial.targets[0].length_chars
    stale = {**_edit_args(initial, "café", "naïve"), "expected_state_id": "stale-revision"}
    _assert_target_changed(await _call(server, "change_substring", stale))

    reinspected = await _inspect(server)
    edited = await _call(server, "change_substring", _edit_args(reinspected, "café", "naïve"))
    assert isinstance(initial.state_id, str) and initial.state_id, (initial.state_id, edited)
    assert reinspected.state_id == initial.state_id
    result = json.loads(edited)
    assert result["success"] and result["data"]["changed"], result
    after = await _inspect(server)
    assert after.state_id != initial.state_id
    assert after.targets[0].sha256 == sha256("Classify naïve.".encode()).hexdigest()


@pytest.mark.asyncio
async def test_same_revision_editors_and_equal_content_aba(tmp_path: Path) -> None:
    _stored_session(tmp_path)
    server = _server(tmp_path)
    await _load(server)
    initial = await _inspect(server)
    assert initial.state_id is not None
    edit = _edit_args(initial, "café", "naïve")

    invalid_hash = {**edit, "expected_sha256": "0" * 64}
    _assert_target_changed(await _call(server, "change_substring", invalid_hash))
    noop = json.loads(await _call(server, "change_substring", _edit_args(initial, "café", "café")))
    assert noop["success"] and not noop["data"]["changed"], noop
    assert await _inspect(server) == initial

    concurrent = await asyncio.gather(*(_call(server, "change_substring", edit) for _ in range(2)))
    (winner,) = [result for response in concurrent if (result := json.loads(response))["success"]]
    assert winner["data"]["changed"]
    (loser,) = [response for response in concurrent if not json.loads(response)["success"]]
    _assert_target_changed(loser)

    changed = await _inspect(server)
    reversed_edit = json.loads(await _call(server, "change_substring", _edit_args(changed, "naïve", "café")))
    assert reversed_edit["success"], reversed_edit
    restored = await _inspect(server)
    assert restored.targets == initial.targets
    assert len({initial.state_id, changed.state_id, restored.state_id}) == 3
    _assert_target_changed(await _call(server, "change_substring", edit))


@pytest.mark.asyncio
async def test_working_revision_is_separate_from_saved_checkout(tmp_path: Path) -> None:
    _stored_session(tmp_path)
    server = _server(tmp_path)
    await _load(server)
    original = await _inspect(server)
    assert original.state_id is not None
    edit = _edit_args(original, "café", "naïve")

    save = json.loads(await _call(server, "save_session", {"session_id": _SESSION_ID}))
    assert save["success"]
    absent_load = json.loads(await _call(server, "load_session", {"session_id": "ffeeddccbbaa"}))
    assert absent_load["success"] is False
    assert await _inspect(server) == original

    await _load(server)
    reloaded = await _inspect(server)
    assert reloaded.targets == original.targets
    assert reloaded.state_id != original.state_id
    _assert_target_changed(await _call(server, "change_substring", edit))

    foreign = _server(tmp_path)
    await _load(foreign)
    other = await _inspect(foreign)
    assert other.targets == reloaded.targets
    assert other.state_id not in (original.state_id, reloaded.state_id)
    foreign_edit = _edit_args(reloaded, "café", "naïve")
    _assert_target_changed(await _call(foreign, "change_substring", foreign_edit))

    restarted = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import asyncio
import json
import sys
from pathlib import Path

from elspeth.core.litellm_policy import configure_litellm_pricing

configure_litellm_pricing()
from tests.unit.composer_mcp.test_working_revision import _call, _inspect, _load, _server

async def main():
    server = _server(Path(sys.argv[1]))
    await _load(server)
    inspected = await _inspect(server)
    refused = await _call(server, "change_substring", json.loads(sys.argv[2]))
    print(json.dumps((inspected.model_dump(mode="json"), refused)))

asyncio.run(main())
""",
        str(tmp_path),
        json.dumps(foreign_edit),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await restarted.communicate()
    assert restarted.returncode == 0, stderr.decode()
    inspected_data, refused = json.loads(stdout)
    inspected_after_restart = PromptTargetsResponse.model_validate_json(json.dumps(inspected_data))
    assert inspected_after_restart.targets == reloaded.targets
    assert inspected_after_restart.state_id not in (None, original.state_id, reloaded.state_id, other.state_id)
    _assert_target_changed(refused)

    deleted = json.loads(await _call(server, "delete_session", {"session_id": _SESSION_ID}))
    assert deleted["success"]
    detached = await _inspect(server)
    assert detached.targets == reloaded.targets
    assert detached.state_id != reloaded.state_id


@pytest.mark.asyncio
async def test_preview_resuming_from_await_does_not_replace_newer_snapshot(tmp_path: Path) -> None:
    _stored_session(tmp_path)
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def preflight(_state: CompositionState) -> ValidationResult:
        entered.set()
        await finished.wait()
        return ValidationResult(
            is_valid=False,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=False, execution_ready=False, completion_ready=False, blockers=[]),
        )

    server = create_server(
        create_catalog_service(),
        tmp_path,
        runtime_preflight=preflight,
        runtime_preflight_settings_hash="working-revision-test",
    )
    await _load(server)
    original = await _inspect(server)
    assert original.state_id is not None
    async with asyncio.TaskGroup() as group:
        preview = group.create_task(_call(server, "preview_pipeline", {}))
        try:
            await entered.wait()
            result = json.loads(await _call(server, "change_substring", _edit_args(original, "café", "naïve")))
            assert result["success"], result
            changed = await _inspect(server)
            assert changed.state_id != original.state_id
        finally:
            finished.set()
    assert json.loads(preview.result())["state"]["version"] < result["state"]["version"]
    assert await _inspect(server) == changed
