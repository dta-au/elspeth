"""Bounded-transform lint controls and independent shipped handoff inventory."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

import pytest

from elspeth_lints.core.cli import _run_check
from elspeth_lints.core.protocols import Finding, RuleContext
from elspeth_lints.core.registry import RuleRegistry
from elspeth_lints.rules.audit_evidence.bounded_transform import RULE
from elspeth_lints.rules.audit_evidence.bounded_transform.baseline import UNPROVED_SITES
from elspeth_lints.rules.audit_evidence.bounded_transform.rule import inspect_root, inspect_tree, unproved_counts


def test_registered_bounded_transform() -> None:
    registry = RuleRegistry()
    registry.load_builtin_rules()
    assert registry.get("audit_evidence.bounded_transform") is RULE


def _check(source: str) -> list[Finding]:
    tree = ast.parse("from elspeth.contracts import TransformResult as R\n" + source)
    return list(RULE.analyze(tree, Path("plugins/probe.py"), RuleContext(root=Path("."))))


@pytest.mark.parametrize(
    "source",
    [
        "R.error({'reason': 'invalid', 'value': response.json()})",
        "R.success(row, success_reason={'action': 'ok', 'metadata': {'raw': row[x]}})",
        "R.success_multi(rows, success_reason={'action': 'ok', 'fields_added': sorted(headers)})",
        "R.success_empty(success_reason={'action':'ok'}, context_after=pool)",
        "R('error', None, raw)",
        "R.error(**kw)",
        "R.unchecked(row, success_reason={'action':'ok'})",
        "from .result import TransformResult as Alias\nAlias.error(raw)",
        "def make() -> 'TransformErrorReason':\n    return response.json()",
        "f = result.success_reason['metadata'].update\nf(raw)",
        "R.error({'reason':'x', 'code': CONFIG})",
        "R.error({'reason':'x', 'values': [x for x in response]})",
        "bad = R.error\nbad(raw)",
        "bad = partial(R.error, raw)\nbad()",
        "bad = [R.error]\nbad[0](raw)",
        "bad = R.success\nbad(row, success_reason=raw)",
        "raise_if_invalid = response\nresult.reason |= raise_if_invalid",
        "X = R\nX.error(raw)",
        "import elspeth.contracts as c\nc.TransformResult.error(raw)",
        "from elspeth.contracts.errors import TransformErrorReason as Reason\nReason(reason='bad', value=raw)",
        "from elspeth.contracts.errors import TransformSuccessReason\ns: TransformSuccessReason = {'action': raw}",
        "def make() -> TransformErrorReason:\n    return {'reason': input_value}",
        "R.error(cast(TransformErrorReason, response.json()))",
        "R.error({'reason':'bad', **details})",
        "R.error({'reason':'bad','field': excerpt_text(response.json())})",
        "R.error({'reason':'bad','field': evidence_type(row)})",
        "R.error({'reason':'bad','field': str(response)[:200]})",
        "m = {'reason': 'bad'}\nm.update(details)\nR.error(m)",
        "m = {'action':'ok'}\nR.success(row, success_reason=m)\nm['metadata'] = raw",
        "result.reason['later'] = response",
        "result.success_reason['metadata'].update(response)",
        "result.success_reason.get('metadata').update(response)",
        "result.reason.get('rows')[0]['raw'] = response",
        "result.context_after = pool",
        "m = result.reason\nm['later'] = raw",
    ],
)
def test_unproved_or_mutated_evidence_is_reported(source: str) -> None:
    findings = _check(source)
    assert findings
    assert all(finding.file_path == "plugins/probe.py" for finding in findings)


def test_fixed_evidence_and_non_result_calls_are_clean() -> None:
    assert (
        _check("""
R.success(row, success_reason={'action':'passthrough'})
R.error(reason={'reason':'empty_batch'}, retryable=False)
R.success_multi(rows, success_reason={'action':'split','metadata':{'count': 5}})
R.success_empty(success_reason={'action':'filtered'}, context_after=None)
reason: TransformErrorReason = {'reason':'empty_batch'}
optional: TransformErrorReason | None = None
def build() -> TransformErrorReason:
    return {'reason':'empty_batch'}
