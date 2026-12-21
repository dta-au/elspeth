"""Refuse recognized tool-row construction outside the named scopes.

Count direct typed producers separately from wire lowering and reviewed
history or audit projections. The inventory does not follow opaque copies
or arbitrary indirection. Typed copies retain the producer binding, lowering
checks ownership and transport rechecks the detached values.
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import fields
from pathlib import Path
from typing import cast

import pytest

from elspeth.contracts.composer_messages import ToolResultMessage, lower_for_provider
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.prompt_guard import PromptGuardContentPart
from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src"
_COMPOSER = "elspeth.web.composer."
_CONTRACT = "elspeth.contracts.composer_messages"
_TRANSCRIPT = _COMPOSER + "advisor_transcript"
type _Site = tuple[str, str, str]

_CONSTRUCTORS = frozenset({"ToolResultMessage", "DetachedPromptGuardEvidence", "_ToolTransportBinding", "build_tool_result_message"})
_EXPECTED: dict[_Site, int] = {
    (_COMPOSER + "session_tool", "SessionToolOwner._dispatch_session_aware_tool", "ToolResultMessage"): 3,
    (_COMPOSER + "tool_batch", "run_tool_batch", "ToolResultMessage"): 17,
    (_COMPOSER + "pipeline_planner", "_plan_pipeline_inner", "ToolResultMessage"): 3,
    (_COMPOSER + "pipeline_planner", "_plan_pipeline_inner._retain_terminal_rejection", "ToolResultMessage"): 2,
    (_COMPOSER + "context_budget_apply", "stubbed_tool_message", "ToolResultMessage"): 1,
    (_COMPOSER + "hint_projection", "project_request_messages", "ToolResultMessage"): 1,
    (_CONTRACT, "lower_for_provider", "DetachedPromptGuardEvidence"): 1,
    (_CONTRACT, "ToolResultMessage.__post_init__", "_ToolTransportBinding"): 1,
    (_CONTRACT, "lower_for_provider", "wire role"): 1,
    (_CONTRACT, "lower_for_provider", "tool_call_id write"): 1,
    (_TRANSCRIPT, "_current_event", "tool_call_id write"): 1,
    (_TRANSCRIPT, "AdvisorTranscriptHistory._from_records", "tool_call_id write"): 1,
    # Chat messages, advisor events, quoted inspection hashes and stored fork rows.
    ("elspeth.contracts.chat_parts", "wire_messages", "projection"): 1,
    ("elspeth.contracts.chat_parts", "audit_messages", "projection"): 1,
    (_TRANSCRIPT, "_event", "projection"): 1,
    (_TRANSCRIPT, "AdvisorTranscriptHistory._from_records", "projection"): 1,
    (_COMPOSER + "turn_effects", "TurnEvidence.register_quoted_inspection", "projection"): 1,
    (_COMPOSER + "turn_effects", "TurnEvidence.prepare_delivery", "projection"): 1,
    ("elspeth.web.coordination.repository", "_ForkChildSessionMutations.append_child_messages", "fork row"): 1,
}
_MESSAGE_FIELDS = frozenset({"content", "tool_calls", "tool_call_id", "event_id"})
_MESSAGE_DICT_FIELDS = _MESSAGE_FIELDS | {"role", "name", "refusal", "reasoning_content"}


def _constructor(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Name | ast.Attribute):
        name = node.id if isinstance(node, ast.Name) else node.attr
        if name in _CONSTRUCTORS:
            return name
    return None


class _ToolRowAuthorityVisitor(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.scope: list[str] = []
        self.findings: list[str] = []
        self.sites: Counter[_Site] = Counter()

    def _visit_scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def _record(self, lineno: int, kind: str = "ad-hoc tool row") -> None:
        scope = ".".join(self.scope) or "<module>"
        site = (self.module, scope, kind)
        if site in _EXPECTED:
            self.sites[site] += 1
        else:
            self.findings.append(f"{self.module}:{lineno} {scope}: unreviewed {kind}")

    def _record_role_write(self, value: ast.expr, lineno: int) -> None:
        if not isinstance(value, ast.Constant) or value.value == "tool":
            self._record(lineno)

    def visit_Dict(self, node: ast.Dict) -> None:
        keys = {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        if None in node.keys and (keys & {"tool_calls", "tool_call_id"} or (keys & _MESSAGE_FIELDS and keys <= _MESSAGE_DICT_FIELDS)):
            self._record(node.lineno)
        for key, value in zip(node.keys, node.values, strict=True):
            if not isinstance(key, ast.Constant) or key.value != "role":
                continue
            if isinstance(value, ast.Constant):
                if value.value == "tool":
                    self._record(node.lineno)
            elif "tool_call_id" in keys:
                self._record(node.lineno, "fork row" if {"session_id", "writer_principal"} <= keys else "ad-hoc tool row")
            elif keys == {"role"} and isinstance(value, ast.Attribute) and value.attr == "role" and len(node.keys) == 1:
                self._record(node.lineno, "wire role")
            elif keys == {"role"}:
                self._record(node.lineno)
            elif keys & _MESSAGE_FIELDS:
                self._record(node.lineno, "projection")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for name in node.names:
            if name.name in _CONSTRUCTORS and name.asname is not None:
                self._record(node.lineno, "aliased tool constructor")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (constructor := _constructor(node.func)) is not None:
            self._record(node.lineno, constructor)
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
                    self._record(node.lineno)
        self.generic_visit(node)

    def _visit_assignment(self, node: ast.Assign | ast.AnnAssign, targets: list[ast.expr]) -> None:
        if _constructor(node.value) is not None:
            self._record(node.lineno, "aliased tool constructor")
        for target in targets:
            if node.value is None or not isinstance(target, ast.Subscript) or not isinstance(target.slice, ast.Constant):
                continue
            if target.slice.value == "role":
                self._record_role_write(node.value, node.lineno)
            if target.slice.value == "tool_call_id":
                self._record(node.lineno, "tool_call_id write")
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
    sites: Counter[_Site] = Counter()
    for parsed in iter_gate_sources(_ROOT / "elspeth"):
        module = ".".join(parsed.path.relative_to(_ROOT).with_suffix("").parts)
        visitor = _scan_tool_rows(module, parsed.tree)
        findings.extend(visitor.findings)
        sites.update(visitor.sites)
    findings.extend(_count_findings(sites))
    return findings


def _count_findings(sites: Counter[_Site]) -> list[str]:
    return [
        f"{module} {scope}: expected {expected} reviewed {kind} sites, found {sites[module, scope, kind]}"
        for (module, scope, kind), expected in _EXPECTED.items()
        if sites[module, scope, kind] != expected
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


@pytest.mark.parametrize(
    "statement",
    [
        'return ToolResultMessage("call", "{}", parts, origin)',
        'return messages.ToolResultMessage("call", "{}", parts, origin)',
        'factory = ToolResultMessage\n    return factory("call", "{}", parts, origin)',
        "return DetachedPromptGuardEvidence(messages=rows)",
        "return _ToolTransportBinding(call_id=call, content=content, origin=origin)",
        'from elspeth.contracts.composer_messages import ToolResultMessage as Result\n    return Result("call", "{}", parts, origin)',
        'row = {"role": message.role}\n    row["content"] = message.content',
        'row["tool_call_id"] = message.tool_call_id',
        'return build_tool_result_message("call", "{}", parts, origin)',
    ],
)
def test_tool_row_gate_rejects_unowned_producers(statement: str) -> None:
    source = "def dispatch():\n    " + statement
    assert _scan_tool_rows(_COMPOSER + "tool_batch", ast.parse(source)).findings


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


@pytest.mark.parametrize(
    ("module", "scope"),
    [
        (_COMPOSER + "tool_result_message", "build_tool_result_message"),
        (_COMPOSER + "service", "_reply_only_messages"),
        (_COMPOSER + "control_messages", "replay_composer_control_message"),
        (_COMPOSER + "tool_batch", "run_tool_batch"),
        (_TRANSCRIPT, "_event"),
        (_CONTRACT, "lower_for_provider"),
    ],
)
def test_tool_row_gate_refuses_inline_tool_rows_even_at_known_sites(module: str, scope: str) -> None:
    for role in ('"tool"', "message.role"):
        source = f'def {scope}():\n    return {{"role": {role}, "tool_call_id": call_id, "content": content}}'
        assert _scan_tool_rows(module, ast.parse(source)).findings


@pytest.mark.parametrize(
    ("module", "scope", "kind", "statement"),
    [
        (_COMPOSER + "tool_batch", "run_tool_batch", "ToolResultMessage", "ToolResultMessage(call, content, parts, origin)"),
        (_CONTRACT, "lower_for_provider", "DetachedPromptGuardEvidence", "DetachedPromptGuardEvidence(messages=rows)"),
        (_CONTRACT, "ToolResultMessage.__post_init__", "_ToolTransportBinding", "_ToolTransportBinding(call, content, origin, parts)"),
        (_COMPOSER + "context_budget_apply", "stubbed_tool_message", "ToolResultMessage", "ToolResultMessage(call, stub, None, origin)"),
        (_COMPOSER + "hint_projection", "project_request_messages", "ToolResultMessage", "ToolResultMessage(call, text, parts, origin)"),
        (_TRANSCRIPT, "_event", "projection", 'event = {"role": role, "content": content}'),
        (_CONTRACT, "lower_for_provider", "wire role", 'wire_messages.append({"role": message.role})'),
        (_CONTRACT, "lower_for_provider", "tool_call_id write", 'wire["tool_call_id"] = message.tool_call_id'),
    ],
)
def test_tool_row_gate_requires_exact_reviewed_count(module: str, scope: str, kind: str, statement: str) -> None:
    site = (module, scope, kind)
    expected = _EXPECTED[site]
    for count in (expected, expected - 1, expected + 1):
        owner, _, method = scope.rpartition(".")
        indent = "    " if owner else ""
        source = f"class {owner}:\n" if owner else ""
        source += f"{indent}def {method}():\n{indent}    pass\n" + f"{indent}    {statement}\n" * count
        scan = _scan_tool_rows(module, ast.parse(source))
        assert not scan.findings
        assert scan.sites == Counter({site: count})
        counts = Counter(_EXPECTED)
        del counts[site]
        counts.update(scan.sites)
        findings = _count_findings(counts)
        if count == expected:
            assert not findings
        else:
            assert findings == [f"{module} {scope}: expected {expected} reviewed {kind} sites, found {count}"]


def test_tool_result_message_keeps_exact_fields_and_owned_origin() -> None:
    origin = ToolResultOrigin("list_sources", ToolResultVariant.COMPLETED)
    parts = (PromptGuardContentPart("{}"),)
    result = ToolResultMessage("call", "{}", parts, origin)
    assert tuple(field.name for field in fields(result)) == (
        "tool_call_id",
        "content",
        "content_parts",
        "origin",
        "cache_control",
        "_binding",
    )
    assert result.origin is origin
    assert result.content_parts is parts
    projection = lower_for_provider([result])
    evidence = projection.evidence
    assert evidence.content_parts == (parts,)
    assert evidence.for_transport(projection.messages) == [{"role": "tool", "tool_call_id": "call", "content": "{}"}]
    with pytest.raises(AuditIntegrityError, match="Tool result changed"):
        evidence.for_transport([{**projection.messages[0], "tool_call_id": "other"}])
    with pytest.raises(AuditIntegrityError, match="Only owned Composer messages"):
        lower_for_provider([cast(ToolResultMessage, projection.messages[0])])
    with pytest.raises(AuditIntegrityError, match="requires an owned origin"):
        ToolResultMessage("call", "{}", parts, cast(ToolResultOrigin, {"tool_name": "list_sources", "variant": "completed"}))
