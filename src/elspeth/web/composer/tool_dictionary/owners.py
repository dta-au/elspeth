"""Nominal identities and single-authority fact ownership."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from elspeth.composer_mcp import server
from elspeth.web.composer import pipeline_commit, pipeline_planner, provider_gateway, tool_batch
from elspeth.web.composer.tools import _dispatch, _registry, discovery, sessions


class Registrar(StrEnum):
    DECLARED = "declared"
    ASYNC = "async"
    MCP_MANAGEMENT = "mcp-management"
    PLANNER_CONTROL = "planner-control"


@dataclass(frozen=True, slots=True)
class ToolId:
    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.isidentifier():
            raise ValueError("tool identity must be a nonempty Python identifier")


@dataclass(frozen=True, slots=True)
class SymbolRef:
    module: str
    qualname: str


@dataclass(frozen=True, slots=True)
class PythonOwnerRef:
    symbol: SymbolRef
    selector: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class YamlOwnerRef:
    file: PurePosixPath
    claim_id: str
    selector: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.file.is_absolute() or ".." in self.file.parts:
            raise ValueError("YAML owner path must be repository relative")


@dataclass(frozen=True, slots=True)
class PassageOwnerRef:
    file: PurePosixPath
    loader: SymbolRef
    passage_id: str

    def __post_init__(self) -> None:
        if self.file.is_absolute() or ".." in self.file.parts:
            raise ValueError("passage owner path must be repository relative")


type OwnerRef = PythonOwnerRef | YamlOwnerRef | PassageOwnerRef


class FactKind(StrEnum):
    IDENTITY = "identity"
    DESCRIPTION = "description"
    SEMANTIC_SCHEMA = "semantic-schema"
    ARGUMENT_MODEL = "argument-model"
    WIRE_SCHEMA = "wire-schema"
    ELIGIBILITY = "eligibility"
    EFFECTS = "effects"
    RESULT = "result"
    REFUSAL = "refusal"
    REDACTION = "redaction"
    EVIDENCE = "evidence"
    TEACHING = "teaching"
    CLAIM = "claim"


_PYTHON_FACTS = frozenset(
    {
        FactKind.IDENTITY,
        FactKind.DESCRIPTION,
        FactKind.SEMANTIC_SCHEMA,
        FactKind.ARGUMENT_MODEL,
        FactKind.WIRE_SCHEMA,
        FactKind.ELIGIBILITY,
        FactKind.EFFECTS,
        FactKind.RESULT,
        FactKind.REFUSAL,
        FactKind.REDACTION,
        FactKind.EVIDENCE,
    }
)
_YAML_FACTS = frozenset({FactKind.CLAIM})
_PASSAGE_FACTS = frozenset({FactKind.TEACHING})
assert frozenset(FactKind) == _PYTHON_FACTS | _YAML_FACTS | _PASSAGE_FACTS


@dataclass(frozen=True, slots=True)
class FactOwner:
    kind: FactKind
    field_path: tuple[str, ...]
    editable_owner: OwnerRef

    def __post_init__(self) -> None:
        if self.kind in _PYTHON_FACTS and not isinstance(self.editable_owner, PythonOwnerRef):
            raise ValueError(f"{self.kind} requires a Python owner")
        if self.kind in _YAML_FACTS and not isinstance(self.editable_owner, YamlOwnerRef):
            raise ValueError(f"{self.kind} requires a reviewed YAML owner")
        if self.kind in _PASSAGE_FACTS and not isinstance(self.editable_owner, PassageOwnerRef):
            raise ValueError(f"{self.kind} requires a passage owner")


@dataclass(frozen=True, slots=True)
class NestedAstOwner:
    file: Path
    qualname: str
    line: int


REGISTRAR_OWNERS = (
    PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._registry", "_REGISTERED_TOOLS")),
    PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")),
    PythonOwnerRef(SymbolRef("elspeth.composer_mcp.server", "_build_tool_defs")),
    PythonOwnerRef(SymbolRef("elspeth.web.composer.pipeline_planner", "planner_terminal_tool_definition")),
)

DIRECT = PythonOwnerRef(SymbolRef(_dispatch.__name__, "execute_tool"))
DISCOVERY = PythonOwnerRef(SymbolRef(_dispatch.__name__, "execute_discovery_tool_with_context"))
WEB_LIST = PythonOwnerRef(SymbolRef(provider_gateway.__name__, "composer_loop_tool_definitions"))
WEB_CALL = PythonOwnerRef(SymbolRef(tool_batch.__name__, "run_tool_batch"))
PLANNER_LIST = PythonOwnerRef(SymbolRef(pipeline_planner.__name__, "planner_tool_definitions"))
PLANNER_CALL = PythonOwnerRef(SymbolRef(pipeline_planner.__name__, "_plan_pipeline_inner"))
MCP_CALL = PythonOwnerRef(SymbolRef(server.__name__, "_dispatch_tool"))
PROPOSAL = PythonOwnerRef(SymbolRef(discovery.__name__, "is_proposal_eligible_tool"))
COMMIT = PythonOwnerRef(SymbolRef(pipeline_commit.__name__, "prepare_pipeline_proposal_commit"))
RETRY = PythonOwnerRef(SymbolRef(sessions.__name__, "_execute_set_pipeline"))

_CLOSED_OWNERS: dict[SymbolRef, object] = {
    DIRECT.symbol: _dispatch.execute_tool,
    DISCOVERY.symbol: _dispatch.execute_discovery_tool_with_context,
    WEB_LIST.symbol: provider_gateway.composer_loop_tool_definitions,
    WEB_CALL.symbol: tool_batch.run_tool_batch,
    PLANNER_LIST.symbol: pipeline_planner.planner_tool_definitions,
    PLANNER_CALL.symbol: pipeline_planner._plan_pipeline_inner,
    MCP_CALL.symbol: server._dispatch_tool,
    PROPOSAL.symbol: discovery.is_proposal_eligible_tool,
    COMMIT.symbol: pipeline_commit.prepare_pipeline_proposal_commit,
    RETRY.symbol: sessions._execute_set_pipeline,
    SymbolRef("elspeth.web.composer.tools._registry", "_REGISTERED_TOOLS"): _registry._REGISTERED_TOOLS,
    SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"): _dispatch.get_tool_definitions,
    SymbolRef("elspeth.composer_mcp.server", "_build_tool_defs"): server._build_tool_defs,
    SymbolRef("elspeth.composer_mcp.server", "_SESSION_TOOL_VALIDATOR_BY_NAME"): server._SESSION_TOOL_VALIDATOR_BY_NAME,
    SymbolRef(
        "elspeth.web.composer.pipeline_planner", "planner_terminal_tool_definition"
    ): pipeline_planner.planner_terminal_tool_definition,
}
_NESTED_SOURCE_FILES = {
    "elspeth.web.composer.tools.sessions": PurePosixPath("elspeth/web/composer/tools/sessions.py"),
    "elspeth.web.composer.tools.sources": PurePosixPath("elspeth/web/composer/tools/sources.py"),
}


def mcp_session_parser_ref(name: str) -> PythonOwnerRef:
    """Bind one MCP session tool to its imported schema validator."""
    return PythonOwnerRef(SymbolRef("elspeth.composer_mcp.server", "_SESSION_TOOL_VALIDATOR_BY_NAME"), (name,))


def resolve_owner(ref: PythonOwnerRef, source_root: Path) -> object | NestedAstOwner:
    """Resolve exact imports, or walk a known source file for nested local symbols."""
    if "<locals>" not in ref.symbol.qualname:
        try:
            owner = _CLOSED_OWNERS[ref.symbol]
        except KeyError as exc:
            raise ValueError(f"unknown owner: {ref.symbol}") from exc
        if ref.symbol == SymbolRef("elspeth.composer_mcp.server", "_SESSION_TOOL_VALIDATOR_BY_NAME"):
            if len(ref.selector) != 1 or ref.selector[0] not in server._SESSION_TOOL_VALIDATOR_BY_NAME:
                raise ValueError(f"unknown owner selector: {ref.selector}")
            return server._SESSION_TOOL_VALIDATOR_BY_NAME[ref.selector[0]]
        if ref.selector:
            raise ValueError(f"unknown owner selector: {ref.selector}")
        return owner
    if ref.selector:
        raise ValueError(f"unknown owner selector: {ref.selector}")
    try:
        relative = _NESTED_SOURCE_FILES[ref.symbol.module]
    except KeyError as exc:
        raise ValueError(f"unknown owner: {ref.symbol}") from exc
    file = source_root / relative
    body = ast.parse(file.read_text(encoding="utf-8")).body
    selected: _Definition | None = None
    segments = ref.symbol.qualname.split(".")
    index = 0
    while index < len(segments):
        # The qualname is the whole path: a function's own names follow "<locals>", a class's members do not, and every
        # segment names a definition bound in the scope of the one before it.
        if isinstance(selected, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if segments[index] != "<locals>":
                raise ValueError(f"unknown owner: {ref.symbol}")
            index += 1
        matches = [node for node in _scope_definitions(body) if index < len(segments) and node.name == segments[index]]
        if len(matches) != 1:
            raise ValueError(f"unknown owner: {ref.symbol}")
        selected = matches[0]
        body = selected.body
        index += 1
    if selected is None:
        raise ValueError(f"unknown owner: {ref.symbol}")
    return NestedAstOwner(file, ref.symbol.qualname, selected.lineno)


type _Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _scope_definitions(body: list[ast.stmt]) -> list[_Definition]:
    """Definitions bound in one scope: compound statements are searched, nested definitions are not entered."""
    found: list[_Definition] = []
    pending: list[ast.AST] = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(node)
        else:
            pending.extend(ast.iter_child_nodes(node))
    return found