other.error(response.json())
if result.reason is not None:
    print(result.reason['reason'])
""")
        == []
    )


def test_values_the_source_bounds_are_clean() -> None:
    assert (
        _check("""
from elspeth.contracts.evidence_excerpt import evidence_type, excerpt_text as short
R.error({'reason': 'invalid', 'error': short(str(exc)), 'details': [evidence_type(value)], 'row_count': len(rows)})
R.error({'reason': 'invalid', 'cause': 'missing' if unknown else short(text)})
R.error({'reason': 'invalid', 'expected': f'at most {len(rows)} rows, not {short(text)!r}'})
""")
        == []
    )


@pytest.mark.parametrize(
    "source",
    [
        "def why(exc):\n    detail = exc.reason\n    return detail",
        "class Skip:\n    def __init__(self, reason):\n        self.reason = reason",
        "result.reason['later'] = response",
    ],
)
def test_a_module_without_transform_results_has_no_evidence_sites(source: str) -> None:
    assert list(inspect_tree(ast.parse(source), "plugins/probe.py")) == []


def test_reasons_of_exceptions_and_other_objects_are_not_result_evidence() -> None:
    assert (
        _check("""
class Skip:
    def __init__(self, reason):
        self.reason = reason
try:
    load()
except URLError as exc:
    detail = exc.reason
""")
        == []
    )
    # A name that is also bound another way may hold a result.
    assert _check("try:\n    load()\nexcept URLError as exc:\n    pass\nexc = result\ndetail = exc.reason")


@pytest.mark.parametrize(
    "prefix,value",
    [
        ("", "excerpt_text(text)"),
        ("from other import excerpt_text", "excerpt_text(text)"),
        ("from elspeth.contracts.evidence_excerpt import excerpt_text\ndef excerpt_text(x):\n    return x", "excerpt_text(text)"),
        ("from elspeth.contracts.evidence_excerpt import excerpt_text\nexcerpt_text = str", "excerpt_text(text)"),
        ("from elspeth.contracts.evidence_excerpt import excerpt_text", "excerpt_text(text) + text"),
        ("from elspeth.contracts.evidence_excerpt import excerpt_text", "[excerpt_text(t) for t in texts]"),
        ("len = fake", "len(rows)"),
        ("", "str(text)[:200]"),
        ("", "f'{text}'"),
        ("", "f'{len(rows):{width}}'"),
    ],
)
def test_only_the_shared_helpers_prove_a_dynamic_value(prefix: str, value: str) -> None:
    assert _check(f"{prefix}\nR.error({{'reason': 'invalid', 'error': {value}}})")


def _findings(root: Path) -> list[Finding]:
    return list(RULE.analyze(ast.Module(body=[], type_ignores=[]), root, RuleContext(root=root)))


def _shipped_copy(tmp_path: Path) -> Path:
    import shutil

    root = Path(__file__).resolve().parents[3] / "src/elspeth/plugins"
    shutil.copytree(
        root, tmp_path / "plugins", ignore=lambda folder, names: [n for n in names if not (n.endswith(".py") or Path(folder, n).is_dir())]
    )
    return tmp_path


def test_shipped_plugins_match_the_baseline() -> None:
    root = Path(__file__).resolve().parents[3] / "src/elspeth"
    assert {name: count for name, count in unproved_counts(root).items() if count} == UNPROVED_SITES
    assert _findings(root) == []


@pytest.mark.parametrize("name", ["transforms/batch_stats.py", "transforms/passthrough.py"])
def test_a_new_unproved_producer_in_a_shipped_file_is_reported(tmp_path: Path, name: str) -> None:
    root = _shipped_copy(tmp_path)
    path = root / "plugins" / name
    path.write_text(path.read_text() + "\n\ndef added(raw):\n    return TransformResult.error({'reason': 'invalid', 'error': str(raw)})\n")
    findings = _findings(root)
    assert findings and {f.file_path for f in findings} == {f"plugins/{name}"}
    allowed = UNPROVED_SITES.get(name, 0)
    assert len(findings) == allowed + 1
    assert all(f"baseline {allowed}" in f.message for f in findings)


def test_a_proved_site_must_lower_the_baseline(tmp_path: Path) -> None:
    root = _shipped_copy(tmp_path)
    (root / "plugins/transforms/batch_stats.py").write_text("")
    [finding] = _findings(root)
    assert finding.file_path == "plugins/transforms/batch_stats.py"
    assert "lower UNPROVED_SITES" in finding.message


def test_a_baseline_entry_whose_file_is_gone_is_reported(tmp_path: Path) -> None:
    root = _shipped_copy(tmp_path)
    (root / "plugins/transforms/web_scrape.py").unlink()
    [finding] = _findings(root)
    assert finding.file_path == "plugins/transforms/web_scrape.py"
    assert "remove it from UNPROVED_SITES" in finding.message


def test_a_root_with_nothing_to_scan_is_reported(tmp_path: Path) -> None:
    [finding] = _findings(tmp_path)
    assert "no plugin source" in finding.message


def test_exception_transport_is_not_a_result_write_but_its_handoff_is_checked() -> None:
    findings = _check("""
