"""Every failed tool result that can be recorded as a rejection leads with its refusal.

``build_rejection_records`` (``web/composer/turn_audit.py``) fills the
``error_code`` / ``message`` columns of ``composition_rejection_events``, which
the owner audit view reads, from the leading ``rejected_mutation`` entry of a
failed ``ToolResult``. A failed result without one falls back to the first coded
entry, usually a standing error of the draft rather than the reason the call
was refused (the reader's rule is pinned in test_rejection_record_primary_entry.py).
So the obligation sits on the producers: each one that can reach the record must
lead with its refusal.

This gate enumerates, by AST over the installed ``elspeth`` package, every site
that can produce or reshape a failed result:

* ``ToolResult(...)`` constructions whose ``success`` is not the literal ``True``;
* ``replace(...)`` calls that set ``success`` or ``validation``;
* ``to_tool_result`` methods.

The inventory is pinned with ``==``, so a new site fails here until it is
classified. Each classification carries a structural check of the property it
claims. A site that cannot reach a rejection record says why, and that reason is
checked too.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import elspeth
from tests.helpers.tree_gate import iter_gate_files

_PACKAGE_ROOT = Path(elspeth.__file__).resolve().parent
_REJECTION_HELPERS = frozenset({"_prepend_rejection_entry", "_rejection_only_validation"})


@dataclass(frozen=True, slots=True)
class _Site:
    path: str
    function: str
    kind: str  # "construct" | "replace" | "to_tool_result"


@dataclass(frozen=True, slots=True)
class _Found:
    site: _Site
    node: ast.Call | ast.FunctionDef | ast.AsyncFunctionDef
    function_node: ast.AST | None


def _callee(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _enumerate(source: str, path: str) -> Iterator[_Found]:
    tree = ast.parse(source)
    found: list[_Found] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scopes: list[ast.AST] = []
            self.names: list[str] = []

        def _scoped(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
            self.scopes.append(node)
            self.names.append(node.name)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == "to_tool_result":
                found.append(_Found(_Site(path, ".".join(self.names), "to_tool_result"), node, node))
            self.generic_visit(node)
            self.names.pop()
            self.scopes.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scoped

        def visit_Call(self, node: ast.Call) -> None:
            function_node = next(
                (scope for scope in reversed(self.scopes) if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef)),
                None,
            )
            name = _callee(node)
            if name == "ToolResult":
                success = _keyword(node, "success")
                if node.args or not (isinstance(success, ast.Constant) and success.value is True):
                    found.append(_Found(_Site(path, ".".join(self.names), "construct"), node, function_node))
            elif name == "replace" and {keyword.arg for keyword in node.keywords} & {"success", "validation"}:
                found.append(_Found(_Site(path, ".".join(self.names), "replace"), node, function_node))
            self.generic_visit(node)

    _Visitor().visit(tree)
    yield from found


def _package_files() -> list[Path]:
    """Every gate-visible module of the package, through the walk authority."""
    files = list(iter_gate_files(_PACKAGE_ROOT))
    assert files, f"the walk under {_PACKAGE_ROOT} scanned nothing"
    return files


def _package_sites() -> list[_Found]:
    found: list[_Found] = []
    for file in _package_files():
        found.extend(_enumerate(file.read_text(encoding="utf-8"), file.relative_to(_PACKAGE_ROOT).as_posix()))
    return found


def _assigned_values(function_node: ast.AST, name: str) -> list[ast.expr]:
    return [
        node.value
        for node in ast.walk(function_node)
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]


def _is_rejected_mutation_filter(value: ast.expr) -> bool:
    """``tuple(entry for ... if entry.component == "rejected_mutation")``."""
    if not (isinstance(value, ast.Call) and _callee(value) == "tuple" and value.args):
        return False
    generator = value.args[0]
    if not isinstance(generator, ast.GeneratorExp):
        return False
    for comprehension in generator.generators:
        for condition in comprehension.ifs:
            if (
                isinstance(condition, ast.Compare)
                and isinstance(condition.left, ast.Attribute)
                and condition.left.attr == "component"
                and any(isinstance(op, ast.Eq) for op in condition.ops)
                and any(isinstance(c, ast.Constant) and c.value == "rejected_mutation" for c in condition.comparators)
            ):
                return True
    return False


def _leads_with_refusal(errors: ast.expr, function_node: ast.AST) -> bool:
    """The errors expression's first element is the input's leading refusal."""
    if isinstance(errors, ast.Name):
        return any(_is_rejected_mutation_filter(value) for value in _assigned_values(function_node, errors.id))
    if not (isinstance(errors, ast.Tuple) and errors.elts):
        return False
    first = errors.elts[0]
    if isinstance(first, ast.Starred):
        return _leads_with_refusal(first.value, function_node)
    if (
        isinstance(first, ast.Subscript)
        and isinstance(first.value, ast.Attribute)
        and first.value.attr == "errors"
        and isinstance(first.slice, ast.Constant)
        and first.slice.value == 0
    ):
        return True
    if isinstance(first, ast.Name):
        # ``leading, *rest = <x>.validation.errors``
        for node in ast.walk(function_node):
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Tuple)
                and node.targets[0].elts
                and isinstance(node.targets[0].elts[0], ast.Name)
                and node.targets[0].elts[0].id == first.id
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "errors"
            ):
                return True
    return False


def _check_rejection_builder(found: _Found) -> bool:
    """``validation`` is assigned only from the rejection-entry helpers."""
    call = found.node
    assert isinstance(call, ast.Call) and found.function_node is not None
    validation = _keyword(call, "validation")
    if not isinstance(validation, ast.Name):
        return False
    values = _assigned_values(found.function_node, validation.id)
    return bool(values) and all(isinstance(v, ast.Call) and _callee(v) in _REJECTION_HELPERS for v in values)


def _check_literal_leading_coded_entry(found: _Found) -> bool:
    """``ValidationSummary(errors=(entry, ...))`` with ``entry`` a coded rejected_mutation entry."""
    call = found.node
    assert isinstance(call, ast.Call) and found.function_node is not None
    validation = _keyword(call, "validation")
    if not (isinstance(validation, ast.Call) and _callee(validation) == "ValidationSummary"):
        return False
    errors = _keyword(validation, "errors")
    if not (isinstance(errors, ast.Tuple) and errors.elts and isinstance(errors.elts[0], ast.Name)):
        return False
    for value in _assigned_values(found.function_node, errors.elts[0].id):
        if isinstance(value, ast.Call) and _callee(value) == "ValidationEntry":
            component = _keyword(value, "component")
            code = _keyword(value, "error_code")
            if (
                isinstance(component, ast.Constant)
                and component.value == "rejected_mutation"
                and isinstance(code, ast.Constant)
                and isinstance(code.value, str)
                and code.value
            ):
                return True
    return False


def _check_replace_keeps_leading_refusal(found: _Found) -> bool:
    """The replacement validation's errors start with the input's refusal."""
    call = found.node
    assert isinstance(call, ast.Call) and found.function_node is not None
    if _keyword(call, "success") is not None:
        return False
    validation = _keyword(call, "validation")
    if isinstance(validation, ast.Name):
        # ``if rejections: v = replace(v, errors=(*rejections, ...))``: when the
        # input carried refusals, the name is rebound with them leading.
        return any(
            isinstance(parent, ast.If)
            and isinstance(parent.test, ast.Name)
            and any(_is_rejected_mutation_filter(value) for value in _assigned_values(found.function_node, parent.test.id))
            and any(
                isinstance(statement, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == validation.id for target in statement.targets)
                and isinstance(statement.value, ast.Call)
                and (errors := _keyword(statement.value, "errors")) is not None
                and _leads_with_refusal(errors, found.function_node)
                for statement in parent.body
            )
            for parent in ast.walk(found.function_node)
        )
    if not isinstance(validation, ast.Call):
        return False
    errors = _keyword(validation, "errors")
    return errors is not None and _leads_with_refusal(errors, found.function_node)


def _check_refusal_keeps_own_validation(found: _Found) -> bool:
    """Only a no-change admission or a successful session write can replace validation."""
    call = found.node
    assert isinstance(call, ast.Call)
    if _keyword(call, "success") is not None:
        return False
    validation = _keyword(call, "validation")
    return (
        isinstance(validation, ast.IfExp)
        and ast.unparse(validation.test)
        == ("result.success" if found.site.path == "web/composer/session_tool.py" else "disposition == 'no_change'")
        and ast.unparse(validation.orelse) == "result.validation"
        and len(call.args) == 1
        and ast.unparse(call.args[0]) == "result"
    )


def _check_to_tool_result_replaces_data_only(found: _Found) -> bool:
    replaces = [node for node in ast.walk(found.node) if isinstance(node, ast.Call) and _callee(node) == "replace"]
    return bool(replaces) and all({keyword.arg for keyword in node.keywords} == {"data"} for node in replaces)


def _tool_outcome_construction_paths() -> set[str]:
    paths: set[str] = set()
    for file in _package_files():
        tree = ast.parse(file.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.Call) and _callee(node) == "_ToolOutcome" for node in ast.walk(tree)):
            paths.add(file.relative_to(_PACKAGE_ROOT).as_posix())
    return paths


def test_only_web_batch_constructs_tool_outcomes() -> None:
    """Keep the rejection-record boundary pinned independently of planner feedback."""
    assert _tool_outcome_construction_paths() == {"web/composer/tool_batch.py"}


def _check_successful_preview(found: _Found) -> bool:
    """MCP attaches card advice only inside the successful preview branch."""
    assert found.function_node is not None
    return ast.unparse(found.node) == "replace(result, validation=validation)" and any(
        isinstance(branch, ast.If)
        and ast.unparse(branch.test) == "tool_name == 'preview_pipeline' and result.success"
        and any(found.node in ast.walk(statement) for statement in branch.body)
        for branch in ast.walk(found.function_node)
    )


def _check_success_only_cache(found: _Found) -> bool:
    """The only store into the discovery cache is guarded by ``result.success``."""
    tree = ast.parse((_PACKAGE_ROOT / "web/composer/tool_batch.py").read_text(encoding="utf-8"))
    stores = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == "discovery_cache" for t in node.targets)
    ]
    guarded = [
        store
        for parent in ast.walk(tree)
        if isinstance(parent, ast.If) and any(isinstance(part, ast.Attribute) and part.attr == "success" for part in ast.walk(parent.test))
        for store in parent.body
        if store in stores
    ]
    return len(stores) == 1 and guarded == stores


_CHECKS: dict[str, Callable[[_Found], bool]] = {
    "rejection builder": _check_rejection_builder,
    "leads with a coded refusal": _check_literal_leading_coded_entry,
    "keeps the leading refusal": _check_replace_keeps_leading_refusal,
    "a refusal keeps its own validation": _check_refusal_keeps_own_validation,
    "replaces data only": _check_to_tool_result_replaces_data_only,
    "unreachable: only successes are cached": _check_success_only_cache,
    "unreachable: preview_pipeline and result.success": _check_successful_preview,
}

_EXPECTED: dict[_Site, str] = {
    _Site("composer_mcp/server.py", "_dispatch_tool", "replace"): "unreachable: preview_pipeline and result.success",
    _Site("web/composer/discovery_cache.py", "result_from_cached_discovery_payload", "construct"): "unreachable: only successes are cached",
    _Site("web/composer/discovery_response.py", "AdmittedDiscoveryResult.to_tool_result", "to_tool_result"): "replaces data only",
    _Site("web/composer/pipeline_planner.py", "_missing_source_rejection", "construct"): "leads with a coded refusal",
    _Site("web/composer/session_tool.py", "SessionToolOwner._dispatch_session_aware_tool", "replace"): "a refusal keeps its own validation",
    _Site("web/composer/tool_batch.py", "_unapplied_admission", "replace"): "a refusal keeps its own validation",
    _Site("web/composer/tools/_common.py", "_build_rejection_result", "construct"): "rejection builder",
    _Site("web/composer/tools/_common.py", "_merged_component_rejection_result", "replace"): "keeps the leading refusal",
    _Site("web/composer/tools/_common.py", "normalize_tool_result_validation", "replace"): "keeps the leading refusal",
    _Site("web/composer/tools/generation.py", "_execute_diff_pipeline", "replace"): "keeps the leading refusal",
    _Site("web/composer/tools/transforms.py", "_splice_validation_rejection", "replace"): "keeps the leading refusal",
}


def test_failed_tool_result_producers_are_all_classified() -> None:
    found = _package_sites()
    assert {item.site for item in found} == set(_EXPECTED)


def test_each_classified_producer_has_the_property_it_claims() -> None:
    failures = [
        f"{item.site.path}:{item.node.lineno} {item.site.function} ({item.site.kind}) is not '{_EXPECTED[item.site]}'"
        for item in _package_sites()
        if item.site in _EXPECTED and not _CHECKS[_EXPECTED[item.site]](item)
    ]
    assert failures == []


def test_checks_and_pinned_classes_match() -> None:
    """Each check names the class of at least one pinned producer, and each pinned class has a check.

    A check whose last producer is gone is dead code. A class without a check
    would make the property test above fail with a KeyError instead of naming
    the class. Both fail here, naming what does not match.
    """
    used = set(_EXPECTED.values())
    unused_checks = set(_CHECKS) - used
    unchecked_classes = used - set(_CHECKS)
    assert (unused_checks, unchecked_classes) == (set(), set())


def test_enumerator_finds_failed_results_and_ignores_the_rest() -> None:
    source = """
