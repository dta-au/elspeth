"""Detect CLI documents that would silently follow diagnostics to stderr."""

import ast
import sys
from io import StringIO
from pathlib import Path

import pytest

from elspeth.cli import _MACHINE_OUTPUTS, _MachineOutput
from elspeth.cli_output import machine_document, reserve_stdout


def test_machine_output_restores_both_streams_after_an_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    output, diagnostics = StringIO(), StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    monkeypatch.setattr(sys, "stderr", diagnostics)
    with pytest.raises(RuntimeError, match="interrupted"), reserve_stdout():
        assert sys.stdout is diagnostics
        machine_document().write("{}")
        raise RuntimeError("interrupted")
    assert sys.stdout is output and sys.stderr is diagnostics
    assert output.getvalue() == "{}\n"
    monkeypatch.setattr(sys, "stdout", StringIO())
    assert machine_document().stream is sys.stdout


def _machine_truth(test: ast.expr, mode: _MachineOutput) -> bool | None:
    """Evaluate only the parsed mode. Other conditions can go either way."""
    if isinstance(test, ast.Name) and test.id == mode.parameter:
        return bool(mode.value)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        truth = _machine_truth(test.operand, mode)
        return None if truth is None else not truth
    if isinstance(test, ast.BoolOp):
        values = [_machine_truth(value, mode) for value in test.values]
        decisive = isinstance(test.op, ast.Or)
        if decisive in values:
            return decisive
        return None if None in values else not decisive
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        if isinstance(right, ast.Name):
            left, right = right, left
        if isinstance(left, ast.Name) and left.id == mode.parameter and isinstance(right, ast.Constant):
            if isinstance(test.ops[0], ast.Eq):
                return mode.value == right.value
            if isinstance(test.ops[0], ast.NotEq):
                return mode.value != right.value
    return None


def _unowned_writes(source: str) -> list[int]:
    modes = {mode.parameter: mode for mode in _MACHINE_OUTPUTS.values()}
    commands = {callback.__name__: mode for callback, mode in _MACHINE_OUTPUTS.items()}
    findings: list[int] = []

    def visit(node: ast.AST, mode: _MachineOutput | None, machine: bool) -> None:
        if isinstance(node, ast.FunctionDef):
            parameters = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            if node.name in commands:
                mode = commands[node.name]
                machine = True
            else:
                mode = next((modes[arg.arg] for arg in parameters if arg.arg in modes), mode)
                machine = machine or node.name == "create_json_formatters"
        if isinstance(node, ast.If) and mode is not None:
            truth = _machine_truth(node.test, mode)
            guarded = machine or any(isinstance(part, ast.Name) and part.id == mode.parameter for part in ast.walk(node.test))
            visit(node.test, mode, machine)
            for statement in node.body:
                visit(statement, mode, guarded and truth is not False)
            for statement in node.orelse:
                visit(statement, mode, guarded and truth is not True)
            return
        if isinstance(node, ast.Call) and ast.unparse(node.func) in {"typer.echo", "click.echo", "print", "sys.stdout.write"}:
            keywords = {kw.arg: ast.unparse(kw.value) for kw in node.keywords}
            stderr = keywords.get("file") == "sys.stderr" or ("file" not in keywords and keywords.get("err") == "True")
            serialized = any(isinstance(part, ast.Attribute) and part.attr == "dumps" for part in ast.walk(node))
            if not stderr and (machine or serialized):
                findings.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, mode, machine)

    visit(ast.parse(source), None, False)
    return findings


@pytest.mark.parametrize("module", ["cli.py", "cli_formatters.py"])
def test_machine_branches_and_json_formatters_use_document_writer(module: str) -> None:
    source = Path(__file__).resolve().parents[3] / "src" / "elspeth" / module
    assert _unowned_writes(source.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("parameter", "guard", "expected"),
    [
        ("output_format", "output_format == 'json'", [3]),
        ("output_format", "output_format != 'json'", [5]),
        ("output_format", "output_format != 'none'", [3]),
        ("json_output", "not json_output", [5]),
        ("json_output", "json_output or no_tui", [3]),
        ("json_output", "json_output and execute", [3, 5]),
    ],
)
def test_mode_polarity_controls(parameter: str, guard: str, expected: list[int]) -> None:
    source = f"""def leaf({parameter}):
    if {guard}:
        typer.echo(payload)
    else:
        print(payload)
"""
    assert _unowned_writes(source) == expected


def test_document_gate_rejects_lost_events_and_allows_explicit_stderr() -> None:
    assert _unowned_writes("def run(output_format):\n    print(payload)") == [2]
    assert _unowned_writes("def run(output_format):\n    if output_format == 'console':\n        print(payload)") == []
    assert _unowned_writes("def create_json_formatters():\n    def callback():\n        click.echo(payload)") == [3]
    assert _unowned_writes("typer.echo(json_mod.dumps(event))") == [1]
    assert _unowned_writes("typer.echo(json.dumps(error), err=True)") == []
    assert _unowned_writes("typer.echo(json.dumps(error), err=True, file=sys.stdout)") == [1]