class ParseError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        result.reason = reason
        self.reason['nested'] = raw
R.error(exc.reason)
""")
    assert sorted(f.line for f in findings) == [6, 8]


def test_whole_tree_scan_is_scoped_to_plugins_and_reports_broken_sources(tmp_path: Path) -> None:
    scope = tmp_path / "src/elspeth/plugins"
    scope.mkdir(parents=True)
    (tmp_path / "src/elspeth/ignored.py").write_text("TransformResult.error(raw)")
    (scope / "broken.py").write_text("def oops(")
    (scope / "bad.py").write_text("TransformResult.error(raw)")
    (scope / "good.py").write_text("TransformResult.error({'reason':'empty_batch'})")
    for root in (tmp_path, tmp_path / "src", scope.parent, scope):
        assert sorted(Path(s.path).name for s in inspect_root(root) if s.problem) == ["bad.py", "broken.py"]


def test_cli_reports_one_diagnostic_per_invalid_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "syntax.py").write_text("def fail(")
    (plugins / "bad.py").write_bytes(b"\xff")
    (plugins / "unsafe.py").write_text("TransformResult.error(raw)")
    registry = RuleRegistry()
    registry.register(RULE)
    args = argparse.Namespace(
        rules=RULE.id, format="json", root=tmp_path, repo_root=None, allowlist_dir=None, files=None, fail_on_inert=False
    )
    assert _run_check(args, registry=registry) == 1
    findings = json.loads(capsys.readouterr().out)
    assert sorted(f["rule_id"] for f in findings) == [RULE.id, "parse-error", "read-error"]


def _independent_sites(tree: ast.Module) -> list[tuple[int, int, str]]:
    """Collect public handoffs without calling the checker's resolver or decision procedure."""
    sites = []
    types = {"TransformResult", "TransformSuccessReason", "TransformErrorReason"}
    aliases = {
        item.asname: item.name
        for statement in ast.walk(tree)
        if isinstance(statement, ast.ImportFrom)
        for item in statement.names
        if item.asname and item.name in types
    }
    fields = {"reason", "success_reason", "context_after"}
    if not any(name in ast.unparse(tree) for name in types):
        return []
    bound = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    bound |= {n.arg for n in ast.walk(tree) if isinstance(n, ast.arg)}
    not_results = {"self", *({n.name for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)} - bound)}
    called = {call.func for call in ast.walk(tree) if isinstance(call, ast.Call)}
    reason_names = types - {"TransformResult"}
    reason_names.update(name for name, target in aliases.items() if target != "TransformResult")

    def reason_annotation(expr: ast.expr) -> bool:
        return any(ast.unparse(part).split(".")[-1].strip("'") in reason_names for part in ast.walk(expr) if isinstance(part, ast.expr))

    def evidence_access(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Subscript):
            return evidence_access(expr.value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
            return evidence_access(expr.func.value)
        return isinstance(expr, ast.Attribute) and expr.attr in fields and ast.unparse(expr.value) not in not_results

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = ast.unparse(node.func).split(".")
            target[0] = aliases.get(target[0], target[0])
            if (
                isinstance(node.func, ast.Attribute)
                and evidence_access(node.func.value)
                and node.func.attr
                in {"update", "setdefault", "append", "extend", "insert", "clear", "pop", "popitem", "remove", "__setitem__", "__ior__"}
            ):
                sites.append((node.lineno, node.col_offset, "mutation"))
            if target[-1] in types or (len(target) >= 2 and target[-2] == "TransformResult"):
                sites.append((node.lineno, node.col_offset, target[-1]))
                for kw in node.keywords:
                    if kw.arg == "context_after":
                        sites.append((kw.lineno, kw.col_offset, "context"))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if reason_annotation(node.annotation):
                sites.append((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns is not None:
            if reason_annotation(node.returns):
                sites.append((node.lineno, node.col_offset, "builder"))
        elif isinstance(node, ast.Subscript | ast.Attribute) and isinstance(node.ctx, ast.Store | ast.Del):
            if evidence_access(node):
                sites.append((node.lineno, node.col_offset, "write"))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node not in called:
            receiver = ast.unparse(node.value).split(".")[-1]
            if aliases.get(receiver, receiver) == "TransformResult":
                sites.append((node.lineno, node.col_offset, "escape"))
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            source = node.value
            target = ast.unparse(source).split(".") if isinstance(source, (ast.Name, ast.Attribute)) else [""]
            target[0] = aliases.get(target[0], target[0])
            if target[-1] in types or evidence_access(source) or (isinstance(source, ast.Attribute) and evidence_access(source.value)):
                sites.append((source.lineno, source.col_offset, "escape"))
    return sorted(sites)


def test_all_shipped_handoffs_are_inspected() -> None:
    from tests.helpers.tree_gate import iter_gate_sources

    root = Path(__file__).resolve().parents[3] / "src/elspeth"
    expected = sorted(
        (file.path.relative_to(root).as_posix(), *site)
        for file in iter_gate_sources(root / "plugins")
        for site in _independent_sites(file.tree)
    )
    actual = sorted((site.path, site.line, site.column, site.role) for site in inspect_root(root))
    assert expected
    assert actual == expected


def test_lost_success_or_assignment_detection_changes_the_inventory() -> None:
    tree = ast.parse("""
from elspeth.contracts import TransformResult
from elspeth.contracts import TransformResult as Outcome
from elspeth.contracts.errors import TransformErrorReason as Reason
Outcome.error(raw)
detail: Reason = raw
def alias_builder() -> Reason:
    return raw
TransformResult.error(raw)
TransformResult.success(row, success_reason=raw)
TransformResult.success_multi(rows, success_reason=raw)
TransformResult.success_empty(success_reason=raw, context_after=ctx)
TransformErrorReason(reason=raw)
TransformSuccessReason(action=raw)
TransformResult('error', None, raw)
reason: TransformErrorReason = raw
def builder() -> TransformErrorReason:
    return raw
result.reason['detail'] = raw
result.success_reason['metadata'].update(raw)
result.success_reason.get('metadata').update(raw)
indirect = partial(TransformResult.error, raw)
m = result.reason
""")
    expected = _independent_sites(tree)
    observed = list(inspect_tree(tree, "plugins/probe.py"))
    assert sorted((s.line, s.column, s.role) for s in observed) == expected
    assert all(s.problem for s in observed)
    for role in (
        "error",
        "success",
        "success_multi",
        "success_empty",
        "context",
        "TransformResult",
        "TransformErrorReason",
        "TransformSuccessReason",
        "assignment",
        "builder",
        "write",
        "mutation",
        "escape",
    ):
        assert sorted((s.line, s.column, s.role) for s in observed if s.role != role) != expected
