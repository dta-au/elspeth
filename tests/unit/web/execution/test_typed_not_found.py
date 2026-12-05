"""A generic ValueError cannot justify reporting that a run is unavailable."""

import ast
from pathlib import Path
from textwrap import dedent

import pytest

import elspeth

_ROUTES = Path(elspeth.__file__).parent / "web" / "execution" / "routes.py"


def _named(node: ast.AST | None, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _first_argument(call: ast.Call, keyword: str) -> ast.expr | None:
    return next((arg.value for arg in call.keywords if arg.arg == keyword), call.args[0] if call.args else None)


def _maps_to_not_found(node: ast.AST) -> bool:
    if isinstance(node, (ast.Raise, ast.Return)):
        value = node.exc if isinstance(node, ast.Raise) else node.value
        target = value.func if isinstance(value, ast.Call) else value
        if isinstance(node, ast.Raise) and _named(target, "_RunStatusNotFoundError"):
            return True
        if isinstance(value, ast.Call):
            if _named(target, "_run_not_found_http"):
                return True
            if _named(target, "HTTPException"):
                status = _first_argument(value, "status_code")
                return isinstance(status, ast.Constant) and status.value == 404
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "close"
        and _named(node.func.value, "websocket")
    ):
        code = _first_argument(node, "code")
        return isinstance(code, ast.Attribute) and code.attr == "RUN_UNAVAILABLE" and _named(code.value, "RunStreamCloseCode")
    return False


def _broad_not_found_lines(source: str) -> list[int]:
    return sorted(
        handler.lineno
        for handler in ast.walk(ast.parse(source))
        if isinstance(handler, ast.ExceptHandler)
        and handler.type is not None
        and any(_named(caught, "ValueError") for caught in ast.walk(handler.type))
        and any(_maps_to_not_found(node) for statement in handler.body for node in ast.walk(statement))
    )


@pytest.mark.parametrize(
    ("caught", "outcome"),
    [
        ("ValueError", "raise HTTPException(status_code=404)"),
        ("(TypeError, ValueError) as exc", "raise _run_not_found_http() from exc"),
        ("ValueError as exc", "return _run_not_found_http()"),
        ("(ValueError, TypeError)", "raise _RunStatusNotFoundError"),
        ("ValueError", "await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE)"),
    ],
)
def test_scanner_flags_broad_handlers_but_not_typed_handlers(caught: str, outcome: str) -> None:
    source = dedent(f"""\
        async def probe():
            try:
                await read_run()
            except {caught}:
                {outcome}
        """)
    assert _broad_not_found_lines(source) == [4]
    assert _broad_not_found_lines(source.replace("ValueError", "RunNotFoundError")) == []


def test_execution_route_not_found_requires_more_than_value_error() -> None:
    assert _broad_not_found_lines(_ROUTES.read_text(encoding="utf-8")) == []
