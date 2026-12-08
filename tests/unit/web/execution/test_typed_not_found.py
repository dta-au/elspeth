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


# Every handler in the execution routes that catches ValueError, by enclosing function and caught types, in
# source order. The outcome scan above sees only a not-found answer written inside the handler; a handler that
# sets a flag and answers not-found after the ``try`` is invisible to it. Pinning the exact set means any new or
# widened ValueError handler fails here until it is reviewed for the same defect.
_REVIEWED_VALUE_ERROR_HANDLERS: tuple[tuple[str, str], ...] = (
    # Client Range header parse -> 416.
    ("_parse_single_range", "ValueError"),
    # Landscape accounting loader failure -> run integrity error (500).
    ("_load_run_status_snapshot_with_accounting", "ValueError"),
    # Ownership read fault -> log, close 1011, re-raise.
    ("create_execution_router.websocket_run_progress", "ValueError"),
    # Seed and idle status projection faults -> log, close 1011, re-raise.
    ("create_execution_router.websocket_run_progress", "(ValueError, _RunStatusIntegrityError)"),
    ("create_execution_router.websocket_run_progress", "(ValueError, _RunStatusIntegrityError)"),
    # Client run id parse only (the try holds nothing else) -> 4004.
    ("_poll_durable_run_progress", "ValueError"),
    # Durable poll internal faults -> log, close 1011, re-raise.
    (
        "_poll_durable_run_progress",
        "(ValueError, contract_errors.AuditIntegrityError, _RunStatusIntegrityError, RunSessionIntegrityError)",
    ),
)


def _value_error_handlers(source: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, (*scope, child.name))
                continue
            if (
                isinstance(child, ast.ExceptHandler)
                and child.type is not None
                and any(_named(caught, "ValueError") for caught in ast.walk(child.type))
            ):
                found.append((".".join(scope), ast.unparse(child.type)))
            visit(child, scope)

    visit(ast.parse(source), ())
    return found


def test_value_error_handler_inventory_detects_a_flag_form_not_found() -> None:
    source = dedent("""\
        async def probe():
            try:
                owned = await read_run()
            except RunNotFoundError:
                owned = False
            if not owned:
                await websocket.close(code=RunStreamCloseCode.RUN_UNAVAILABLE)
        """)
    widened = source.replace("except RunNotFoundError:", "except ValueError:")
    assert _broad_not_found_lines(widened) == []
    assert _value_error_handlers(source) == []
    assert _value_error_handlers(widened) == [("probe", "ValueError")]


def test_value_error_handler_inventory_distinguishes_typed_and_generic_422() -> None:
    source = dedent("""\
        async def execute_pipeline():
            try:
                await execute()
            except (LiteralCredentialEnvelopeRefused, EnvironmentReferenceEnvelopeRefused):
                raise HTTPException(status_code=422)
        """)
    widened = source.replace("LiteralCredentialEnvelopeRefused", "ValueError")
    assert _value_error_handlers(source) == []
    assert _value_error_handlers(widened) == [("execute_pipeline", "(ValueError, EnvironmentReferenceEnvelopeRefused)")]


def test_execution_route_value_error_handlers_are_the_reviewed_set() -> None:
    assert tuple(_value_error_handlers(_ROUTES.read_text(encoding="utf-8"))) == _REVIEWED_VALUE_ERROR_HANDLERS
