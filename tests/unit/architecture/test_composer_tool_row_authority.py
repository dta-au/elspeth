"""Refuse recognized tool-row construction outside the named scopes.

The named sites are the typed constructor and reviewed history or projection
forms. Opaque copies such as `dict(x)`, `{**x}`, `.update(**x)` and `.copy()`,
including copies retaining a stale origin, fall outside the inventory.
Admission separately requires an exact dict with an owned origin.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import cast

import pytest
from tests.helpers.tree_gate import iter_gate_sources

from elspeth.contracts.composer_result_origin import TOOL_RESULT_ORIGIN_KEY, ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PROMPT_GUARD_CONTENT_PARTS_KEY, PromptGuardContentPart
from elspeth.web.composer.tool_result_message import build_tool_result_message

_ROOT = Path(__file__).resolve().parents[3] / "src"
_COMPOSER = "elspeth.web.composer."
_CONSTRUCTOR = (_COMPOSER + "tool_result_message", "build_tool_result_message")
_MESSAGE_PROJECTIONS = dict.fromkeys(
    (
        ("elspeth.contracts.chat_parts", "wire_messages"),  # Existing typed messages for transport.
        ("elspeth.contracts.chat_parts", "audit_messages"),  # Existing typed messages for audit.
        (_COMPOSER + "advisor_transcript", "_wire_event"),  # Existing current-request message.
        (_COMPOSER + "advisor_transcript", "AdvisorTranscriptHistory._from_records"),  # Stored session rows.
        (_COMPOSER + "control_messages", "replay_composer_control_message"),  # Verified stored control message.
        (_COMPOSER + "service", "_reply_only_messages"),  # Existing tool protocol quoted for reply.
        (_COMPOSER + "turn_effects", "TurnEvidence.register_quoted_inspection"),  # Existing quote hashed on registration.
        (_COMPOSER + "turn_effects", "TurnEvidence.prepare_delivery"),  # Existing quote hashed for delivery matching.
        ("elspeth.web.coordination.repository", "_ForkChildSessionMutations.append_child_messages"),  # Conversation copied to a fork.
    ),
    1,
)
_MESSAGE_FIELDS = frozenset({"content", "tool_calls", "tool_call_id", "event_id"})
_MESSAGE_DICT_FIELDS = _MESSAGE_FIELDS | {"role", "name", "refusal", "reasoning_content"}


class _ToolRowAuthorityVisitor(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: list[str] = []
        self.findings: list[str] = []
        self.projections: Counter[tuple[str, str]] = Counter()

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def _record_tool_row(self, lineno: int) -> None:
        scope = ".".join(self.scope) or "<module>"
        if (self.module, scope) != _CONSTRUCTOR:
            self.findings.append(f"{self.module}:{lineno} {scope}: tool row outside build_tool_result_message")

    def _record_role_write(self, value: ast.expr, lineno: int) -> None:
        if not isinstance(value, ast.Constant) or value.value == "tool":
            self._record_tool_row(lineno)

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        scope = ".".join(self.scope) or "<module>"
        site = (self.module, scope)
        if None in node.keys and (keys & {"tool_calls", "tool_call_id"} or (keys & _MESSAGE_FIELDS and keys <= _MESSAGE_DICT_FIELDS)):
            self._record_tool_row(node.lineno)
        for key, value in zip(node.keys, node.values, strict=True):
            if not isinstance(key, ast.Constant) or key.value != "role":
                continue
            if isinstance(value, ast.Constant):
                if value.value == "tool":
                    self._record_tool_row(node.lineno)
            elif keys & _MESSAGE_FIELDS:
                if site in _MESSAGE_PROJECTIONS:
                    self.projections[site] += 1
                else:
                    self.findings.append(f"{self.module}:{node.lineno} {scope}: non-constant message role outside reviewed projections")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        dict_call = isinstance(node.func, ast.Name) and node.func.id == "dict"
        update_call = isinstance(node.func, ast.Attribute) and node.func.attr == "update"
        if dict_call or update_call:
            if node.args and isinstance(node.args[0], ast.List | ast.Tuple):
                for pair in node.args[0].elts:
                    if (
                        isinstance(pair, ast.List | ast.Tuple)
                        and len(pair.elts) == 2
                        and isinstance(pair.elts[0], ast.Constant)
                        and pair.elts[0].value == "role"
                    ):
                        self._record_role_write(pair.elts[1], node.lineno)
            for keyword in node.keywords:
                if keyword.arg == "role":
                    self._record_role_write(keyword.value, node.lineno)
                if dict_call and keyword.arg is None:
                    self._record_tool_row(node.lineno)
        self.generic_visit(node)

    def _visit_assignment(self, node: ast.Assign | ast.AnnAssign, targets: list[ast.expr]) -> None:
        if node.value is not None and any(
            isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "role"
            for target in targets
        ):
            self._record_role_write(node.value, node.lineno)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._visit_assignment(node, node.targets)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_assignment(node, [node.target])


def _scan_tool_rows(module: str, tree: ast.Module) -> _ToolRowAuthorityVisitor:
    visitor = _ToolRowAuthorityVisitor(module)
    visitor.visit(tree)
    return visitor


def _production_tool_row_findings() -> list[str]:
    findings: list[str] = []
    projections: Counter[tuple[str, str]] = Counter()
    for parsed in iter_gate_sources(_ROOT / "elspeth"):
        module = ".".join(parsed.path.relative_to(_ROOT).with_suffix("").parts)
        visitor = _scan_tool_rows(module, parsed.tree)
        findings.extend(visitor.findings)
        projections.update(visitor.projections)
    findings.extend(_projection_count_findings(projections))
    return findings


def _projection_count_findings(projections: Counter[tuple[str, str]]) -> list[str]:
    return [
        f"{module} {scope}: expected {expected} reviewed message constructors, found {projections[module, scope]}"
        for (module, scope), expected in _MESSAGE_PROJECTIONS.items()
        if projections[module, scope] != expected
    ]


def test_production_tool_rows_use_the_typed_constructor() -> None:
    findings = _production_tool_row_findings()
    assert not findings, "\n".join(findings)


def test_tool_row_gate_rejects_literal_at_another_producer() -> None:
    source = 'def dispatch():\n    return {"role": "tool", "tool_call_id": "call", "content": "{}"}'
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


def test_tool_row_gate_rejects_unreviewed_non_constant_role() -> None:
    source = 'def dispatch(role):\n    return {"role": role, "content": "{}"}'
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


def test_tool_row_gate_accepts_constructor_call() -> None:
    source = 'def dispatch(origin):\n    return build_tool_result_message("call", "{}", (), origin)'
    assert not _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


def test_tool_row_gate_rejects_dict_keyword_role() -> None:
    source = 'def dispatch():\n    return dict(role="tool", tool_call_id="call", content="{}")'
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


def test_tool_row_gate_rejects_role_subscript_assignment() -> None:
    source = 'def dispatch(row):\n    row["role"] = "tool"'
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param("row = dict(role=role, content=content)", id="dynamic-dict-role"),
        pytest.param("row = dict(**fields)", id="keyword-unpacking"),
        pytest.param('row = {**fields, "content": content}', id="literal-unpacking"),
        pytest.param("row.update(role=role, content=content)", id="update-role"),
        pytest.param('row = old.copy()\n    row["role"] = role', id="copied-row-role"),
        pytest.param('row = dict([("role", role), ("content", content)])', id="positional-dict-pairs"),
        pytest.param('row = {**dict([("role", role), ("content", content)])}', id="literal-unpacked-dict-pairs"),
        pytest.param('row.update(**dict([("role", role), ("content", content)]))', id="update-unpacked-dict-pairs"),
    ],
)
def test_tool_row_gate_rejects_indirect_role_construction(statement: str) -> None:
    source = "def dispatch(role, content, fields, old, row):\n    " + statement
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


def test_tool_row_gate_rejects_second_constructor_in_reviewed_projection() -> None:
    module = _COMPOSER + "advisor_transcript"
    source = 'def _wire_event(role):\n    other = {"role": role, "content": ""}\n    return {"role": role, "content": ""}'
    scan = _scan_tool_rows(module, ast.parse(source))
    counts = Counter(_MESSAGE_PROJECTIONS)
    counts.update(scan.projections - Counter({(module, "_wire_event"): 1}))
    assert _projection_count_findings(counts) == [f"{module} _wire_event: expected 1 reviewed message constructors, found 2"]


def test_tool_result_message_keeps_exact_fields_and_owned_origin() -> None:
    origin = ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
    parts = (PromptGuardContentPart("{}"),)
    result = build_tool_result_message("call", "{}", parts, origin)

    assert type(result) is dict
    assert result == {
        "role": "tool",
        "tool_call_id": "call",
        "content": "{}",
        PROMPT_GUARD_CONTENT_PARTS_KEY: parts,
        TOOL_RESULT_ORIGIN_KEY: origin,
    }
    assert result[TOOL_RESULT_ORIGIN_KEY] is origin
    with pytest.raises(AuditIntegrityError, match="requires an owned origin"):
        build_tool_result_message("call", "{}", parts, cast(ToolResultOrigin, {"tool_name": "list_sources", "variant": "completed"}))
