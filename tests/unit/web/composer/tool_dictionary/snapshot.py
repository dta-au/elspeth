"""The sole import-based producer of G4's live registrar snapshot."""

from __future__ import annotations

from elspeth.composer_mcp.server import _build_tool_defs
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.capability_skill import PLANNER_RECOVERY_TOOL_NAMES, PLANNER_TERMINAL_TOOL_NAME
from elspeth.web.composer.pipeline_planner import planner_terminal_tool_definition, planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.recovery_controls import RECOVERY_TOOL_NAMES, recovery_tool_definitions
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.tools._registry import _REGISTERED_TOOLS, ASYNC_TOOL_EFFECTS
from elspeth.web.composer.tools.discovery import is_discovery_tool


def snapshot_live_registrars() -> RegistrarSnapshot:
    """Derive names from definition builders; validate constants separately."""
    declared = tuple(declaration.name for declaration in _REGISTERED_TOOLS)
    declared_kinds = tuple(declaration.kind for declaration in _REGISTERED_TOOLS)
    declared_names = set(declared)
    flat = tuple(definition["name"] for definition in get_tool_definitions())
    async_names = tuple(name for name in flat if name not in declared_names)
    discovery = tuple(name for name in flat if is_discovery_tool(name))
    assert set(async_names) == set(ASYNC_TOOL_EFFECTS), "async definitions/effects disagree"
    mcp = tuple(definition["name"] for definition in _build_tool_defs())
    planner_by_dialect: list[tuple[str, ...]] = []
    for dialect in ToolContractDialect:
        terminal = planner_terminal_tool_definition(dialect=dialect)["function"]["name"]
        recovery_names: list[str] = []
        for definition in recovery_tool_definitions(dialect):
            function = definition["function"]
            assert isinstance(function, dict)
            name = function["name"]
            assert isinstance(name, str)
            recovery_names.append(name)
        recovery = tuple(recovery_names)
        assert terminal == PLANNER_TERMINAL_TOOL_NAME, "planner terminal builder/constant disagree"
        assert set(recovery) == set(PLANNER_RECOVERY_TOOL_NAMES) == RECOVERY_TOOL_NAMES, "recovery builders/constants disagree"
        planner_by_dialect.append((terminal, *recovery))
    assert len(set(planner_by_dialect)) == 1, "planner dialect members disagree"
    web_none = tuple(definition["function"]["name"] for definition in composer_loop_tool_definitions(ToolContractDialect.NONE))
    web_strict = tuple(definition["function"]["name"] for definition in composer_loop_tool_definitions(ToolContractDialect.OPENAI_STRICT))
    planner_none = tuple(definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE))
    planner_strict = tuple(
        definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.OPENAI_STRICT)
    )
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
        planner_by_dialect[0],
        declared_kinds,
        discovery,
        web_none,
        web_strict,
        planner_none,
        planner_strict,
        refs,
    )
