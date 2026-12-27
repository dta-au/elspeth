"""Discovery contracts. Run with -s to see coverage. A changed Web answer produces a candidate under tmp_path."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import pytest
import yaml
from filelock import FileLock
from mcp.types import JSONRPCResponse
from scripts.cicd.composer_teaching import teaching_blocks
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer import test_discovery_prohibited_listing as disclosure
from tests.unit.web.composer import test_pipeline_planner as planner
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _empty_state, _mock_catalog
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_pipeline_planner import _budget, _custody, _plan, _response_with_call_id, _text_response
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.tool_dictionary import blocks, snapshot
from tests.unit.web.composer.tool_dictionary import discovery_cases as discovery
from tests.unit.web.composer.tool_dictionary import mcp_cases as mcp
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import planner_cases as planning
from tests.unit.web.composer.tool_dictionary import reference_cases as direct
from tests.unit.web.composer.tool_dictionary import reference_sentences as language
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary import web_cases as web
from tests.unit.web.composer.tool_dictionary.case_groups import INPUTS
from tests.unit.web.composer.tool_dictionary.drafts import complete
from tests.unit.web.conftest import _make_session
from tests.unit.web.plugin_policy import test_availability as policy

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.schemas import PluginKind
from elspeth.web.catalog.service import CatalogServiceImpl
from elspeth.web.composer import audit, pipeline_planner, planner_authoring_aids, tool_batch
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.pipeline_planner import PlannerOriginatingMessage
from elspeth.web.composer.planner_authoring_aids import discovery_digest
from elspeth.web.composer.planning_application import PlanningApplication
from elspeth.web.composer.prompts import build_system_prompt
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, SurfaceCapability, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import _unique_json_object
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.discovery import is_cacheable_discovery_tool, is_discovery_tool
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginAvailability, PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

HERE = Path(__file__).parent
GRAMMAR = "get_expression_grammar"
TOOLS = (GRAMMAR, "list_sources", "list_transforms", "list_sinks")
KINDS: dict[str, PluginKind] = {"list_sources": "source", "list_transforms": "transform", "list_sinks": "sink"}
STRICT = {"_elspeth_no_arguments": True}
EXTRA = {"extra": True}

# Each row describes the allowed differences from plain Web. Columns are the
# admission route, strict wire marker, successful schema checks and receipt.
# On an empty draft the Web service enters the planner before the first call.
PROVIDER = {
    "web": ("loop", False, 5, True),
    "web_strict": ("loop", True, 5, True),
    "stage": ("loop", False, 5, True),
    "stage_strict": ("loop", True, 5, True),
    "planner": ("planner", False, 2, True),
    "planner_strict": ("planner", True, 2, True),
    "senior": ("planner", False, 2, True),
    "senior_strict": ("planner", True, 2, True),
}
LOCAL = {
    "default": ("direct", False, 1, False),
    "schema-raising": ("direct", False, 1, False),
    "schema-returning": ("return_error", False, 1, False),
    "audited": ("retain_hints", False, 1, True),
    "discovery": ("direct", False, 1, False),
    "mcp": ("include_state", False, 2, True),
}


def differences(path: str, state: CompositionState) -> tuple[str, bool, int, bool]:
    if path in LOCAL:
        return LOCAL[path]
    route = PROVIDER[path]
    return PROVIDER["planner_strict" if route[1] else "planner"] if route[0] == "loop" and not state.sources else route


type Row = dict[str, Any]
type Calls = dict[str, list[Row]]
type Start = tuple[CompositionState, PolicyCatalogView, dict[str, list[Any]]]


def starts() -> dict[str, Start]:
    manager = policy._isolated_manager_with_llm_source()
    settings = policy._settings(
        plugin_allowlist=("source:null",),
        server_secret_allowlist=("KEY",),
        llm_profiles={"house": {"provider": "openrouter", "model": "m", "credential_scope": "server", "credential_ref": "KEY"}},
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    compiled = compile_web_plugin_policy(registry=manager, settings=runtime)
    profiles = OperatorProfileRegistry(policy=compiled, settings=runtime)
    # Keep real classes in registry order. Include a hidden source and a profiled one in the policy fixture.
    sources = [c for c in manager.get_sources() if c.name in ("csv", "text", "null")]
    transforms = [c for c in manager.get_transforms() if c.name in ("llm", "passthrough")]
    sinks = [c for c in manager.get_sinks() if c.name in ("csv", "json")]
    classes: dict[str, list[Any]] = {"list_sources": sources, "list_transforms": transforms, "list_sinks": sinks}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(manager, "get_sources", lambda: sources)
        patch.setattr(manager, "get_transforms", lambda: transforms)
        patch.setattr(manager, "get_sinks", lambda: sinks)
        catalog = CatalogServiceImpl(manager)
        full = PolicyCatalogView.for_trained_operator(catalog, PluginAvailabilitySnapshot.for_trained_operator(catalog))
    restricted = [c for c in manager.get_sources() if c.name in ("csv", "text", "null", "llm", "aws_s3")]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(manager, "get_sources", lambda: restricted)
        patch.setattr(manager, "get_transforms", lambda: transforms)
        patch.setattr(manager, "get_sinks", lambda: sinks)
        catalog = CatalogServiceImpl(manager)
    snap = build_plugin_snapshot(
        policy=compiled,
        catalog=catalog,
        profiles=profiles,
        principal_scope="local:test-user",
        secret_inventory=policy._Inventory(server=frozenset({"KEY"})),
        generation_key=b"fixture",
    )
    draft = replace(complete(), version=1)
    simple = replace(draft, nodes=(), sources={"source": replace(draft.sources["source"], on_success="main")})
    return {
        "ordinary": (draft, full, classes),
        "empty": (_empty_state(), full, classes),
        "policy": (simple, PolicyCatalogView(catalog, snap, profiles), dict(classes, list_sources=restricted)),
    }


def raw(value: Any) -> Row:
    if type(value) is ToolArgumentError:
        return dict(json.loads(obs._json(asdict(obs.ToolArgumentErrorObservation(value)))))
    return dict(json.loads(obs.ReturnedObservation(value).members_json))


def receipt(inv: Any) -> Row | None:
    if inv is None:
        return None
    return {
        "status": inv.status.value,
        "args": json.loads(inv.arguments_canonical),
        "result": json.loads(inv.result_canonical),
        "hit": inv.cache_hit,
        "conform": inv.wire_conformant,
        "strict": inv.strict_sent,
    }


def observe(patch: pytest.MonkeyPatch, module: Any, key: str, seen: dict[str, list[Any]]) -> None:
    fn = vars(module)[key]

    def record(*args: Any, **kwargs: Any) -> Any:
        name = args[0] if args else kwargs["tool_name"]
        try:
            result = fn(*args, **kwargs)
        except ToolArgumentError as exc:
            seen[name].append(raw(exc))
            raise
        if type(result) is ToolResult:
            seen[name].append(raw(result))
        return result

    patch.setattr(module, key, record)


async def provider(root: Path, start: Start, path: str, patch: pytest.MonkeyPatch) -> Calls:
    state, view, _ = start
    route, strict, _, _ = differences(path, state)
    dialect = web._STRICT if strict else ToolContractDialect.NONE
    senior = path.startswith("senior")
    plan = PROVIDER[path][0] == "planner"
    planning_route = route == "planner"
    lead = planning._UNUSABLE_REPLIES if senior else 0
    sessions = build_test_sessions_service(data_dir=root)
    store.record_retired_approvals(sessions)
    sid = UUID(int=1, version=4)
    with sessions._engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id="test-user")
        grant_test_pipeline_user(conn, identity_id="test-user")
        seed_session_operation_fence(conn, str(sid), owner_instance_id=sessions.session_operation_owner_instance_id)
    seen: dict[str, list[Any]] = defaultdict(list)
    invocations: list[Any] = []
    attempts: list[Any] = []
    if planning_route:
        # Leave a real information gap for each read, even with the tiny catalog.
        patch.setattr(planner_authoring_aids, "_DISCOVERY_DIGEST_MAX_PUBLIC_TEXT_BYTES", 1)
        patch.setattr(planner_authoring_aids, "_EXPRESSION_GRAMMAR_MAX_CANONICAL_BYTES", 2048)
        patch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
        for key in ("decode_wire_arguments", "execute_discovery_tool_with_context"):
            observe(patch, pipeline_planner, key, seen)
    else:
        for key in ("decode_wire_arguments", "require_schema_valid_arguments", "execute_tool"):
            observe(patch, tool_batch, key, seen)
        batch = tool_batch.run_tool_batch

        async def run(**kwargs: Any) -> Any:
            dispatch, used = await batch(**kwargs)
            invocations.extend(dispatch.private_invocations)
            return dispatch, used

        patch.setattr(tool_batch, "run_tool_batch", run)
    args = STRICT if strict else {}
    sends = [args | EXTRA, args, args]
    replies = [_response_with_call_id(f"lead_{i}", GRAMMAR, []) for i in range(lead)]
    for i, values in enumerate(sends):
        reply = planner._response(*[(n, values) for n in TOOLS])
        assert reply.choices[0].message.tool_calls
        for call, n in zip(reply.choices[0].message.tool_calls, TOOLS, strict=True):
            call.id = f"call_{i}_{n}"
        replies.append(reply)
    replies.append(_text_response("I cannot propose a change."))
    completion = planning._Counting(sessions, str(sid), root, *replies)
    try:
        async with acquire_compose_context(sessions, sid) as ctx:
            before = await store.fill(sessions, sessions._engine, sid, root, ctx, state)
            assert before == state
            trust: Literal["explicit_approve", "auto_commit"] = "explicit_approve" if path.startswith("stage") else "auto_commit"
            pref = await sessions.update_composer_preferences(sid, trust_mode=trust, density_default="high", actor="test-user")
            assert pref.current.trust_mode == trust
            msg = await sessions.add_message(
                sid, "user", "Explain the tools.", writer_principal="route_user_message", session_operation_context=ctx
            )
            settings = _settings_for(dialect).model_copy(update={"data_dir": root, "composer_max_tool_calls_per_turn": len(TOOLS)})
            if view.snapshot.is_trained_operator:
                service = ComposerServiceImpl.for_trained_operator(catalog=view._full, settings=settings, sessions_service=sessions)
            else:
                service = ComposerServiceImpl(
                    catalog=view._full,
                    settings=settings,
                    sessions_service=sessions,
                    plugin_snapshot_factory=lambda user: view.snapshot,
                    operator_profile_registry=view._profiles,
                )
            if plan:
                origin = PlannerOriginatingMessage(session_id=str(sid), message_id=str(msg.id), content=msg.content, user_id="test-user")
                custody = replace(
                    _custody(root),
                    session_engine=sessions._engine,
                    session_operation_context=ctx,
                    session_operation_authority=sessions.session_operation_authority,
                )
                advisor = {
                    "escape_hatch_model": "openrouter/advisor-under-test",
                    "escape_hatch_provider": "openrouter",
                    "escape_hatch_tool_contract_dialect": dialect,
                }
                recorder = audit.BufferingRecorder()
                with pytest.raises(pipeline_planner.PipelinePlannerError) as terminal:
                    await _plan(
                        tmp_path=root,
                        tool_context=ToolContext(catalog=view, plugin_snapshot=view.snapshot),
                        policy_override=(view, view.snapshot),
                        completion=completion,
                        recorder=recorder,
                        intent=msg.content,
                        current_state=state,
                        originating_message=origin,
                        custody_config=custody,
                        information_aware=True,
                        budget=_budget(max_total_provider_calls=len(replies)),
                        model_overrides=dict(
                            tool_contract_dialect=dialect,
                            model_identifier=_PLANNER_MODEL,
                            max_tool_calls_per_turn=len(TOOLS),
                            **(advisor if senior else {}),
                        ),
                    )
                assert terminal.value.planner_code is ComposerPlannerCode.DECLINED
                await service._planning_application._persist_pipeline_planner_audit(
                    session_id=sid,
                    current_state_id=None,
                    llm_calls=recorder.llm_calls,
                    planner_attempts=recorder.planner_attempts,
                    invocations=recorder.invocations,
                    withheld_replies=recorder.withheld_replies,
                    private_candidates=recorder.private_candidates,
                    session_operation_context=ctx,
                    visible_tool_events=recorder.visible_tool_events,
                )
                invocations.extend(recorder.invocations)
                attempts.extend(recorder.planner_attempts)
            else:
                patch.setattr(service._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
                patch.setattr("litellm.acompletion", completion)
                if planning_route:
                    persist = PlanningApplication._persist_pipeline_planner_audit

                    async def capture(self: Any, **kwargs: Any) -> Any:
                        invocations.extend(kwargs["invocations"])
                        attempts.extend(kwargs["planner_attempts"])
                        return await persist(self, **kwargs)

                    patch.setattr(PlanningApplication, "_persist_pipeline_planner_audit", capture)
                result = await service.compose(
                    msg.content,
                    [],
                    state,
                    session_id=str(sid),
                    current_state_id=str(store.SAVED_DRAFT),
                    user_id="test-user",
                    user_message_id=str(msg.id),
                    session_operation_context=ctx,
                )
                assert result.state == state
            await completion.count()
            rows = await sessions.get_messages(sid, limit=None)
    finally:
        sessions._engine.dispose()
    assert all(draft == state for draft in completion.drafts)
    changes = store.counted(completion.holdings[0], completion.holdings[-1], information=obs.Missing.ABSENT, attempt=obs.Missing.ABSENT)
    effects = {
        "chat_messages.added": 52 + 5 * lead if planning_route else 38,
        "sessions.updated_at": 0,
        "quota_provider_attempts.reserved_or_settled": 3 + lead,
        "token_usage_ledger.added": 4 + lead,
    }
    if not planning_route:
        effects["composition_rejection_events"] = 4
    assert isinstance(changes.changed, tuple)
    assert {k: b - a for k, a, b in changes.changed} == effects, (TOOLS, path)
    private = [
        ComposerDiagnosticEvidence.from_envelope(r.tool_calls[0], expected_session_id=str(sid))
        for r in rows
        if r.role == "audit" and r.tool_calls and r.tool_calls[0]["_kind"] == "composer_diagnostic_evidence"
    ]
    requests = completion.requests[lead:]
    assert len(requests) == 4
    for request in requests[:-1]:
        if plan:
            assert request["model"] == ("openrouter/advisor-under-test" if senior else _PLANNER_MODEL)
        offered = {tool["function"]["name"]: tool["function"] for tool in request["tools"]}
        for n in TOOLS:
            check_offer(n, offered[n], strict)
    out: Calls = {n: [] for n in TOOLS}
    for inv, item in zip(
        invocations, [r for r in private if r.tool_name in TOOLS and r.status in ("success", "arg_error", "failed")], strict=True
    ):
        n = inv.tool_name
        i = len(out[n])
        assert item.tool_call_id == inv.tool_call_id == f"call_{i}_{n}" and item.status == inv.status.value
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        shown = json.loads(web._feedback(requests[i + 1]["messages"], inv.tool_call_id)[0].text)
        out[n].append({"raw": seen[n][i] if i < len(seen[n]) else None, "wire": shown, "receipt": receipt(inv)})
    for n in TOOLS:
        assert len(out[n]) == 3 and len(seen[n]) <= 3, (n, path)
        if planning_route:
            out[n][2]["credits"] = [list(planning._information(a)[1]) for a in attempts[lead:]]
    return out


# These tools have one legal semantic value, so there is no handler failure case.
PLAIN = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
MARKED = PLAIN | {"properties": {"_elspeth_no_arguments": {"type": "boolean", "enum": [True]}}, "required": list(STRICT)}
STRICT_TEXT = 'This tool takes no semantic arguments. Call it with {"_elspeth_no_arguments": true} exactly.'
UNPROBED = {"wire root type": "The wire decoder only receives objects. Non-objects fail at framing."}


def check_offer(n: str, offer: Row, strict: bool) -> None:
    assert offer["description"] == _DECLARATIONS_BY_NAME[n].description + (" " + STRICT_TEXT if strict else "")
    assert obs._json(offer["parameters"]) == obs._json(MARKED if strict else PLAIN)
    assert offer.get("strict") is (True if strict else None)


def check_rules(n: str, path: str, start: Start) -> None:
    route, strict, _, _ = differences(path, start[0])
    decl = _DECLARATIONS_BY_NAME[n]
    model = decl.binding.model.model_json_schema()
    assert {k: v for k, v in model.items() if k not in ("title", "description")} == {k: v for k, v in PLAIN.items() if k != "required"}
    assert _dispatch._closed_root_schema(n) == PLAIN
    invalid: tuple[Any, ...] = ([], EXTRA)
    for value in invalid:
        with pytest.raises(ToolArgumentError):
            decl.binding._bind(n, ReceivedToolArguments(value), decl.default_effects())
        if route == "loop":
            with pytest.raises(ToolArgumentError):
                vars(tool_batch)["require_schema_valid_arguments"](n, value)
        else:
            validate = vars(server if path == "mcp" else _dispatch)["_validate_tool_arguments"]
            if route == "return_error":
                error = validate(n, value, start[0])
                assert error is not None and error.success is False
            else:
                with pytest.raises(ToolArgumentError):
                    validate(n, value, start[0], raise_on_error=True)
    if path not in PROVIDER:
        return
    # Probe the binding used at this call site, including a path-specific replacement.
    owner = pipeline_planner if route == "planner" else tool_batch
    decoder = vars(owner)["decode_wire_arguments"]
    if strict:
        for bad in ({}, STRICT | EXTRA, dict.fromkeys(STRICT, False), dict.fromkeys(STRICT, "true")):
            with pytest.raises(ToolArgumentError):
                decoder(n, web._STRICT, bad)
        assert decoder(n, web._STRICT, STRICT).semantic == {}
    else:
        assert not decoder(n, ToolContractDialect.NONE, EXTRA).wire_conformant


def admission(patch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    checked: dict[str, list[Any]] = defaultdict(list)
    errors = _dispatch._schema_errors

    def record(tool_name: str, arguments: object) -> Any:
        checked[tool_name].append(deepcopy(arguments))
        return errors(tool_name, arguments)

    patch.setattr(_dispatch, "_schema_errors", record)
    return checked


def python_calls(n: str, start: Start, path: str, live: Any, patch: pytest.MonkeyPatch) -> list[Row]:
    state, view, _ = start
    context = ToolContext(catalog=view, plugin_snapshot=view.snapshot)
    (surface,) = (
        s
        for row in eligibility_for(live, n).rows
        if row.capability is SurfaceCapability.CALLABLE
        and (s := row.surface).member.path in (EntryPath.DIRECT, EntryPath.DISCOVERY)
        and (
            str(s.member.path) if s.member.path == EntryPath.DISCOVERY else "audited" if s.carrier == Carrier.AUDITED else str(s.admission)
        )
        == path
    )
    result = []
    for key, args in (("extra", EXTRA), ("read", {})):
        ref = ObservationRef(ToolId(n), key, path)
        for inputs in (INPUTS, discovery._DISCOVERY_INPUTS):
            patch.setitem(inputs, (n, key), json.dumps(args))
        run = (
            discovery._execute(ref, surface, state, context) if path == "discovery" else direct._execute(ref, surface, state, context, key)
        )
        assert run.after == state and run.admitted == ("{}" if key == "read" else None)
        result.append({"raw": raw(run.actual), "receipt": receipt(run.invocation)})
    return result


async def sdk(n: str, start: Start, root: Path, patch: pytest.MonkeyPatch) -> list[Row]:
    state, view, _ = start
    manager = SessionManager(root)
    manager.save(mcp._SESSION, state)
    # MCP always runs as a trained operator. Supply the same visible catalog at its input.
    instance = server.create_server(view, root, runtime_preflight=None, runtime_preflight_settings_hash=None)
    seen: dict[str, list[Any]] = defaultdict(list)
    for key in ("_validate_tool_arguments", "execute_tool"):
        observe(patch, server, key, seen)
    answers = []
    async with mcp._client(instance) as ask:
        listing = await ask("tools/list", {})
        assert isinstance(listing, JSONRPCResponse)
        (offer,) = [t for t in listing.result["tools"] if t["name"] == n]
        check_offer(n, {"description": offer["description"], "parameters": offer["inputSchema"]}, False)
        await mcp._load(ask)
        for args in (EXTRA, {}):
            response = mcp._result(await ask("tools/call", {"name": n, "arguments": args}))
            (block,) = response.content
            assert response.isError is bool(args) and block.type == "text"
            answers.append(json.loads(block.text))
        records = mcp._reload(events_sidecar_path(root, mcp._SESSION), n)
        await mcp._save(ask)
    assert manager.checkout(mcp._SESSION).state == state
    return [{"raw": x, "wire": y, "receipt": receipt(z)} for x, y, z in zip(seen[n], answers, records, strict=True)]


# A strict envelope fails before semantic admission.
# Web checks at the batch, cache and executor, MCP at its adapter and executor.
REDACTED: Row = {"_redaction_status": "invalid_tool_arguments", "error_class": "ToolArgumentError"}


def compare(n: str, path: str, start: Start, base: list[Row], actual: list[Row], checks: list[Any]) -> None:
    route, strict, passes, has_receipt = differences(path, start[0])
    provider_path = path in PROVIDER
    if provider_path:
        first, repeat = actual[1:]
        cached = route == "loop" and is_cacheable_discovery_tool(n)
        assert repeat["receipt"]["hit"] is cached, (n, path)
        assert obs._json(repeat["raw"]) == obs._json(None if cached else first["raw"]), (n, path)
        assert obs._json(repeat["wire"]) == obs._json(first["wire"]), (n, path)
        assert obs._json(repeat["receipt"]) == obs._json(first["receipt"] | {"hit": cached}), (n, path)
        if route == "planner":
            credit = ["expression.grammar", "catalog.details.source", "catalog.selection", "catalog.details.sink"]
            index = TOOLS.index(n)
            earned = repeat["credits"]
            assert [turn.count(credit[index]) for turn in earned] == [0, 1, 0, 0], (n, path)
            assert earned[1][index] == credit[index] and all(set(turn) <= set(credit) for turn in earned), (n, path)
        actual = actual[:2]
    assert checks == ([] if strict else [EXTRA]) + [{}] * passes, (n, path, checks)
    base = base[:2]
    for i, (ref, got) in enumerate(zip(base, actual, strict=True)):
        expected = deepcopy(ref["wire"])
        arguments: Row = EXTRA if not i else {}
        if strict and not i:
            assert got["raw"]["code"] == "invalid_wire_envelope"
            expected = {"success": False, "error_code": "invalid_wire_envelope", "error": STRICT_TEXT.replace("This tool", f"Tool '{n}'")}
            arguments = REDACTED if route == "loop" else {"_invalid_wire_arguments": True, "field_count": 2}
        elif route == "return_error" and not i:
            assert got["raw"]["success"] is False and got["raw"]["data"] == expected
            assert got["raw"]["updated_state"] == start[0].to_dict()
        else:
            wanted = ref["raw"]
            if i and route == "include_state":
                trained = PluginAvailabilitySnapshot.for_trained_operator(start[1])
                wanted = wanted | {"_validation_snapshot_hash": trained.snapshot_hash}
            assert obs._json(got["raw"]) == obs._json(wanted), (path, n, i)
        if route == "include_state":
            if i:
                expected["state"] = start[0].to_dict()
            else:
                arguments = REDACTED | {"field_count": 1}
        if route == "retain_hints" and i and n in ("list_sources", "list_sinks"):
            summaries = start[1].list_sources() if n == "list_sources" else start[1].list_sinks()
            for row, summary in zip(expected["data"]["available"], summaries, strict=True):
                row["composer_hints"] = summary.model_dump(mode="json")["composer_hints"]
        if provider_path or route == "include_state":
            assert obs._json(got["wire"]) == obs._json(expected), (path, n, i)
        rec = None
        if has_receipt:
            rec = {
                "args": arguments,
                "status": "success" if i else "arg_error",
                "hit": False,
                "result": expected,
                "strict": True if strict else None,
                "conform": bool(i) if provider_path else None,
            }
        assert obs._json(got["receipt"]) == obs._json(rec), (path, n, i)


def check_inventory(n: str, start: Start, data: Row) -> None:
    _state, view, classes = start
    kind = KINDS[n]
    expected = [c for c in classes[n] if PluginId(kind, c.name) in view.snapshot.available]
    rows = data["available"]
    assert expected and [r["name"] for r in rows] == [c.name for c in expected]
    digest = discovery_digest(view)
    index = {"source": digest["sources"], "transform": digest["transforms"], "sink": digest["sinks"]}[kind]
    assert [item["name"] for item in index] == [c.name for c in expected]
    assert data["prohibited"] == [] and not any(
        x.reason is PluginUnavailableReason.WEB_SURFACE_PROHIBITED for x in view.snapshot.unavailable
    )
    for row, cls in zip(rows, expected, strict=True):
        assert row["description"] == cls.__doc__.strip().splitlines()[0].strip()
        assert row["capability_tags"] == list(cls.capability_tags)
        if n == "list_transforms":
            assert data["details_tool"] == "get_plugin_schema"
            assert set(row) == {"name", "description", "capability_tags", "web_config_authority", "policy_capabilities"}
            for capability in row["policy_capabilities"]:
                assert set(capability) == {"capability", "control_role", "blocks_positive_detection"}
        else:
            assert row["plugin_type"] == kind
            schema = view.get_schema(kind, cls.name).json_schema
            assert [f["name"] for f in row["config_fields"]] == list(schema.get("properties", {}))
            assert all(set(f) == {"name", "type", "required", "description", "default"} for f in row["config_fields"])
            assert {"usage_when_to_use", "usage_when_not_to_use", "secret_requirements"} <= row.keys()
        if n == "list_sources" and cls.name == "null":
            assert row["usage_when_not_to_use"] == "This source emits no rows. Use it only for resume."
            assert list(cls({}).load(None)) == []
    if n == "list_sources" and not view.snapshot.is_trained_operator:
        assert "aws_s3" in {c.name for c in classes[n]} and "aws_s3" not in {r["name"] for r in rows}
        (llm,) = [r for r in rows if r["name"] == "llm"]
        assert "profile" in {field["name"] for field in llm["config_fields"]}
        assert view.get_schema("source", "llm").json_schema["properties"]["profile"]["enum"] == ["house"]
        assert yaml.safe_load(llm["example_use"])["sources"]["generated_brief"]["options"]["profile"] == "house"


def check_details(n: str, start: Start) -> None:
    state, view, _ = start
    kind = KINDS[n]
    name = "llm" if kind == "transform" else "csv"
    schema = execute_tool("get_plugin_schema", {"plugin_type": kind, "name": name}, state, view, plugin_snapshot=view.snapshot)
    details = view.get_schema(kind, name).model_dump(mode="json")
    for field in ("json_schema", "composer_hints"):
        assert schema.success and raw(schema)["data"][field] == details[field]
    if kind == "transform":
        assistance = execute_tool(
            "get_plugin_assistance", {"plugin_type": kind, "plugin_name": name}, state, view, plugin_snapshot=view.snapshot
        )
        assert assistance.success and raw(assistance)["data"]["summary"]


def check_disclosure(n: str, start: Start) -> None:
    state, _, _ = start
    kind = KINDS[n]
    reason = PluginUnavailableReason.WEB_SURFACE_PROHIBITED
    # Exercise both sides of the skill's conditional, even though neither builder issues this reason.
    for cause in (reason, PluginUnavailableReason.NOT_AUTHORIZED):
        full = _mock_catalog()
        identity = next(item for item in PluginAvailabilitySnapshot.for_trained_operator(full).available if item.kind == kind)
        snap = disclosure._snapshot_with_unavailable(full, PluginAvailability(identity, cause))
        catalog = disclosure._view(full, snap)
        result = execute_tool(n, {}, state, catalog, plugin_snapshot=snap)
        data = raw(result)["data"]
        assert identity.name not in {r["name"] for r in data["available"]}
        assert data["prohibited"] == dict(discovery_digest(catalog)["prohibited"])[kind + "s"]
        if cause == reason:
            (entry,) = data["prohibited"]
            assert entry["name"] == identity.name and entry["reason"] == reason.value and entry["explanation"]
        else:
            assert not data["prohibited"]


def taught(n: str, live: Any) -> list[str]:
    description = _DECLARATIONS_BY_NAME[n].description
    assert next(t["description"] for t in _dispatch.get_tool_definitions() if t["name"] == n) == description
    passages = teaching_blocks(build_system_prompt(None), frozenset(live.flat), site="system-prompt")
    texts = [description, STRICT_TEXT] if n in TOOLS else [description]
    texts.extend(
        " ".join(b.text.split())
        for b in passages
        if b.text.strip() and (any(scope.tool == n for scope in b.scopes) if b.scopes else b.implicit_tool == n)
    )
    result = [sentence for text in texts for sentence in language.sentences(text)]
    # A paragraph naming several tools has no implicit owner. Keep its named
    # instructions too, preserving the individual inventory bullets.
    for block in passages:
        if block.scopes or block.implicit_tool or n not in block.text:
            continue
        for part in re.split(r"\n(?=- )", block.text):
            for sentence in re.split(r"(?<!e\.g\.)(?<=\.) ", " ".join(part.split())):
                if n in sentence or (n in KINDS and all(tool in part for tool in KINDS) and not part.startswith("- ")):
                    result.append(sentence)
    return result


def check_discovery(bullet: str) -> None:
    names = bullet.removeprefix("- **Discovery:** ").split(", ")
    assert all(is_discovery_tool(name.strip("`")) for name in names)


def check_sentences(n: str, live: Any, doc: Row, fixtures: dict[str, Start], answers: dict[str, Calls]) -> bool:
    proofs = doc["teaching"]
    repair = language.sentences(answers["ordinary"][n][0]["wire"]["repair_instruction"])
    assert [s for s, _, _ in proofs] == [*taught(n, live), *repair]
    checks: list[Callable[..., None]] = [language.check_reference] * 2
    if n in KINDS:
        checks = (
            [check_inventory, check_details, check_disclosure, check_inventory]
            if n == "list_transforms"
            else [check_inventory, check_inventory, check_disclosure, check_inventory, check_details]
        )
    checks.extend([check_rules, check_rules])
    checks.extend([language.check_reference] * 3 if n == GRAMMAR else [check_disclosure] * 6)
    checks.extend([check_discovery, check_rules, check_rules])
    opened = False
    for (sentence, test, source), check in zip(proofs, checks, strict=True):
        assert source.strip(), sentence
        if test == "open":
            opened = True
        else:
            assert test == check.__name__, sentence
            if check is check_discovery:
                check_discovery(sentence)
    for key, start in fixtures.items():
        bad, ok = answers[key][n][:2]
        assert bad["wire"]["success"] is False and bad["wire"]["error_code"] == "schema_validation"
        assert language.sentences(bad["wire"]["repair_instruction"]) == repair
        assert ok["wire"]["success"] is True and ok["wire"]["affected_nodes"] == []
        data = ok["wire"]["data"]
        if n == GRAMMAR:
            language.check_reference(data["grammar"])
            assert doc["reference"] == [[s, "check_reference", "ExpressionParser and typed consumers"] for s in language.SENTENCES]
        else:
            check_inventory(n, start, data)
    if n != GRAMMAR:
        check_details(n, fixtures["ordinary"])
        check_disclosure(n, fixtures["ordinary"])
    return opened


def recording(n: str, answers: dict[str, Calls]) -> Row:
    variants, shared = blocks.fold(
        [
            {"start": k, "steps": [{"tool": n, "arguments": r["receipt"]["args"], "answer": r["wire"]} for r in calls[n][:2]]}
            for k, calls in answers.items()
        ]
    )
    return {"variants": variants, "blocks": shared}


def renew(n: str, doc: Row, answers: dict[str, Calls], destination: Path) -> None:
    """Write a candidate with the same reviewed teaching. Only plain Web calls can supply the answers."""
    doc = doc | {"web": recording(n, answers)}
    (destination / f"{n}.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")


def inventory(live: Any) -> dict[str, Row]:
    files = {file.stem: file for file in HERE.glob("*.json")}
    backlog = (HERE / "not_begun.txt").read_text().split()
    assert set(files) == {*TOOLS, "set_metadata", "update_blob"}
    assert sorted([*files, *backlog]) == sorted(live.universe)
    return {n: json.loads(file.read_text(), object_pairs_hook=_unique_json_object) for n, file in files.items()}


@pytest.fixture(scope="module")
def catalog() -> tuple[Any, dict[str, Start]]:
    return snapshot.snapshot_live_registrars(), starts()


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, worker_id: str, testrun_uid: str) -> Path:
    base = tmp_path_factory.getbasetemp()
    root = (base if worker_id == "master" else base.parent) / f"contracts-{testrun_uid}"
    root.mkdir(exist_ok=True)
    return root


async def batch(shared: Path, key: str, path: str, start: Start) -> tuple[Calls, dict[str, list[Any]]]:
    # Workers share one provider turn per start and path. Only publish a finished batch.
    root = shared / f"{key}-{path}"
    saved = root.with_suffix(".json")
    with FileLock(str(root.with_suffix(".lock"))):
        if not saved.exists():
            with pytest.MonkeyPatch.context() as patch:
                seen = admission(patch)
                calls = await provider(root, start, path, patch)
                saved.write_text(json.dumps([calls, seen]))
        calls, checks = json.loads(saved.read_text())
        return calls, checks


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ordinary", "empty", "policy"])
@pytest.mark.parametrize("path", [*PROVIDER, *LOCAL])
@pytest.mark.parametrize("n", TOOLS)
async def test_live(n: str, path: str, key: str, shared: Path, catalog: tuple[Any, dict[str, Start]], tmp_path: Path) -> None:
    live, fixtures = catalog
    start = fixtures[key]
    check_rules(n, path, start)
    base, checks = await batch(shared, key, "web", start)
    if path in PROVIDER:
        calls, checks = (base, checks) if path == "web" else await batch(shared, key, path, start)
        actual = calls[n]
    else:
        with pytest.MonkeyPatch.context() as patch:
            checks = admission(patch)
            actual = await sdk(n, start, tmp_path, patch) if path == "mcp" else python_calls(n, start, path, live, patch)
    compare(n, path, start, base[n], actual, checks[n])


@pytest.mark.asyncio
@pytest.mark.parametrize("n", TOOLS)
async def test_web_contract(n: str, shared: Path, catalog: tuple[Any, dict[str, Start]], tmp_path: Path) -> None:
    live, fixtures = catalog
    doc = inventory(live)[n]
    answers = {key: (await batch(shared, key, "web", start))[0] for key, start in fixtures.items()}
    check_sentences(n, live, doc, fixtures, answers)
    if obs._json(doc["web"]) != obs._json(recording(n, answers)):
        renew(n, doc, answers, tmp_path)
        pytest.fail(f"{n} changed. Review the candidate in {tmp_path}")


def test_inventory(catalog: tuple[Any, dict[str, Start]]) -> None:
    live, _ = catalog
    docs = inventory(live)
    pending = [n for n, doc in docs.items() if any(test == "open" for _, test, _ in doc["teaching"])]
    print("verified", len(docs) - len(pending), "open", len(pending), pending, "not begun", len(live.universe) - len(docs), UNPROBED)
