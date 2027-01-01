"""The MCP record of a ``set_pipeline`` call keeps the declared order, as the Web record does.

The order of the sources and of the branches of a merge is part of a pipeline.
``arguments_canonical`` sorts its keys, so two calls that differ only in such an
order need the ordered pair beside it. A refused argument leaves neither form.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.composer_mcp import server as mcp_server
from elspeth.composer_mcp.audit import JsonlEventRecorder, verify_events_sidecar_integrity
from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.audit import DispatchAudit, begin_dispatch
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.dependencies import create_catalog_service
from tests.unit.composer_mcp.test_call_tool_audit import _call_handler, _ProbeRecorder

_ORDERED = ("authority_arguments_canonical", "authority_arguments_hash")


def _source(name: str) -> dict[str, Any]:
    return {"plugin": "null", "on_success": name, "on_validation_failure": "discard", "options": {}}


def _pipeline(*, sources: tuple[str, ...] = ("first", "second"), branches: tuple[str, ...] = ("first", "second")) -> dict[str, Any]:
    return {
        "sources": {name: _source(name) for name in sources},
        "nodes": [
            {
                "id": "join",
                "node_type": "coalesce",
                "input": "",
                "on_success": "main",
                "on_error": None,
                "options": {},
                "branches": {name: name for name in branches},
                "policy": "require_all",
                "merge": "union",
            }
        ],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "ordered"},
    }


def _server(scratch: Path, recorder: _ProbeRecorder | None) -> Any:
    return create_server(create_catalog_service(), scratch, recorder=recorder, runtime_preflight=None, runtime_preflight_settings_hash=None)


async def _recorded(tmp_path: Path, arguments: dict[str, Any]) -> ComposerToolInvocation:
    probe = _ProbeRecorder()
    await _call_handler(_server(tmp_path, probe).request_handlers, "set_pipeline", copy.deepcopy(arguments))
    (invocation,) = probe.invocations
    return invocation


@pytest.mark.asyncio
@pytest.mark.parametrize("part", ["sources", "branches"])
async def test_calls_that_differ_only_in_a_declared_order_have_different_records(tmp_path: Path, part: str) -> None:
    one = await _recorded(tmp_path, _pipeline())
    other = await _recorded(tmp_path, _pipeline(**{part: ("second", "first")}))
    again = await _recorded(tmp_path, _pipeline())

    assert one.arguments_hash == other.arguments_hash
    assert one.authority_arguments_hash is not None
    assert one.authority_arguments_hash != other.authority_arguments_hash
    assert one.authority_arguments_hash == again.authority_arguments_hash


def _recorded_arguments(record: ComposerToolInvocation | DispatchAudit) -> tuple[str | None, ...]:
    return (
        record.arguments_canonical,
        record.arguments_hash,
        record.authority_arguments_canonical,
        record.authority_arguments_hash,
    )


@pytest.mark.asyncio
async def test_the_record_has_the_values_of_the_web_record(tmp_path: Path) -> None:
    arguments = _pipeline(sources=("second", "first"))
    web = begin_dispatch("call", "set_pipeline", CustodySafeArguments.of_call("set_pipeline", arguments), version_before=1, actor="web")
    assert _recorded_arguments(await _recorded(tmp_path, arguments)) == _recorded_arguments(web)


@pytest.mark.asyncio
async def test_another_tool_has_no_ordered_arguments(tmp_path: Path) -> None:
    probe = _ProbeRecorder()
    await _call_handler(_server(tmp_path, probe).request_handlers, "set_metadata", {"patch": {"name": "x"}})
    assert _recorded_arguments(probe.invocations[0])[2:] == (None, None)


_VALUE = "zzvaluemarker" + "q" * 16
_CREDENTIAL = "sk-" + "q" * 20 + "T3Bl" + "bkFJ" + "Q" * 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "value"),
    [
        pytest.param({"edges": _VALUE}, _VALUE, id="argument-error"),
        pytest.param({"metadata": {"name": _CREDENTIAL}}, _CREDENTIAL, id="credential"),
        pytest.param({"metadata": {"name": _VALUE, "other": float("nan")}}, _VALUE, id="not-canonical"),
    ],
)
async def test_a_refused_argument_leaves_no_ordered_form(tmp_path: Path, change: dict[str, Any], value: str) -> None:
    handlers = _server(tmp_path, None).request_handlers
    await _call_handler(handlers, "new_session", {"name": "audit"})
    await _call_handler(handlers, "set_pipeline", {**_pipeline(), **change})

    (sidecar,) = tmp_path.glob("*.events.jsonl")
    text = sidecar.read_text(encoding="utf-8")
    record = json.loads(text.splitlines()[-1])
    assert (record["tool_name"], record["status"]) == ("set_pipeline", "arg_error")
    assert value not in text
    assert not any(field in record for field in _ORDERED)
    verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "status"),
    [(RuntimeError("synthetic"), ComposerToolStatus.PLUGIN_CRASH), (asyncio.CancelledError(), ComposerToolStatus.CANCELLED)],
    ids=["crash", "cancelled"],
)
async def test_a_call_that_does_not_complete_keeps_both_forms_of_its_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raised: BaseException, status: ComposerToolStatus
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise raised

    monkeypatch.setattr(mcp_server, "_dispatch_tool", fail)
    probe = _ProbeRecorder()
    arguments = _pipeline()
    with contextlib.suppress(asyncio.CancelledError):
        await _call_handler(_server(tmp_path, probe).request_handlers, "set_pipeline", arguments)
    (invocation,) = probe.invocations
    assert invocation.status is status
    web = begin_dispatch("call", "set_pipeline", CustodySafeArguments.of_call("set_pipeline", arguments), version_before=1, actor="web")
    assert _recorded_arguments(invocation) == _recorded_arguments(web)


async def _sidecar_record(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    handlers = _server(tmp_path, None).request_handlers
    await _call_handler(handlers, "new_session", {"name": "audit"})
    await _call_handler(handlers, "set_pipeline", _pipeline())
    (sidecar,) = tmp_path.glob("*.events.jsonl")
    verify_events_sidecar_integrity(sidecar)
    return sidecar, json.loads(sidecar.read_text(encoding="utf-8").splitlines()[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param({"authority_arguments_hash": "0" * 64}, "authority_arguments_hash mismatch", id="hash"),
        pytest.param({"authority_arguments_canonical": "{}"}, "authority_arguments_hash mismatch", id="arguments"),
        pytest.param({"authority_arguments_canonical": None}, "must contain two strings", id="half-a-pair"),
        pytest.param({"tool_name": "set_metadata"}, "must not carry ordered arguments", id="another-tool"),
        pytest.param(
            {"status": "success", "authority_arguments_canonical": None, "authority_arguments_hash": None},
            "has no ordered arguments",
            id="success-without-them",
        ),
    ],
)
async def test_the_verifier_checks_the_ordered_arguments(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    sidecar, record = await _sidecar_record(tmp_path)
    sidecar.write_text(json.dumps({**record, **change}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
async def test_the_recorder_refuses_ordered_arguments_beside_a_refused_argument(tmp_path: Path) -> None:
    invocation = await _recorded(tmp_path, _pipeline())
    refused = replace(
        invocation,
        status=ComposerToolStatus.ARG_ERROR,
        error_category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
        version_after=None,
    )
    with pytest.raises(AuditIntegrityError, match="must not carry ordered arguments"):
        JsonlEventRecorder(tmp_path, lambda: "session").record(refused)
