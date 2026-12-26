"""The sole import-based producer of G4's live registrar snapshot."""

from __future__ import annotations

from typing import Any

from scripts.cicd.composer_wire_census import CensusError, census_scorecard

from elspeth.composer_mcp.server import _COMPOSER_TOOL_NAMES, _SESSION_TOOL_NAMES, _SESSION_TOOL_VALIDATOR_BY_NAME, _build_tool_defs
from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.capability_skill import PLANNER_DISCOVERY_TOOL_NAMES, PLANNER_RECOVERY_TOOL_NAMES, PLANNER_TERMINAL_TOOL_NAME
from elspeth.web.composer.pipeline_planner import (
    _PLANNER_DISCOVERY_TOOL_NAME_SET,
    planner_terminal_tool_definition,
    planner_tool_definitions,
)
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.recovery_controls import RECOVERY_TOOL_NAMES, recovery_tool_definitions
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef
from elspeth.web.composer.tools._dispatch import _lookup_tool_declaration, get_tool_definitions
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, ASYNC_TOOL_EFFECTS
from elspeth.web.composer.tools.discovery import is_discovery_tool, is_proposal_eligible_tool
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.sessions import (
    _SESSION_AWARE_TOOL_HANDLERS,
    RequestAdvisorHintArgumentsModel,
    _RequestInterpretationReviewArgumentsModel,
)
from elspeth.web.composer.tools.strict_profile import StrictViolationKind, check_openai_strict
from elspeth.web.composer.tools.wire_projection import _WIRE_TOOL_DEFS, wire_tool_definitions


def _check_census(definitions: list[dict[str, Any]], score: dict[str, Any]) -> None:
    """The static census covers flat semantic tools only, before provider projection."""
    if score["failures"] or type(score["tool_count"]) is not int or score["tool_count"] != len(definitions):
        raise ValueError(f"wire census failures or count mismatch: {score['failures']}")
    models = {tool.name: tool.binding.model for tool in _REGISTERED_TOOLS}
    models["request_advisor_hint"] = RequestAdvisorHintArgumentsModel
    models["request_interpretation_review"] = _RequestInterpretationReviewArgumentsModel
    if type(score["rows"]) is not list or len(score["rows"]) != len(definitions):
        raise ValueError("wire census rows mismatch")
    for definition, row in zip(definitions, score["rows"], strict=True):
        name = definition["name"]
        keys = sorted(definition["parameters"]["properties"])
        if name not in models or type(row["tool"]) is not str or row["tool"] != name or row["problems"]:
            raise ValueError(f"wire census identity or findings mismatch: {name}")
        model = models[name]
        if (
            row["SHIPPED"]["root_keys"] != keys
            or type(row["SHIPPED"]["root_key_count"]) is not int
            or row["SHIPPED"]["root_key_count"] != len(keys)
            or row["SHIPPED"]["schema_root"] != definition["parameters"]["type"]
            or row["MODEL"]["model"] != f"{model.__module__}.{model.__qualname__}"
            or row["MODEL"]["accepted_wire_names"] != keys
            or row["MODEL"]["unresolved"] is not False
        ):
            raise ValueError(f"wire census roots or model mismatch: {name}")


def _provider_names(definitions: list[dict[str, Any]], dialect: ToolContractDialect) -> tuple[str, ...]:
    names: list[str] = []
    for definition in definitions:
        function = definition["function"]
        name = function["name"]
        if definition["type"] != "function" or type(name) is not str:
            raise ValueError("invalid provider tool identity")
        if dialect is ToolContractDialect.OPENAI_STRICT:
            strict = strict_capable(name)
            if "strict" not in function or type(strict) is not bool or function["strict"] is not strict:
                raise ValueError(f"strict stamp mismatch: {name}")
        elif "strict" in function:
            raise ValueError(f"unexpected strict stamp: {name}")
        names.append(name)
    return tuple(names)


def strict_capable(name: str) -> bool:
    """Whether a strict request sends the tool with ``"strict": true``. A tool that no request sends has no answer."""
    if name == PLANNER_TERMINAL_TOOL_NAME:
        return False
    if name in RECOVERY_TOOL_NAMES:
        return True
    wire = _WIRE_TOOL_DEFS[ToolContractDialect.OPENAI_STRICT]
    if name not in wire:
        raise ValueError(f"unknown provider tool: {name}")
    return wire[name].strict_capable