def produces_failure(state):
    return ToolResult(success=False, updated_state=state, validation=state.validate(), affected_nodes=())

def produces_dynamic(state, cached):
    return ToolResult(success=cached.success, updated_state=state, validation=state.validate(), affected_nodes=())

def reshapes(result, summary):
    return replace(result, validation=summary)

def produces_success(state):
    return ToolResult(success=True, updated_state=state, validation=state.validate(), affected_nodes=())

def unrelated(state):
    return Other(success=False, validation=state.validate())

def unrelated_replace(result):
    return replace(result, data=None)
"""
    sites = {(item.site.function, item.site.kind) for item in _enumerate(source, "planted.py")}
    assert sites == {("produces_failure", "construct"), ("produces_dynamic", "construct"), ("reshapes", "replace")}


def test_planner_argument_feedback_cannot_wrap_a_failed_tool_result() -> None:
    source = """
async def _plan_pipeline_inner():
    async def execute_one_discovery():
        return argument_error_response(exc, call.name)
"""
    path = "web/composer/pipeline_planner.py"
    assert list(_enumerate(source, path)) == []
    planted = source.replace("argument_error_response(exc, call.name)", "_PlannerArgumentRejection(ToolResult(success=False))")
    (found,) = _enumerate(planted, path)
    assert found.site == _Site(path, "_plan_pipeline_inner.execute_one_discovery", "construct")
    assert found.site not in _EXPECTED


def test_leading_coded_entry_check_refuses_a_producer_without_one() -> None:
    source = """
def stripped(state):
    entry = ValidationEntry(component="node:x", message="m", severity="high", error_code="no_source_configured")
    return ToolResult(success=False, updated_state=state, validation=ValidationSummary(is_valid=False, errors=(entry,)), affected_nodes=())

def uncoded(state):
    entry = ValidationEntry(component="rejected_mutation", message="m", severity="high")
    return ToolResult(success=False, updated_state=state, validation=ValidationSummary(is_valid=False, errors=(entry,)), affected_nodes=())

def coded(state):
    entry = ValidationEntry(component="rejected_mutation", message="m", severity="high", error_code="no_source_configured")
    return ToolResult(success=False, updated_state=state, validation=ValidationSummary(is_valid=False, errors=(entry,)), affected_nodes=())
"""
    verdicts = {item.site.function: _check_literal_leading_coded_entry(item) for item in _enumerate(source, "planted.py")}
    assert verdicts == {"stripped": False, "uncoded": False, "coded": True}
