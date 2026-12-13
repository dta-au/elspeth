"""Composer tool-result producers use the typed row constructor.

The named sites are reviewed history rebuilds and projections of existing
messages. They never authorize a new tool-result producer.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src"
_COMPOSER = "elspeth.web.composer."
_CONSTRUCTOR = (_COMPOSER + "tool_result_message", "build_tool_result_message")
_MESSAGE_PROJECTIONS = {
    ("elspeth.contracts.chat_parts", "wire_messages"): "Render existing typed chat messages for transport.",
    ("elspeth.contracts.chat_parts", "audit_messages"): "Render existing typed chat messages for audit.",
    (_COMPOSER + "advisor_transcript", "_wire_event"): "Read an existing current-request message into the advisor transcript.",
    (
        _COMPOSER + "advisor_transcript",
        "AdvisorTranscriptHistory._from_records",
    ): "Rebuild advisor events from stored session rows.",
    (_COMPOSER + "control_messages", "replay_composer_control_message"): "Restore a verified stored control message.",
    (_COMPOSER + "service", "_reply_only_messages"): "Quote existing tool protocol as reply-stage conversation evidence.",
    (_COMPOSER + "turn_effects", "TurnEvidence.register_quoted_inspection"): "Hash an existing reply-stage quote.",
    (_COMPOSER + "turn_effects", "TurnEvidence.prepare_delivery"): "Hash an existing selected quote for delivery matching.",
    (
        "elspeth.web.coordination.repository",
        "_ForkChildSessionMutations.append_child_messages",
    ): "Copy existing conversation rows into a fork.",
}
_MESSAGE_FIELDS = frozenset({"content", "tool_calls", "tool_call_id", "event_id"})


class _ToolRowAuthorityVisitor(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: list[str] = []
        self.findings: list[str] = []
        self.projections: set[tuple[str, str]] = set()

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

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        scope = ".".join(self.scope) or "<module>"
        site = (self.module, scope)
        for key, value in zip(node.keys, node.values, strict=True):
            if not isinstance(key, ast.Constant) or key.value != "role":
                continue
            if isinstance(value, ast.Constant):
                if value.value == "tool":
                    self._record_tool_row(node.lineno)
            elif keys & _MESSAGE_FIELDS:
                if site in _MESSAGE_PROJECTIONS:
                    self.projections.add(site)
                else:
                    self.findings.append(f"{self.module}:{node.lineno} {scope}: non-constant message role outside reviewed projections")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "dict"
            and any(
                keyword.arg == "role" and isinstance(keyword.value, ast.Constant) and keyword.value.value == "tool"
                for keyword in node.keywords
            )
        ):
            self._record_tool_row(node.lineno)
        self.generic_visit(node)

    def _visit_assignment(self, node: ast.Assign | ast.AnnAssign, targets: list[ast.expr]) -> None:
        if (
            isinstance(node.value, ast.Constant)
            and node.value.value == "tool"
            and any(
                isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "role"
                for target in targets
            )
        ):
            self._record_tool_row(node.lineno)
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
    projections: set[tuple[str, str]] = set()
    for parsed in iter_gate_sources(_ROOT / "elspeth"):
        module = ".".join(parsed.path.relative_to(_ROOT).with_suffix("").parts)
        visitor = _scan_tool_rows(module, parsed.tree)
        findings.extend(visitor.findings)
        projections.update(visitor.projections)
    findings.extend(
        f"{module} {scope}: reviewed message projection no longer matches ({_MESSAGE_PROJECTIONS[module, scope]})"
        for module, scope in sorted(_MESSAGE_PROJECTIONS.keys() - projections)
    )
    return findings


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
