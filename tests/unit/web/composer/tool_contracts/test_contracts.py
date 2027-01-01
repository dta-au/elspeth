"""Discovery contracts. Run with -s to see coverage. A changed Web answer produces a candidate under tmp_path."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID

import pytest
import yaml
from filelock import FileLock
from mcp.types import JSONRPCResponse
from pydantic import ValidationError
from scripts.cicd.composer_teaching import teaching_blocks

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.contracts.freeze import deep_thaw
from elspeth.core.canonical import stable_hash
from elspeth.core.config import LandscapeSettings
from elspeth.web.catalog.knob_schema import lower_model_to_knob_schema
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
from elspeth.web.composer.state import CompositionState, EdgeSpec
from elspeth.web.composer.tools import _dispatch, generation
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.discovery import is_cacheable_discovery_tool, is_discovery_tool
from elspeth.web.composer.tools.wire_projection import wire_tool_definitions
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginAvailability, PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.proposal_admission import staged_admission
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer import test_discovery_prohibited_listing as disclosure
from tests.unit.web.composer import test_pipeline_planner as planner
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint, _empty_state, _mock_catalog
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_pipeline_planner import _budget, _custody, _plan, _response_with_call_id, _text_response
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.test_service import _execution_ready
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
from tests.unit.web.composer.tool_dictionary.surfaces import (
    Carrier,
    EntryPath,
    ObservationRef,
    SurfaceCapability,
    ToolId,
    _unique_json_object,
    eligibility_for,
)
from tests.unit.web.conftest import _make_session
from tests.unit.web.plugin_policy import test_availability as policy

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

STATE, SCHEMA, HELP, MODELS = "get_pipeline_state", "get_plugin_schema", "get_plugin_assistance", "list_models"
PREVIEW, DIFF, EXPLAIN, AUDIT = "preview_pipeline", "diff_pipeline", "explain_validation_error", "get_audit_info"
TARGETS = "inspect_prompt_targets"
READS: dict[str, Row] = {
    STATE: {"component": "full"},
    SCHEMA: {"plugin_type": "transform", "name": "passthrough"},
    HELP: {"plugin_type": "transform", "plugin_name": "passthrough"},
    MODELS: {"provider": "openrouter/", "limit": 1},
    PREVIEW: {},
    DIFF: {},
    EXPLAIN: {"error_text": "no_sinks_configured"},
    AUDIT: {},
    TARGETS: {"node_id": "code_themes"},
}
GROUPS = ((STATE, SCHEMA, HELP, MODELS), (PREVIEW, DIFF, EXPLAIN, AUDIT), (TARGETS,))
CREDITS = {
    GROUPS[0]: ["plugin.schema", "plugin.assistance", "model.catalog"],
    GROUPS[1]: ["pipeline.preview", "pipeline.diff", "validation.code", "audit.info"],
}
CACHEABLE = {*TOOLS, SCHEMA, HELP, MODELS, EXPLAIN, AUDIT}
PENDING = (
    "1 proposed change(s) are pending approval and are not applied, so they do not appear in this diff. "
    "The user must accept them before they take effect."
)
NO_ARGS = (*TOOLS, PREVIEW, DIFF, AUDIT)
MODEL_IDS = ("local", "azure/a", "azure/b", "openrouter/old")
SLUGS = ("maker/b", "maker/a")


def arguments(n: str, strict: bool = False) -> Row:
    if n in NO_ARGS:
        return STRICT if strict else {}
    if n == STATE and strict:
        return dict.fromkeys(("since_start", "field_path", "offset_chars", "expected_sha256")) | READS[n]
    if n == HELP and strict:
        return READS[n] | {"issue_code": None}
    return READS[n]


def preflight(state: CompositionState) -> ValidationResult:
    return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_execution_ready())


async def ready(state: CompositionState, **kwargs: Any) -> ValidationResult:
    return preflight(state)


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


async def provider(root: Path, start: Start, path: str, patch: pytest.MonkeyPatch, names: tuple[str, ...]) -> Calls:
    state, view, _ = start
    route, strict, _, _ = differences(path, state)
    dialect = web._STRICT if strict else ToolContractDialect.NONE
    senior = path.startswith("senior")
    plan = PROVIDER[path][0] == "planner"
    planning_route = route == "planner"
    lead = planning._UNUSABLE_REPLIES if senior else 0
    sessions = build_test_sessions_service(data_dir=root)
    retired = store.record_retired_approvals(sessions)
    patch.setattr(store, "add_waiting_proposal", lambda connection, session_id: None)
    sid = UUID(int=1, version=4)
    with sessions._engine.begin() as conn:
        _make_session(conn, session_id=str(sid), user_id="test-user")
        grant_test_pipeline_user(conn, identity_id="test-user")
        seed_session_operation_fence(conn, str(sid), owner_instance_id=sessions.session_operation_owner_instance_id)
    seen: dict[str, list[Any]] = defaultdict(list)
    invocations: list[Any] = []
    attempts: list[Any] = []
    if planning_route and names == TOOLS:
        # Leave a real information gap for the four inventory reads.
        patch.setattr(planner_authoring_aids, "_DISCOVERY_DIGEST_MAX_PUBLIC_TEXT_BYTES", 1)
        patch.setattr(planner_authoring_aids, "_EXPRESSION_GRAMMAR_MAX_CANONICAL_BYTES", 2048)
        patch.setattr(planner_authoring_aids, "_AIDS_MEMO", {})
    if planning_route:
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
    replies = [_response_with_call_id(f"lead_{i}", GRAMMAR, []) for i in range(lead)]
    for i, extra in enumerate((EXTRA, {}, {})):
        reply = planner._response(*[(n, arguments(n, strict) | extra) for n in names])
        assert reply.choices[0].message.tool_calls
        for call, n in zip(reply.choices[0].message.tool_calls, names, strict=True):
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
            edit = {"patch": {"name": "Earlier"}}
            await sessions.create_composition_proposal(
                session_id=sid,
                session_operation_context=ctx,
                tool_call_id="earlier",
                tool_name="set_metadata",
                summary="Name",
                rationale="Requested",
                affects=("metadata",),
                arguments_json=edit,
                arguments_redacted_json={"patch": "<metadata-patch:name>"},
                base_state_id=store.SAVED_DRAFT,
                actor="composer-web:user:test-user",
                user_message_id=msg.id,
                composer_model_identifier="test",
                composer_model_version="1",
                composer_provider="test",
                composer_skill_hash="a" * 64,
                tool_arguments_hash=stable_hash(edit),
                admission=staged_admission("set_metadata", edit, session_id=sid, state=state),
            )
            settings = _settings_for(dialect).model_copy(update={"data_dir": root, "composer_max_tool_calls_per_turn": len(names)})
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
            if PREVIEW in names:
                patch.setattr(service._preflight, "cached_runtime_preflight", ready)
            if plan:
                origin = PlannerOriginatingMessage(session_id=str(sid), message_id=str(msg.id), content=msg.content, user_id="test-user")
                custody = replace(
                    _custody(root),
                    runtime_preflight=preflight if PREVIEW in names else None,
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
                            max_tool_calls_per_turn=len(names),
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
    assert not retired and all(draft == state for draft in completion.drafts)
    changes = store.counted(completion.holdings[0], completion.holdings[-1], information=obs.Missing.ABSENT, attempt=obs.Missing.ABSENT)
    effects = {
        "chat_messages.added": 52 + 5 * lead if planning_route else 14 + 6 * len(names),
        "sessions.updated_at": 0,
        "quota_provider_attempts.reserved_or_settled": 3 + lead,
        "token_usage_ledger.added": 4 + lead,
    }
    if not planning_route:
        effects["composition_rejection_events"] = len(names)
    assert isinstance(changes.changed, tuple)
    assert {k: b - a for k, a, b in changes.changed} == effects, (names, path)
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
        for n in names:
            check_offer(n, offered[n], strict)
    out: Calls = {n: [] for n in names}
    for inv, item in zip(
        invocations, [r for r in private if r.tool_name in names and r.status in ("success", "arg_error", "failed")], strict=True
    ):
        n = inv.tool_name
        i = len(out[n])
        assert item.tool_call_id == inv.tool_call_id == f"call_{i}_{n}" and item.status == inv.status.value
        assert (item.result.content, item.result.retained_sha256) == (inv.result_canonical, inv.result_hash)
        shown = json.loads(web._feedback(requests[i + 1]["messages"], inv.tool_call_id)[0].text)
        out[n].append({"raw": seen[n][i] if i < len(seen[n]) else None, "wire": shown, "receipt": receipt(inv)})
    for n in names:
        assert len(out[n]) == 3 and len(seen[n]) <= 3, (n, path)
        if planning_route:
            out[n][2]["credits"] = [list(planning._information(a)[1]) for a in attempts[lead:]]
    return out


# These tools have one legal semantic value, so there is no handler failure case.
PLAIN = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
MARKED = PLAIN | {"properties": {"_elspeth_no_arguments": {"type": "boolean", "enum": [True]}}, "required": list(STRICT)}
STRICT_TEXT = 'This tool takes no semantic arguments. Call it with {"_elspeth_no_arguments": true} exactly.'
UNPROBED = {"wire root type": "The wire decoder only receives objects. Non-objects fail at framing."}
TEXT = {"type": "string"}
FAMILY = TEXT | {"enum": ["source", "transform", "sink"]}
FIELDS: dict[str, Row] = {
    STATE: {
        "component": TEXT,
        "field_path": TEXT | {"maxLength": 512},
        "offset_chars": {"type": "integer", "minimum": 0},
        "expected_sha256": TEXT | {"pattern": "^[0-9a-f]{64}$"},
        "since_start": {"type": "boolean"},
    },
    SCHEMA: {"plugin_type": FAMILY, "name": TEXT},
    HELP: {"plugin_type": FAMILY, "plugin_name": TEXT, "issue_code": {"type": ["string", "null"]}},
    MODELS: {"provider": TEXT, "limit": {"type": "integer", "minimum": 1, "default": 50}},
    EXPLAIN: {"error_text": TEXT},
    TARGETS: {"node_id": TEXT},
}
REQUIRED = {SCHEMA: ["plugin_type", "name"], HELP: ["plugin_type", "plugin_name"], EXPLAIN: ["error_text"], TARGETS: ["node_id"]}


def check_offer(n: str, offer: Row, strict: bool) -> None:
    if n not in NO_ARGS:
        desc = _DECLARATIONS_BY_NAME[n].description
        schema = _dispatch._closed_root_schema(n)
        if strict:
            desc = desc.replace("Omit ``issue_code`` (or pass null)", "Pass null for ``issue_code``")
        assert offer["description"] == desc
        assert offer.get("strict") is (True if strict else None)
        params = offer["parameters"]
        if strict:
            assert params["additionalProperties"] is False
            assert set(params["required"]) == params["properties"].keys() == schema["properties"].keys()
            for key, field in schema["properties"].items():
                expected = field["type"]
                if key not in schema["required"] and isinstance(expected, str):
                    expected = [expected, "null"]
                assert params["properties"][key]["type"] == expected
        else:
            assert params == schema
        return
    assert offer["description"] == _DECLARATIONS_BY_NAME[n].description + (" " + STRICT_TEXT if strict else "")
    assert obs._json(offer["parameters"]) == obs._json(MARKED if strict else PLAIN)
    assert offer.get("strict") is (True if strict else None)


def check_rules(n: str, path: str, start: Start) -> None:
    route, strict, _, _ = differences(path, start[0])
    decl = _DECLARATIONS_BY_NAME[n]
    model = decl.binding.model.model_json_schema()
    schema = _dispatch._closed_root_schema(n)
    args = arguments(n)
    invalid: list[Any] = [[], args | EXTRA]
    if n in NO_ARGS:
        assert {k: v for k, v in model.items() if k not in ("title", "description")} == {k: v for k, v in PLAIN.items() if k != "required"}
        assert schema == PLAIN
    else:
        fields = {k: {a: b for a, b in v.items() if a != "description"} for k, v in schema["properties"].items()}
        assert fields == FIELDS[n] and schema["required"] == REQUIRED.get(n, [])
        assert model["additionalProperties"] is schema["additionalProperties"] is False
        assert model["properties"].keys() == schema["properties"].keys()
        assert set(model.get("required", [])) == set(schema["required"])
        for field in schema["properties"]:
            invalid.append(args | {field: []})
            if field != "issue_code":
                invalid.append(args | {field: None})
        for field in schema["required"]:
            invalid.append({k: v for k, v in args.items() if k != field})
        if n in (HELP, SCHEMA):
            invalid.append(args | {"plugin_type": "other"})
        if n == MODELS:
            invalid.append(args | {"limit": 0})
            assert decl.binding.model.model_validate({}).model_dump()["limit"] == 50
        if n == STATE:
            invalid.extend(args | bad for bad in ({"offset_chars": -1}, {"expected_sha256": "short"}, {"field_path": "x" * 513}))
    for value in invalid:
        if n in NO_ARGS or value == args | EXTRA:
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
    if n not in NO_ARGS:
        dialect = web._STRICT if strict else ToolContractDialect.NONE
        good = decoder(n, dialect, arguments(n, strict))
        assert good.semantic == args and good.wire_conformant
        if strict and n in (STATE, MODELS):
            assert decoder(n, dialect, dict.fromkeys(FIELDS[n])).semantic == {}
        assert not decoder(n, dialect, arguments(n, strict) | EXTRA).wire_conformant
    elif strict:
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
    context = ToolContext(catalog=view, plugin_snapshot=view.snapshot, current_state_id=str(store.SAVED_DRAFT))
    if n in (DIFF, PREVIEW):
        context = replace(context, baseline=state, baseline_kind="request_start", runtime_preflight=preflight)

        def execute(*a: Any, **kw: Any) -> ToolResult:
            return execute_tool(*a, **kw, baseline=state, baseline_kind="request_start", runtime_preflight=preflight)

        patch.setattr(direct, "execute_tool", execute)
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
    for key, args in (("extra", arguments(n) | EXTRA), ("read", arguments(n))):
        ref = ObservationRef(ToolId(n), key, path)
        for inputs in (INPUTS, discovery._DISCOVERY_INPUTS):
            patch.setitem(inputs, (n, key), json.dumps(args))
        run = (
            discovery._execute(ref, surface, state, context) if path == "discovery" else direct._execute(ref, surface, state, context, key)
        )
        assert run.after == state
        if n in NO_ARGS or key == "extra":
            assert run.admitted == ("{}" if key == "read" else None)
        else:
            assert run.admitted and json.loads(run.admitted) == args
        result.append({"raw": raw(run.actual), "receipt": receipt(run.invocation)})
    return result


async def sdk(n: str, start: Start, root: Path, patch: pytest.MonkeyPatch) -> list[Row]:
    state, view, _ = start
    manager = SessionManager(root)
    manager.save(mcp._SESSION, state)
    if n == TARGETS:
        ids = count(1)
        patch.setattr(server, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(ids), version=4)))
    # MCP always runs as a trained operator. Supply the same visible catalog at its input.
    instance = server.create_server(
        view, root, runtime_preflight=ready if n == PREVIEW else None, runtime_preflight_settings_hash="a" * 64 if n == PREVIEW else None
    )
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
        for args in (arguments(n) | EXTRA, arguments(n)):
            response = mcp._result(await ask("tools/call", {"name": n, "arguments": args}))
            (block,) = response.content
            assert response.isError is ("extra" in args) and block.type == "text"
            answers.append(json.loads(block.text))
        records = mcp._reload(events_sidecar_path(root, mcp._SESSION), n)
        await mcp._save(ask)
    assert manager.checkout(mcp._SESSION).state == state
    assert mcp._recorded_tools(root) == ["load_session", n, n, "save_session"]
    assert {p.name for p in root.iterdir()} == {f"{mcp._SESSION}.json", f"{mcp._SESSION}.events.jsonl", f".{mcp._SESSION}.lock"}
    return [{"raw": x, "wire": y, "receipt": receipt(z)} for x, y, z in zip(seen[n], answers, records, strict=True)]


# A strict envelope fails before semantic admission.
# Web checks at the batch, cache and executor, MCP at its adapter and executor.
REDACTED: Row = {"_redaction_status": "invalid_tool_arguments", "error_class": "ToolArgumentError"}


def compare(n: str, path: str, start: Start, base: list[Row], actual: list[Row], checks: list[Any]) -> None:
    route, strict, passes, has_receipt = differences(path, start[0])
    provider_path = path in PROVIDER
    assert is_cacheable_discovery_tool(n) is (n in CACHEABLE)
    if provider_path:
        first, repeat = actual[1:]
        cached = route == "loop" and n in CACHEABLE
        assert repeat["receipt"]["hit"] is cached, (n, path)
        assert obs._json(repeat["raw"]) == obs._json(None if cached else first["raw"]), (n, path)
        assert obs._json(repeat["wire"]) == obs._json(first["wire"]), (n, path)
        assert obs._json(repeat["receipt"]) == obs._json(first["receipt"] | {"hit": cached}), (n, path)
        if route == "planner" and n in READS:
            earned_classes = next(classes for group, classes in CREDITS.items() if n in group)
            assert repeat["credits"] == [[], earned_classes, [], []], (n, path, repeat["credits"])
        elif route == "planner":
            credit = ["expression.grammar", "catalog.details.source", "catalog.selection", "catalog.details.sink"]
            index = TOOLS.index(n)
            earned = repeat["credits"]
            assert [turn.count(credit[index]) for turn in earned] == [0, 1, 0, 0], (n, path)
            assert earned[1][index] == credit[index] and all(set(turn) <= set(credit) for turn in earned), (n, path)
        actual = actual[:2]
    if route == "loop" and n not in CACHEABLE:
        passes = 4
    if route == "include_state" and n == PREVIEW:
        passes = 3
    marker = strict and n in NO_ARGS
    args = arguments(n)
    assert checks == ([] if marker else [args | EXTRA]) + [args] * passes, (n, path, checks)
    base = base[:2]
    for i, (ref, got) in enumerate(zip(base, actual, strict=True)):
        expected = deepcopy(ref["wire"])
        if i and n == DIFF:
            assert expected["post_call_hints"] == [PENDING]
            if route != "loop":
                del expected["post_call_hints"]
        sent: Row = args | EXTRA if not i else args
        if marker and not i:
            assert got["raw"]["code"] == "invalid_wire_envelope"
            expected = {"success": False, "error_code": "invalid_wire_envelope", "error": STRICT_TEXT.replace("This tool", f"Tool '{n}'")}
            sent = REDACTED if route == "loop" else {"_invalid_wire_arguments": True, "field_count": 2}
        elif route == "return_error" and not i:
            assert got["raw"]["success"] is False and got["raw"]["data"] == expected
            assert got["raw"]["updated_state"] == start[0].to_dict()
        else:
            wanted = deepcopy(ref["raw"])
            if i and route == "include_state":
                trained = PluginAvailabilitySnapshot.for_trained_operator(start[1])
                wanted = wanted | {"_validation_snapshot_hash": trained.snapshot_hash}
                if n == DIFF:
                    for value in (wanted, expected):
                        assert value["data"].pop("baseline_kind") == "request_start"
                if n == TARGETS:
                    for value in (wanted, expected):
                        value["data"]["state_id"] = f"{UUID(int=1, version=4).hex}:1"
            assert obs._json(got["raw"]) == obs._json(wanted), (path, n, i)
        if route == "include_state":
            if i:
                expected["state"] = start[0].to_dict()
            else:
                sent = REDACTED | {"field_count": len(sent)}
        if route == "retain_hints" and i and n in ("list_sources", "list_sinks"):
            summaries = start[1].list_sources() if n == "list_sources" else start[1].list_sinks()
            for row, summary in zip(expected["data"]["available"], summaries, strict=True):
                row["composer_hints"] = summary.model_dump(mode="json")["composer_hints"]
        if i and n == SCHEMA and route == "planner":
            (cls,) = [c for c in start[2]["list_transforms"] if c.name == "passthrough"]

            def constraints(value: Any) -> Any:
                prose = {"title", "description", "examples", "example", "$comment"}
                prose.update({"composer_description", "composer_placeholder", "composer_tier"})
                if isinstance(value, dict):
                    return {k: constraints(v) for k, v in value.items() if k not in prose}
                return [constraints(v) for v in value] if isinstance(value, list) else value

            knobs = lower_model_to_knob_schema(cls.config_model, plugin_kind="transform", plugin_name=cls.name)
            fields = [{k: v for k, v in f.items() if k not in {"label", "description", "placeholder", "tier"}} for f in knobs["fields"]]
            shape = {
                "json_schema": constraints(cls.config_model.model_json_schema()),
                "knob_schema": {"fields": fields},
                "aggregation_output_modes": [],
            }
            shared = ("composer_hints", "usage_when_not_to_use", "web_config_authority", "secret_requirements")
            compact = shape | {"plugin_id": "transform/passthrough", "schema_hash": stable_hash(shape)}
            compact.update({k: expected["data"][k] for k in shared})
            assert obs._json(got["wire"]) == obs._json(expected | {"data": compact})
        elif provider_path or route == "include_state":
            assert obs._json(got["wire"]) == obs._json(expected), (path, n, i)
        if i and n == PREVIEW and route == "planner":
            assert [item["id"] for item in got["wire"]["data"]["nodes"]] == [node.id for node in start[0].nodes]
        rec = None
        if has_receipt:
            if i and n == DIFF and route == "loop":
                expected["post_call_hints"] = [{"text": PENDING, "requires_tools": []}]
            if i and n in (SCHEMA, HELP) and route != "include_state":
                schema = start[1].get_schema("transform", "passthrough")
                expected["data"]["composer_hints"] = [h.to_wire() for h in schema.composer_hints]
            rec = {
                "args": sent,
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
    texts = [description, STRICT_TEXT] if n in NO_ARGS else [description]
    for b in passages:
        if not b.text.strip() or not (any(scope.tool == n for scope in b.scopes) if b.scopes else b.implicit_tool == n):
            continue
        if n in (MODELS, AUDIT):
            for bullet in re.split(r"\n(?=- )", b.text):
                text = " ".join(bullet.split())
                if n in text:
                    texts.append(text)
                elif n == AUDIT:
                    texts.extend(s for s in language.sentences(text) if s.startswith("A pending source requirement"))
        else:
            texts.append(" ".join(b.text.split()))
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


def read_teaching(n: str, live: Any, repair: str) -> list[str]:
    texts = taught(n, live)
    if n == AUDIT:
        texts = [s.partition(" (security boundary")[0] for s in texts]
    for field in _dispatch._closed_root_schema(n)["properties"].values():
        texts.extend(language.sentences(field["description"]))
    strict = next(t["function"] for t in wire_tool_definitions(web._STRICT) if t["function"]["name"] == n)
    if n not in NO_ARGS:
        for item in (strict, *strict["parameters"]["properties"].values()):
            texts.extend(s for s in language.sentences(item["description"]) if s not in texts)
    if repair:
        texts.extend(language.sentences(repair))
    return texts


def check_read(n: str, live: Any, doc: Row, fixtures: dict[str, Start], calls: list[Row]) -> None:
    state, view, classes = fixtures["ordinary"]
    refusal, ok = (r["wire"] for r in calls[:2])
    assert refusal["success"] is False and refusal["error_code"] == "schema_validation"
    repair = "This tool takes no arguments. Call it with {}." if n in NO_ARGS else ""
    if n == MODELS:
        repair = "Remove unsupported root properties. Allowed properties: limit, provider."
    assert refusal.get("repair_instruction") == (repair or None)
    assert ok["success"] is True and ok["affected_nodes"] == [] and ok["version"] == state.version
    assert calls[1]["raw"]["updated_state"] == state.to_dict()
    data = ok["data"]
    (node,) = state.nodes
    (output,) = state.outputs

    def query(args: Row, current: CompositionState = state, **kwargs: Any) -> ToolResult:
        result = execute_tool(n, args, current, view, plugin_snapshot=view.snapshot, **kwargs)
        assert result.updated_state == current and not result.affected_nodes
        return result

    if n == STATE:
        assert data["inspection"] == {
            "requested_component": "full",
            "resolved_component": "full",
            "accepted_full_state_aliases": ["", "full", "all", "pipeline"],
        }
        assert data["metadata"] == {"name": state.metadata.name, "description": state.metadata.description}
        assert not state.edges and data["edges"] == []
        edge = EdgeSpec("link", "source", node.id, "on_success", "rows")
        assert raw(query({}, replace(state, edges=(edge,))))["data"]["edges"] == [asdict(edge)]
        src = state.sources["source"]
        sources = {
            "source": {
                "plugin": src.plugin,
                "on_success": src.on_success,
                "on_validation_failure": src.on_validation_failure,
                "options": deep_thaw(src.options),
                "description": src.description,
            }
        }
        step = {
            "id": node.id,
            "node_type": node.node_type,
            "plugin": node.plugin,
            "input": node.input,
            "on_success": node.on_success,
            "on_error": node.on_error,
            "options": deep_thaw(node.options),
            **dict.fromkeys(
                ["condition", "routes", "fork_to", "branches", "policy", "merge", "trigger", "output_mode", "expected_output_count"]
            ),
            **dict.fromkeys(["timeout_seconds", "description", "scope_name", "scope_opener", "scope_policy"]),
        }
        sink = {
            "sink_name": output.name,
            "plugin": output.plugin,
            "options": deep_thaw(output.options),
            "on_write_failure": output.on_write_failure,
            "description": output.description,
        }
        assert data["sources"] == sources and data["nodes"] == [step] and data["outputs"] == [sink]
        for alias in ("all", "", "pipeline", None):
            other = raw(query({} if alias is None else {"component": alias}))["data"]
            assert other == data | {"inspection": data["inspection"] | {"requested_component": alias}}
        missing = query({"component": "absent"})
        assert not missing.success and "not found" in missing.validation.errors[0].message
        node_id = node.id
        for component, expected in ((node_id, {"node": step}), ("main", {"output": sink}), ("source", {"sources": sources})):
            assert raw(query({"component": component}))["data"] == expected
        whole = raw(query({"component": "main", "field_path": ""}))["data"]
        assert whole["encoding"] == "json" and json.loads(whole["content"]) == {"output": sink}
        flat = raw(query({"component": "set_pipeline_arguments"}))["data"]
        assert "source" in flat and "sources" not in flat
        pipeline = _dispatch._closed_root_schema("set_pipeline")
        families = pipeline["properties"]
        assert pipeline["oneOf"] == [{"required": ["source"]}, {"required": ["sources"]}]
        assert set(families) == {"source", "sources", "nodes", "edges", "outputs", "metadata"}
        singular = families["source"]["properties"]
        assert set(singular) == {"plugin", "blob_id", "options", "on_success", "on_validation_failure", "description", "inline_blob"}
        assert set(singular["inline_blob"]["properties"]) == {"filename", "mime_type", "content", "description"}
        named = families["sources"]["additionalProperties"]["properties"]
        assert set(named) == set(singular) - {"inline_blob"}
        assert named["blob_id"] == singular["blob_id"]
        assert "pending interpretation" in flat["nodes"][0]["options"]["prompt_template"]
        decode = vars(tool_batch)["decode_wire_arguments"]
        assert deep_thaw(decode("set_pipeline", ToolContractDialect.NONE, {"pipeline": flat}).semantic) == flat
        with pytest.raises(ToolArgumentError):
            decode("set_pipeline", ToolContractDialect.NONE, flat)
        for component, field, value in (
            (node_id, "/input", state.nodes[0].input),
            (node_id, "/node/input", state.nodes[0].input),
            (node_id, "/options/system_prompt", state.nodes[0].options["system_prompt"]),
            ("main", "/options/path", state.outputs[0].options["path"]),
            ("source", "/on_success", state.sources["source"].on_success),
            ("source", "/sources/source/on_success", state.sources["source"].on_success),
        ):
            args = {"component": component, "field_path": field}
            digest = sha256(value.encode()).hexdigest()
            page = {
                "content": value,
                "field_path": field,
                "encoding": "text",
                "view": "field",
                "sha256": digest,
                "offset_chars": 0,
                "next_offset_chars": None,
                "total_chars": len(value),
            }
            assert raw(query(args))["data"] == page
            assert not query(args | {"offset_chars": 1}).success
            assert not query(args | {"offset_chars": 1, "expected_sha256": "0" * 64}).success
            assert not query(args | {"offset_chars": len(value) + 1, "expected_sha256": digest}).success
            continued = query(args | {"offset_chars": 1, "expected_sha256": digest})
            assert raw(continued)["data"] == page | {"content": value[1:], "offset_chars": 1}
        revised = replace(state, metadata=replace(state.metadata, name="After"), outputs=(), version=2)
        delta = query({"since_start": True}, revised, baseline=state, baseline_kind="request_start")
        assert raw(delta)["data"] == {
            "baseline_kind": "request_start",
            "from_version": state.version,
            "projection": "identity_keyed_components",
            "changes": [
                {"operation": "set", "path": ["metadata", "name"], "value": revised.metadata.name},
                {"operation": "remove", "path": ["outputs", output.name]},
                {"operation": "remove", "path": ["outputs_order", "0"]},
            ],
        }
        assert not query({"since_start": True, "component": "source"}, baseline=state, baseline_kind="request_start").success
        assert not query({"since_start": True}).success
        multiple = replace(state, sources={"one": src, "two": src})
        assert set(raw(query({"component": "source"}, multiple))["data"]["sources"]) == {"one", "two"}
        assert not query({"component": "source", "field_path": "/on_success"}, multiple).success
        assert raw(query({"component": "source", "field_path": "/sources/two/on_success"}, multiple))["data"]["content"] == src.on_success
        for alias in ("full", "all", "pipeline"):
            named = replace(state, nodes=(replace(node, id=alias),))
            assert raw(query({"component": alias}, named))["data"]["node"]["id"] == alias
            named = replace(state, outputs=(replace(output, name=alias),))
            assert raw(query({"component": alias}, named))["data"]["output"]["sink_name"] == alias
            named = replace(state, sources={alias: src, "two": src})
            assert set(raw(query({"component": alias}, named))["data"]["sources"]) == {alias}
        assert raw(query({"component": "two", "field_path": "/sources/two/on_success"}, multiple))["data"]["content"] == src.on_success
        ordered = replace(multiple, sources={"two": src, "one": src})
        reordered = query({"since_start": True}, ordered, baseline=multiple, baseline_kind="request_start")
        assert raw(reordered)["data"]["changes"] == [{"operation": "set", "path": ["sources_order"], "value": ["two", "one"]}]
        large = replace(state, outputs=(replace(output, description="x" * 32768),))
        bounded = raw(query({"component": "main", "field_path": ""}, large))["data"]
        assert 0 < len(bounded["content"]) == bounded["next_offset_chars"] < bounded["total_chars"]
    elif n in (SCHEMA, HELP):
        (cls,) = [c for c in classes["list_transforms"] if c.name == "passthrough"]
        info = view.get_schema("transform", cls.name)
        guidance = cls.get_agent_assistance(issue_code=None)
        hints = [h.text for h in guidance.composer_hints]
        assert hints and hints == [h.text for h in info.composer_hints]
        if n == SCHEMA:
            assert data == info.model_dump(mode="json") | {"composer_hints": hints}
            assert data["usage_when_not_to_use"] == cls.usage_when_not_to_use
            assert data["json_schema"] == cls.config_model.model_json_schema()
            assert not cls.is_batch_aware and data["aggregation_output_modes"] == []
            restricted = fixtures["policy"][1]
            profile = execute_tool(n, {"plugin_type": "source", "name": "llm"}, state, restricted, plugin_snapshot=restricted.snapshot)
            assert profile.success and profile.updated_state == state
            card = raw(profile)["data"]
            assert card["web_config_authority"] == "operator_profiled"
            assert card["json_schema"]["properties"]["profile"]["enum"] == ["house"]
        else:
            identity = READS[n] | {"issue_code": None, "examples": [], "suggested_fixes": []}
            assert data == identity | {"summary": guidance.summary, "composer_hints": hints}
            explicit = query(READS[n] | {"issue_code": None})
            structured = [{"text": text, "requires_tools": []} for text in hints]
            assert raw(explicit)["data"] == identity | {"summary": guidance.summary, "composer_hints": structured}
            unknown_issue = READS[n] | {"issue_code": "absent"}
            absent = query(unknown_issue)
            assert cls.get_agent_assistance(issue_code="absent") is None and absent.success
            assert raw(absent)["data"] == unknown_issue | {"summary": None, "examples": [], "suggested_fixes": [], "composer_hints": []}
        name_key = "name" if n == SCHEMA else "plugin_name"
        for family in ("source", "sink"):
            selection = {"plugin_type": family, name_key: "csv"}
            card = raw(query(selection))["data"]
            assert all(card[k] == v for k, v in selection.items())
        missing = query(READS[n] | {"name" if n == SCHEMA else "plugin_name": "absent"})
        assert not missing.success and missing.validation.errors[0].error_code == PluginUnavailableReason.NOT_INSTALLED.value
    elif n == MODELS:
        assert data == {"models": [min(SLUGS)], "count": len(SLUGS), "truncated": True}
        summary = raw(query({}))["data"]
        assert summary["providers"] == {"": 1, "azure": 2, "openrouter": len(SLUGS)}
        assert summary["total_models"] == len(MODEL_IDS) - 1 + len(SLUGS) and "provider" in summary["hint"]
        for provider, ids in (("azure/", MODEL_IDS[1:3]), ("", MODEL_IDS[:1]), ("absent/", ())):
            assert raw(query({"provider": provider}))["data"] == {"models": list(ids), "count": len(ids), "truncated": False}
    elif n == PREVIEW:
        assert ok["validation"]["is_valid"] is True
        assert ok["runtime_preflight"]["is_valid"] is True and data["preview_errors"] == []
        assert data["preview_is_valid"] is True and data["proof_diagnostics"] == []
        assert data["sources"] == {
            name: {"plugin": s.plugin, "on_success": s.on_success, "has_schema_config": "schema" in s.options}
            for name, s in state.sources.items()
        }
        assert data["nodes"] == [{"id": x.id, "node_type": x.node_type, "plugin": x.plugin} for x in state.nodes]
        assert data["outputs"] == [{"name": o.name, "plugin": o.plugin} for o in state.outputs]
        assert (data["node_count"], data["output_count"]) == (len(state.nodes), len(state.outputs))
        assert not node.options["required_input_fields"] and output.options["schema"] == {"mode": "observed"}
        assert data["edge_contracts"] == []
        skipped = raw(query({}))["data"]
        assert skipped["preview_is_valid"] is False and skipped["preview_errors"][0]["error_code"] == "runtime_preflight_not_run"
    elif n == DIFF:
        empty: Row = {"added": [], "removed": [], "modified": []}
        assert data == {
            "baseline_kind": "request_start",
            "from_version": state.version,
            "sources_changed": False,
            "metadata_changed": False,
            "nodes": empty,
            "outputs": empty,
            "edges": empty,
            "warnings_introduced": [],
            "warnings_resolved": [],
            "total_changes": 0,
        }
        baseline = replace(state, metadata=replace(state.metadata, name="Before"), outputs=())
        result = query({}, replace(state, version=2), baseline=baseline, baseline_kind="request_start")
        assert result.to_dict()["version"] == 2
        changed = raw(result)["data"]
        assert changed["baseline_kind"] == "request_start"
        assert changed["from_version"] == baseline.version and changed["metadata_changed"] is True
        assert changed["total_changes"] == 2 and changed["outputs"] == empty | {"added": [state.outputs[0].name]}
        unavailable = query({})
        assert not unavailable.success and unavailable.to_dict()["validation"]["errors"][0]["error_code"] == "diff_baseline_unavailable"
        assert unavailable.to_dict()["data"] == {"error": "No comparison baseline is available.", "error_code": "diff_baseline_unavailable"}
        (source,) = state.sources.values()
        pair = replace(state, sources={"first": source, "second": source})
        reordered = replace(pair, sources={"second": source, "first": source})
        by_order = raw(query({}, reordered, baseline=pair, baseline_kind="request_start"))["data"]
        assert by_order["order_changed"] == ["sources"] and by_order["total_changes"] == 1
        assert by_order["sources_changed"] is False
    elif n == EXPLAIN:
        errors = replace(state, outputs=()).validate().errors
        (code,) = [e.error_code for e in errors if e.error_code == "no_sinks_configured"]
        assert data["error_code"] == data["error_text"] == code
        assert "no outputs" in data["explanation"] and "at least one outputs[]" in data["suggested_fix"]
        message = next(e.message for e in errors if e.error_code == code)
        assert raw(query({"error_text": message}))["data"]["error_text"] == message
        assert raw(query({"error_text": f"Problem: {code}"}))["data"]["error_code"] == code
        unknown = raw(query({"error_text": "absent"}))["data"]
        assert unknown["explanation"] == "The text does not match any known validation message or closed error_code."
        assert "error_code" not in unknown and unknown["error_text"] == "absent" and code in unknown["suggested_fix"]
    elif n == AUDIT:
        with pytest.raises(ValidationError, match="mandatory"):
            LandscapeSettings.model_validate({"enabled": False})
        settings = LandscapeSettings.model_validate({})
        assert data.keys() == {"enabled", "composer_modifiable", "summary", "audit_export_summary"}
        assert data["enabled"] is settings.enabled is True and data["composer_modifiable"] is False
        assert "landscape" not in _dispatch._closed_root_schema("set_pipeline")["properties"]
        assert data["summary"].startswith("Landscape audit is mandatory and always on for every pipeline run.")
        assert "by the operator at deploy time. Composer cannot change it." in data["summary"]
        assert data["audit_export_summary"].startswith("A separate optional feature ('landscape.export') can copy each run's audit data")
        assert "operator-configured and is not currently composer-controllable" in data["audit_export_summary"]
    else:
        assert n == TARGETS
        texts: list[tuple[Row, str]] = [
            ({"kind": "node_option", "node_id": node.id, "option": "system_prompt"}, node.options["system_prompt"])
        ]
        texts.extend(
            ({"kind": "prompt_part", "node_id": node.id, "part_index": i}, part["text"])
            for i, part in enumerate(node.options["prompt_template_parts"])
            if part["kind"] == "text"
        )
        targets = [
            {"target": target, "length_chars": len(text), "size_bytes": len(text.encode()), "sha256": sha256(text.encode()).hexdigest()}
            for target, text in texts
        ]
        assert data == {"state_id": str(store.SAVED_DRAFT), "targets": targets}
        inline = replace(state, nodes=(replace(node, options={"prompt_template": "Ω"}),))
        inspected = query(READS[n], inline, current_state_id=str(store.SAVED_DRAFT))
        target = {"kind": "node_option", "node_id": node.id, "option": "prompt_template"}
        entry = {"target": target, "length_chars": 1, "size_bytes": 2, "sha256": sha256("Ω".encode()).hexdigest()}
        assert raw(inspected)["data"] == {"state_id": str(store.SAVED_DRAFT), "targets": [entry]}
        missing = query({"node_id": "absent"})
        assert not missing.success and missing.validation.errors[0].error_code == "node_not_found"
    proofs = doc["teaching"]
    assert [s for s, _, _ in proofs] == read_teaching(n, live, repair)
    # Only these teaching entries have assertions. Renewing an answer cannot grant a new proof.
    checked = {
        STATE: (
            1,
            3,
            5,
            6,
            7,
            20,
            21,
            22,
            23,
            24,
            25,
            28,
            29,
            30,
            31,
            32,
            34,
            35,
            36,
            45,
            55,
            56,
            59,
            61,
            62,
            63,
            64,
            65,
            66,
            68,
            69,
            70,
            71,
            72,
            73,
            74,
            75,
            76,
            80,
            81,
        ),
        SCHEMA: (1, 2, 3, 8, 13, 16, 17),
        HELP: (9, 12, 14, 16, 18),
        MODELS: (1, 2, 3, 5, 12, 13, 14, 15, 16, 17, 18, 19),
        PREVIEW: (3, 4, 9, 12, 13),
        DIFF: (3, 7, 10, 11, 13, 14, 15, 18, 19),
        EXPLAIN: (1, 2, 3, 4, 9, 10),
        AUDIT: (1, 6, 7, 8, 10, 11),
        TARGETS: (1, 2, 3, 4, 8, 9),
    }
    assert tuple(i for i, (_, label, _) in enumerate(proofs, 1) if label not in ("open", "known")) == checked[n]
    for sentence, test, source in proofs:
        assert source.strip() and test in ("open", "known", "check_read", "check_rules", "check_discovery", "compare")
        if test == "check_discovery":
            check_discovery(sentence)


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
    if n in READS:
        # Keep the live comparisons exact, but avoid repeating the standing draft diagnostics and long prose.
        (variant,) = variants
        answer = deepcopy(variant["steps"][1]["answer"])
        answer["validation"] = stable_hash(answer["validation"])
        if n == AUDIT:
            answer["data"] = stable_hash(answer["data"])
        variant["steps"][1]["answer"] = answer
    return {"variants": variants, "blocks": shared}


def renew(n: str, doc: Row, answers: dict[str, Calls], destination: Path) -> None:
    """Write a candidate with the same reviewed teaching. Only plain Web calls can supply the answers."""
    doc = doc | {"web": recording(n, answers)}
    if n in READS:
        rows = ",\n    ".join(json.dumps(row, ensure_ascii=False) for row in doc["teaching"])
        body = ",\n  ".join(f'"{k}": {json.dumps(v, ensure_ascii=False)}' for k, v in doc.items() if k != "teaching")
        text = '{\n  "teaching": [\n    ' + rows + "\n  ],\n  " + body + "\n}"
    else:
        text = json.dumps(doc, ensure_ascii=False, indent=2)
    (destination / f"{n}.json").write_text(text + "\n")


def reviewed(n: str, rows: list[list[str]]) -> list[list[str]]:
    """Only an identical sentence can inherit a review. Keep generated proofs exact."""
    path = HERE / f"{n}.json"
    old = json.loads(path.read_text(), object_pairs_hook=_unique_json_object)["teaching"] if path.exists() else []
    labels = {text: (label, reason) for text, label, reason in old}
    for row in rows:
        text, proof, _ = row
        if text not in labels:
            row[1:] = ["", ""]
            continue
        label, reason = labels[text]
        assert label.strip(), (n, text)
        if proof in ("open", "known"):
            assert label == "advice" or (label == "open" and reason.strip()), (n, text)
            row[1:] = [label, reason]
    return rows


def inventory(live: Any) -> dict[str, Row]:
    files = {file.stem: file for file in HERE.glob("*.json")}
    assert "generate_yaml" in live.mcp_management and "generate_yaml" not in live.web_none
    for n in READS:
        assert n in live.web_none and n in live.web_strict and n in live.mcp and n in live.discovery
        assert (n in live.planner_none) == (n in live.planner_strict) == (n != TARGETS)
    assert sorted(files) == sorted(live.universe)
    docs = {n: json.loads(file.read_text(), object_pairs_hook=_unique_json_object) for n, file in files.items()}
    for n, doc in docs.items():
        assert doc.get("teaching") and all(label.strip() and (label != "open" or reason.strip()) for _, label, reason in doc["teaching"]), n
        variants = doc["mcp" if n in live.mcp_management else "web"]["variants"]
        assert variants and all(v["steps"] for v in variants), n
    return docs


@pytest.fixture(scope="module")
def catalog() -> tuple[Any, dict[str, Start]]:
    return snapshot.snapshot_live_registrars(), starts()


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch, n: str) -> None:
    if n in GROUPS[0]:
        monkeypatch.setattr(generation, "read_litellm_model_list", lambda: MODEL_IDS)
        monkeypatch.setattr(generation, "get_catalog_values", lambda key: {"openrouter": frozenset(SLUGS)}[key])


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, worker_id: str, testrun_uid: str) -> Path:
    base = tmp_path_factory.getbasetemp()
    root = (base if worker_id == "master" else base.parent) / f"contracts-{testrun_uid}"
    root.mkdir(exist_ok=True)
    return root


async def batch(shared: Path, key: str, path: str, start: Start, n: str) -> tuple[Calls, dict[str, list[Any]]]:
    # Workers share one provider turn per start and path. Only publish a finished batch.
    names = TOOLS if n in TOOLS else next(group for group in GROUPS if n in group)
    root = shared / f"{key}-{path}-{names[0]}"
    saved = root.with_suffix(".json")
    with FileLock(str(root.with_suffix(".lock"))):
        if not saved.exists():
            with pytest.MonkeyPatch.context() as patch:
                seen = admission(patch)
                calls = await provider(root, start, path, patch, names)
                saved.write_text(json.dumps([calls, seen]))
        calls, checks = json.loads(saved.read_text())
        return calls, checks


@pytest.mark.asyncio
@pytest.mark.usefixtures("models")
@pytest.mark.parametrize(
    ("key", "path", "n"),
    [
        (key, path, n)
        for n in (*TOOLS, *READS)
        for path in (*PROVIDER, *LOCAL)
        if n != TARGETS or path in LOCAL or PROVIDER[path][0] == "loop"
        for key in (("ordinary", "empty", "policy") if n in TOOLS else ("ordinary",))
    ],
)
async def test_live(n: str, path: str, key: str, shared: Path, catalog: tuple[Any, dict[str, Start]], tmp_path: Path) -> None:
    live, fixtures = catalog
    start = fixtures[key]
    check_rules(n, path, start)
    base, checks = await batch(shared, key, "web", start, n)
    if path in PROVIDER:
        calls, checks = (base, checks) if path == "web" else await batch(shared, key, path, start, n)
        actual = calls[n]
    else:
        with pytest.MonkeyPatch.context() as patch:
            checks = admission(patch)
            actual = await sdk(n, start, tmp_path, patch) if path == "mcp" else python_calls(n, start, path, live, patch)
    compare(n, path, start, base[n], actual, checks[n])


@pytest.mark.asyncio
@pytest.mark.usefixtures("models")
@pytest.mark.parametrize("n", (*TOOLS, *READS))
async def test_web_contract(n: str, shared: Path, catalog: tuple[Any, dict[str, Start]], tmp_path: Path) -> None:
    live, fixtures = catalog
    doc = inventory(live)[n]
    keys = list(fixtures) if n in TOOLS else ["ordinary"]
    answers = {key: (await batch(shared, key, "web", fixtures[key], n))[0] for key in keys}
    if n in READS:
        check_read(n, live, doc, fixtures, answers["ordinary"][n])
    else:
        check_sentences(n, live, doc, fixtures, answers)
    if obs._json(doc["web"]) != obs._json(recording(n, answers)):
        renew(n, doc, answers, tmp_path)
        pytest.fail(f"{n} changed. Review the candidate in {tmp_path}")


def test_inventory(catalog: tuple[Any, dict[str, Start]]) -> None:
    live, _ = catalog
    docs = inventory(live)
    pending = [n for n, doc in docs.items() if any(test in ("open", "known") for _, test, _ in doc["teaching"])]
    print("verified", len(docs) - len(pending), "open", len(pending), pending, UNPROBED)