def _not_strict(semantic: list[Any]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """The tools without the strict form, with the reason that their own schema gives. The two have to agree."""
    found = []
    for definition in semantic:
        name, rows = definition["name"], check_openai_strict(definition["parameters"], tool=definition["name"])
        opens = tuple(sorted({row.path for row in rows if row.kind is StrictViolationKind.FREE_FORM_OBJECT}))
        if strict_capable(name) is bool(opens):
            raise ValueError(f"the strict form of a tool and its open objects disagree: {name}: {list(opens)}")
        if opens:
            found.append((name, opens))
    return tuple(found)


def _data_on_failure() -> tuple[str, ...]:
    contracts = {tool.name: tool.response_contract for tool in _REGISTERED_TOOLS}
    return tuple(name for name, contract in contracts.items() if isinstance(contract, MutationResponseContract) and contract.failure)


def snapshot_live_registrars() -> RegistrarSnapshot:
    """Derive names from definition builders; validate constants separately."""
    declared_kinds = tuple((declaration.name, declaration.kind) for declaration in _REGISTERED_TOOLS)
    definitions = get_tool_definitions()
    flat = tuple(definition["name"] for definition in definitions)
    try:
        _check_census(definitions, census_scorecard())
    except CensusError as error:
        raise ValueError(f"wire census failed: {error}") from error
    declared = tuple(name for name, _ in declared_kinds)
    async_names = tuple(name for name in flat if name in ASYNC_TOOL_EFFECTS)
    discovery = tuple(name for name in flat if is_discovery_tool(name))
    if not set(async_names) == set(ASYNC_TOOL_EFFECTS) == {*_SESSION_AWARE_TOOL_HANDLERS, "request_advisor_hint"}:
        raise ValueError("async definitions/effects/handlers disagree")
    dispatch = tuple((tool.name, tool.kind) for name in flat if (tool := _lookup_tool_declaration(name)) is not None)
    if discovery != tuple(tool.name for name in flat if (tool := _lookup_tool_declaration(name, discovery_only=True)) is not None):
        raise ValueError("discovery dispatch mismatch")
    if set(PLANNER_DISCOVERY_TOOL_NAMES) != _PLANNER_DISCOVERY_TOOL_NAME_SET:
        raise ValueError("planner discovery dispatch mismatch")
    management = tuple(definition["name"] for definition in SESSION_TOOL_DEFS)
    if tuple(_SESSION_TOOL_VALIDATOR_BY_NAME) != management or set(management) != _SESSION_TOOL_NAMES:
        raise ValueError("MCP management validators disagree")
    mcp_defs = _build_tool_defs()
    mcp = tuple(definition["name"] for definition in mcp_defs)
    if set(mcp) - set(management) != _COMPOSER_TOOL_NAMES:
        raise ValueError("MCP dispatch mismatch")
    semantic = {definition["name"]: definition for definition in [*definitions, *SESSION_TOOL_DEFS]}
    if any(name not in semantic or definition != semantic[name] for name, definition in zip(mcp, mcp_defs, strict=True)):
        raise ValueError("MCP semantic definitions disagree")
    web: dict[ToolContractDialect, tuple[str, ...]] = {}
    planner: dict[ToolContractDialect, tuple[str, ...]] = {}
    for dialect in ToolContractDialect:
        wire = wire_tool_definitions(dialect)
        terminal = planner_terminal_tool_definition(dialect=dialect)
        recovery = recovery_tool_definitions(dialect)
        if _provider_names(wire, dialect) != flat or _provider_names([terminal], dialect) != (PLANNER_TERMINAL_TOOL_NAME,):
            raise ValueError("wire or terminal definitions disagree")
        if _provider_names(recovery, dialect) != PLANNER_RECOVERY_TOOL_NAMES or set(PLANNER_RECOVERY_TOOL_NAMES) != RECOVERY_TOOL_NAMES:
            raise ValueError("recovery builders/constants disagree")
        by_name = dict(zip(flat, wire, strict=True))
        full = composer_loop_tool_definitions(dialect)
        default = planner_tool_definitions(dialect=dialect)
        web[dialect] = _provider_names(full, dialect)
        planner[dialect] = _provider_names(default, dialect)
        if full != [*wire[:-1], *recovery, wire[-1]] or default != [
            *(by_name[name] for name in PLANNER_DISCOVERY_TOOL_NAMES),
            *recovery,
            terminal,
        ]:
            raise ValueError(f"provider definitions disagree: {dialect}")
    refs = (
        PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._registry", "_REGISTERED_TOOLS")),
        PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")),
        PythonOwnerRef(SymbolRef("elspeth.composer_mcp.server", "_build_tool_defs")),
        PythonOwnerRef(SymbolRef("elspeth.web.composer.pipeline_planner", "planner_terminal_tool_definition")),
    )
    return RegistrarSnapshot(
        declared,
        async_names,
        mcp,
        (PLANNER_TERMINAL_TOOL_NAME, *PLANNER_RECOVERY_TOOL_NAMES),
        declared_kinds,
        discovery,
        web[ToolContractDialect.NONE],
        web[ToolContractDialect.OPENAI_STRICT],
        planner[ToolContractDialect.NONE],
        planner[ToolContractDialect.OPENAI_STRICT],
        refs,
        flat,
        dispatch,
        management,
        PLANNER_DISCOVERY_TOOL_NAMES,
        tuple(name for name in flat if is_proposal_eligible_tool(name)),
        _not_strict([*definitions, planner_terminal_tool_definition(dialect=ToolContractDialect.OPENAI_STRICT)["function"]]),
        _data_on_failure(),
    )
