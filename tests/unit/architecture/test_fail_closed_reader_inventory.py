"""Guard typed absence against broad exception handling at stored reads."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

from elspeth.web.sessions.protocol import CompositionStateNotFoundError, RunNotFoundError, SessionNotFoundError

_ROOT = Path(__file__).resolve().parents[3]
_ERRORS = frozenset(
    {
        "elspeth.web.sessions.protocol.SessionNotFoundError",
        "elspeth.web.sessions.protocol.CompositionStateNotFoundError",
        "elspeth.web.sessions.protocol.RunNotFoundError",
    }
)
_BROAD = {"ValueError", "Exception", "BaseException"}
_REVIEWED_UNRESOLVED: dict[tuple[str, str], str] = {
    ("src/elspeth/cli.py", "elspeth.cli.health"): "SQL connection execute is not an owned session reader.",
    (
        "src/elspeth/core/rate_limit/limiter.py",
        "elspeth.core.rate_limit.limiter.RateLimiter.acquire",
    ): "Rate-limit SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._initialize_via_engine",
    ): "Schema initialization SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/doctor.py",
        "elspeth.web.doctor._inspect_via_engine",
    ): "Schema inspection SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/schema_probe.py",
        "elspeth.web.schema_probe._run_locked",
    ): "Schema probe SQL execute does not dispatch a session reader.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl.load_graph_recovery_context._sync",
    ): "Raw SQL execute has an unrelated receiver despite the shared method tail.",
    (
        "src/elspeth/web/sessions/service.py",
        "elspeth.web.sessions.service.SessionServiceImpl.read_current_composition_graph._sync",
    ): "Raw SQL execute has an unrelated receiver despite the shared method tail.",
    (
        "tests/helpers/app_failed_physical_child.py",
        "tests.helpers.app_failed_physical_child.run_failed_actual_callback_control",
    ): "Cancellation control uses a task receiver, not a session reader.",
    (
        "tests/helpers/execute_failed_physical_join_child.py",
        "tests.helpers.execute_failed_physical_join_child.run_failed_callback_control",
    ): "Cancellation control uses a task receiver, not a session reader.",
    (
        "tests/integration/web/test_compose_loop_concurrent_sessions.py",
        "tests.integration.web.test_compose_loop_concurrent_sessions.test_cross_allocator_save_state_serialises_with_persist_turn._persist_worker",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/core/landscape/test_write_intent_begin.py",
        "tests.unit.core.landscape.test_write_intent_begin.TestLockAtBegin.test_two_write_intent_transactions_serialize.second_writer",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/core/landscape/test_write_intent_begin.py",
        "tests.unit.core.landscape.test_write_intent_begin.TestStaticPoolConnectionSerialization.test_concurrent_write_connections_on_static_pool_do_not_collide.writer",
    ): "Test SQL execute is not an owned session reader.",
    (
        "tests/unit/engine/test_sink_effect_executor.py",
        "tests.unit.engine.test_sink_effect_executor.test_preparation_claim_stays_live_while_adapter_installs_local_stage",
    ): "Sink-effect executor call is not an owned session reader.",
    (
        "tests/unit/engine/test_sink_effect_lease_wait.py",
        "tests.unit.engine.test_sink_effect_lease_wait.test_execution_heartbeat_prevents_takeover_during_blocked_publication.run_holder",
    ): "Sink-effect executor call is not an owned session reader.",
    (
        "tests/unit/web/composer/test_provider_quota_end_to_end.py",
        "tests.unit.web.composer.test_provider_quota_end_to_end.test_legacy_retry_settlement_failure_preserves_original_provider_evidence",
    ): "Task cancellation control is not an owned session reader.",
    (
        "tests/unit/web/execution/test_file_inject_upload_only_readiness.py",
        "tests.unit.web.execution.test_file_inject_upload_only_readiness._run_admission",
    ): "Pipeline executor call is not a session reader.",
    (
        "tests/unit/web/execution/test_inline_blob_prompt_surface_readiness.py",
        "tests.unit.web.execution.test_inline_blob_prompt_surface_readiness._run_admission",
    ): "Pipeline executor call is not a session reader.",
    (
        "tests/unit/web/sessions/test_run_composer_turn.py",
        "tests.unit.web.sessions.test_run_composer_turn.test_retained_history_registered_child_cancel_hands_original_after_actual_sql",
    ): "Task cancellation control is not an owned session reader.",
}


@dataclass(frozen=True)
class _Site:
    path: str
    function: str
    line: int
    shape: str
    caught: frozenset[str]
    reraises: bool = False


def _module(path: Path) -> str:
    parts = path.with_suffix("").parts
    marker = parts.index("src") if "src" in parts else parts.index("tests")
    return ".".join(parts[marker + (1 if parts[marker] == "src" else 0) :])


def _imports(tree: ast.Module, module: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if node.level:
                package = module.rpartition(".")[0]
                for _ in range(node.level - 1):
                    package = package.rpartition(".")[0]
                source: str | None = f"{package}.{node.module}" if node.module else package
            else:
                source = node.module
            if source is None:
                continue
            for item in node.names:
                aliases[item.asname or item.name] = f"{source}.{item.name}"
        elif isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name
    return aliases


def _name(node: ast.expr, imports: dict[str, str], module: str) -> str | None:
    if isinstance(node, ast.Name):
        return imports.get(node.id, f"{module}.{node.id}")
    if isinstance(node, ast.Attribute):
        prefix = _name(node.value, imports, module)
        return f"{prefix}.{node.attr}" if prefix is not None else None
    return None


def _effects(statements: list[ast.stmt]) -> list[ast.AST]:
    found: list[ast.AST] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            return None

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            return None

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return None

        def generic_visit(self, node: ast.AST) -> None:
            found.append(node)
            super().generic_visit(node)

    visitor = Visitor()
    for statement in statements:
        visitor.visit(statement)
    return found


@dataclass(frozen=True)
class _Function:
    name: str
    module: str
    owner: str | None
    node: ast.FunctionDef | ast.AsyncFunctionDef
    imports: dict[str, str]
    local_types: dict[str, str]
    field_types: dict[str, str]


def _functions(tree: ast.Module, module: str) -> dict[str, _Function]:
    imports = _imports(tree, module)
    result: dict[str, _Function] = {}

    def visit(statements: list[ast.stmt], parent: str, owner: str | None, field_types: dict[str, str]) -> None:
        for node in statements:
            if isinstance(node, ast.ClassDef):
                owned_fields: dict[str, str] = {}
                initializer = next(
                    (item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__"),
                    None,
                )
                if initializer is not None:
                    parameter_types = {
                        arg.arg: resolved
                        for arg in (*initializer.args.posonlyargs, *initializer.args.args, *initializer.args.kwonlyargs)
                        if arg.annotation is not None
                        if (resolved := _name(arg.annotation, imports, module)) is not None
                    }
                    for child in _effects(initializer.body):
                        if isinstance(child, ast.Assign) and isinstance(child.value, ast.Name) and child.value.id in parameter_types:
                            for target in child.targets:
                                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                                    owned_fields[target.attr] = parameter_types[child.value.id]
                visit(node.body, f"{parent}.{node.name}", f"{parent}.{node.name}", owned_fields)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{parent}.{node.name}"
                local_types: dict[str, str] = {}
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                    if arg.annotation is not None and (resolved := _name(arg.annotation, imports, module)) is not None:
                        local_types[arg.arg] = resolved
                for child in _effects(node.body):
                    if (
                        isinstance(child, ast.AnnAssign)
                        and isinstance(child.target, ast.Name)
                        and (resolved := _name(child.annotation, imports, module)) is not None
                    ):
                        local_types[child.target.id] = resolved
                result[qualified] = _Function(qualified, module, owner, node, imports, local_types, field_types)
                visit(node.body, qualified, owner, field_types)

    visit(tree.body, module, None, {})
    return result


def _call_target(call: ast.Call, function: _Function, known: set[str]) -> str | None:
    target = call.func
    if isinstance(target, ast.Name):
        imported = _name(target, function.imports, function.module)
        nested = f"{function.name}.{target.id}"
        return nested if nested in known else imported
    if isinstance(target, ast.Attribute):
        if isinstance(target.value, ast.Attribute) and isinstance(target.value.value, ast.Name) and target.value.value.id == "self":
            field_type = function.field_types.get(target.value.attr)
            if field_type is not None:
                return f"{field_type}.{target.attr}"
        if isinstance(target.value, ast.Name):
            receiver = target.value.id
            if receiver == "self" and function.owner is not None:
                return f"{function.owner}.{target.attr}"
            if receiver in function.local_types:
                return f"{function.local_types[receiver]}.{target.attr}"
        return _name(target, function.imports, function.module)
    return None


def _function_index(parsed: dict[Path, ast.Module]) -> dict[str, _Function]:
    return {name: fn for path, tree in parsed.items() for name, fn in _functions(tree, _module(path)).items()}


def _caught_absence_for_node(function: _Function) -> dict[int, frozenset[str]]:
    """Record owned exceptions intercepted by an enclosing named handler."""
    caught: dict[int, frozenset[str]] = {}

    def visit(node: ast.AST, blocked: frozenset[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            handled = frozenset(
                error
                for arm in node.handlers
                if not any(isinstance(child, ast.Raise) and child.exc is None for child in _effects(arm.body))
                for error in _ERRORS
                if error.rsplit(".", 1)[-1] in _caught(arm.type)
            )
            for statement in node.body:
                visit(statement, blocked | handled)
            for child_node in (*node.handlers, *node.orelse, *node.finalbody):
                visit(child_node, blocked)
            return
        if isinstance(node, (ast.Call, ast.Raise)):
            caught[id(node)] = blocked
        for child in ast.iter_child_nodes(node):
            visit(child, blocked)

    for statement in function.node.body:
        visit(statement, frozenset())
    return caught


def _raising_functions(index: dict[str, _Function], *, last_name_fallback: bool = False) -> dict[str, frozenset[str]]:
    known = set(index)
    direct: dict[str, set[str]] = {name: set() for name in known}
    edges: dict[str, list[tuple[str, frozenset[str]]]] = {}
    for name, function in index.items():
        effects = _effects(function.node.body)
        blocked_nodes = _caught_absence_for_node(function)
        for node in effects:
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                error = _name(node.exc.func, function.imports, function.module)
                if error in _ERRORS and error not in blocked_nodes.get(id(node), frozenset()):
                    direct[name].add(error)
        edges[name] = [
            (target, blocked_nodes.get(id(node), frozenset()))
            for node in effects
            if isinstance(node, ast.Call)
            if (target := _call_target(node, function, known)) is not None
        ]
    # An annotated protocol dispatches to the corresponding owned implementation.
    for name in known:
        if ".SessionServiceProtocol." in name:
            implementation = name.replace(".protocol.SessionServiceProtocol.", ".service.SessionServiceImpl.")
            if implementation in known:
                edges[name].append((implementation, frozenset()))
    raising = direct
    while True:
        changed = False
        by_tail: dict[str, set[str]] = {}
        if last_name_fallback:
            for candidate, errors in raising.items():
                by_tail.setdefault(candidate.rsplit(".", 1)[-1], set()).update(errors)
        for name, targets in edges.items():
            for target, blocked in targets:
                available = set(raising.get(target, set()))
                if last_name_fallback:
                    available.update(by_tail.get(target.rsplit(".", 1)[-1], set()))
                available.difference_update(blocked)
                if not available <= raising[name]:
                    raising[name].update(available)
                    changed = True
        if not changed:
            return {name: frozenset(errors) for name, errors in raising.items() if errors}


def _caught(node: ast.expr | None) -> frozenset[str]:
    if node is None:
        return frozenset({"BaseException"})
    if isinstance(node, ast.Tuple):
        return frozenset().union(*(_caught(item) for item in node.elts))
    if isinstance(node, ast.Name):
        return frozenset({node.id})
    if isinstance(node, ast.Attribute):
        return frozenset({node.attr})
    return frozenset()


def _always_reraises(statements: list[ast.stmt]) -> bool:
    """Conservatively accept only control flow that cannot leave a handler normally."""
    if any(isinstance(node, (ast.Return, ast.Break, ast.Continue)) for node in _effects(statements)):
        return False
    for statement in statements:
        if isinstance(statement, ast.Raise):
            return True
        if isinstance(statement, ast.If) and statement.orelse and _always_reraises(statement.body) and _always_reraises(statement.orelse):
            return True
        if isinstance(statement, (ast.Return, ast.Break, ast.Continue)):
            return False
    return False


def _review_key(path: Path, function: str) -> tuple[str, str]:
    return (str(path.relative_to(_ROOT)) if path.is_relative_to(_ROOT) else str(path), function)


def _raises(
    statements: list[ast.stmt],
    function: _Function,
    raising: dict[str, frozenset[str]],
    known: set[str],
    *,
    last_name_fallback: bool = False,
    raising_tails: frozenset[str] = frozenset(),
) -> bool:
    for node in _effects(statements):
        if (
            isinstance(node, ast.Raise)
            and isinstance(node.exc, ast.Call)
            and _name(node.exc.func, function.imports, function.module) in _ERRORS
        ):
            return True
        if isinstance(node, ast.Call):
            target = _call_target(node, function, known)
            if target is not None and raising.get(target):
                return True
            if last_name_fallback and target is not None and target.rsplit(".", 1)[-1] in raising_tails:
                return True
    return False


def _sites(
    path: Path,
    tree: ast.Module,
    index: dict[str, _Function],
    raising: dict[str, frozenset[str]],
    *,
    last_name_fallback: bool = False,
) -> tuple[list[_Site], list[str]]:
    sites: list[_Site] = []
    unresolved: list[str] = []
    known = set(index)
    raising_tails = frozenset(name.rsplit(".", 1)[-1] for name in raising)
    for function in _functions(tree, _module(path)).values():
        for node in _effects(function.node.body):
            if isinstance(node, (ast.Try, ast.TryStar)):
                broad = [arm for arm in node.handlers if _caught(arm.type) & _BROAD]
                if not broad:
                    continue
                named = {
                    error
                    for error in _ERRORS
                    if any(error.rsplit(".", 1)[-1] in _caught(arm.type) for arm in node.handlers[: node.handlers.index(broad[0])])
                }
                if named == _ERRORS:
                    continue
                risky = [arm for arm in broad if "ValueError" in _caught(arm.type) or not _always_reraises(arm.body)]
                if risky:
                    for call in (child for child in _effects(node.body) if isinstance(child, ast.Call)):
                        target = _call_target(call, function, known)
                        tail = ast.unparse(call.func).rsplit(".", 1)[-1]
                        if (target is None or target not in known) and tail in raising_tails:
                            unresolved.append(f"{path}:{call.lineno} {function.name}: {ast.unparse(call.func)}")
                if _raises(
                    node.body,
                    function,
                    raising,
                    known,
                    last_name_fallback=last_name_fallback,
                    raising_tails=raising_tails,
                ):
                    for arm in broad:
                        sites.append(_Site(str(path), function.name, arm.lineno, "except", _caught(arm.type), _always_reraises(arm.body)))
                    for arm in node.handlers:
                        if any(
                            isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Name)
                            and child.func.id == "isinstance"
                            and len(child.args) >= 2
                            and "ValueError" in _caught(child.args[1])
                            for child in _effects(arm.body)
                        ):
                            sites.append(_Site(str(path), function.name, arm.lineno, "isinstance", frozenset({"ValueError"})))
            elif isinstance(node, (ast.With, ast.AsyncWith)) and _raises(
                node.body, function, raising, known, last_name_fallback=last_name_fallback, raising_tails=raising_tails
            ):
                for item in node.items:
                    if not isinstance(item.context_expr, ast.Call):
                        continue
                    target = _name(item.context_expr.func, function.imports, function.module)
                    names = frozenset().union(*(_caught(arg) for arg in item.context_expr.args))
                    if target in {"contextlib.suppress", "pytest.raises"} and names & _BROAD:
                        sites.append(_Site(str(path), function.name, node.lineno, target, names))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"exception_handler", "add_exception_handler"} and node.args and "ValueError" in _caught(node.args[0]):
                    sites.append(_Site(str(path), function.name, node.lineno, "registered_handler", frozenset({"ValueError"})))
    return sites, unresolved


def _inventory(paths: tuple[Path, ...] | None = None, *, last_name_fallback: bool = False) -> tuple[list[_Site], list[str]]:
    if paths is None:
        paths = (*(_ROOT / "src" / "elspeth").rglob("*.py"), *(_ROOT / "tests").rglob("*.py"))
    parsed = {path: ast.parse(path.read_text()) for path in paths}
    source = {path: tree for path, tree in parsed.items() if "src" in path.parts}
    index = _function_index(source)
    raising = _raising_functions(index, last_name_fallback=last_name_fallback)
    sites: list[_Site] = []
    unresolved: list[str] = []
    for path, tree in parsed.items():
        found, unknown = _sites(path, tree, index, raising, last_name_fallback=last_name_fallback)
        sites.extend(found)
        unresolved.extend(unknown)
    return sites, unresolved


def _gate_findings(
    sites: list[_Site], unresolved: list[str], reviewed: dict[tuple[str, str], str]
) -> tuple[list[tuple[str, str, int, str]], set[tuple[str, str]], set[tuple[str, str]]]:
    unsafe = [
        (site.path, site.function, site.line, site.shape)
        for site in sites
        if "/src/elspeth/" in site.path
        and ("ValueError" in site.caught or (site.caught & {"Exception", "BaseException"} and not site.reraises))
    ]
    observed = {_review_key(Path(site.split(":", 1)[0]), site.split(" ", 1)[1].split(": ", 1)[0]) for site in unresolved}
    assert all(reason.strip() for reason in reviewed.values())
    return unsafe, observed - reviewed.keys(), reviewed.keys() - observed


def test_inventory_controls(tmp_path: Path) -> None:
    source = _ROOT / "src/elspeth/web/sessions/routes/_helpers.py"
    original = source.read_text()
    assert 'except ValueError:\n        raise HTTPException(status_code=404, detail="Session not found")' not in original
    reverted = original.replace(
        'except SessionNotFoundError:\n        raise HTTPException(status_code=404, detail="Session not found")',
        'except ValueError:\n        raise HTTPException(status_code=404, detail="Session not found")',
        1,
    )
    assert reverted != original
    fixture = tmp_path / "src/elspeth/web/sessions/routes/_helpers.py"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(reverted)
    parsed = ast.parse(reverted)
    related = {
        fixture: parsed,
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }
    index = _function_index(related)
    raising = _raising_functions(index)
    hits, _ = _sites(fixture, parsed, index, raising)
    assert any(site.function.endswith("._verify_session_ownership") and "ValueError" in site.caught for site in hits)
    fixture.write_text(original)
    hits, _ = _sites(fixture, ast.parse(original), index, raising)
    assert not any(site.function.endswith("._verify_session_ownership") and "ValueError" in site.caught for site in hits)
    blob_source = _ROOT / "src/elspeth/web/blobs/routes.py"
    blob_tree = ast.parse(blob_source.read_text())
    miss, _ = _sites(blob_source, blob_tree, index, raising)
    assert not any(site.function.endswith(".create_blob_upload") and "ValueError" in site.caught for site in miss)


def test_gate_detects_new_value_error_arm_around_owned_read(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/web/blobs/routes.py"
    fixture.parent.mkdir(parents=True)
    original = (_ROOT / "src/elspeth/web/blobs/routes.py").read_text()
    fixture.write_text(
        original + "\n\ndef new_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n"
        "        return service.get_session(session_id)\n"
        "    except ValueError:\n"
        "        return None\n"
    )
    related = {
        fixture: ast.parse(fixture.read_text()),
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }
    index = _function_index(related)
    raising = _raising_functions(index)
    hits, unresolved = _sites(fixture, related[fixture], index, raising)
    assert not any("new_reader:" in site for site in unresolved)
    planted = [(site.function, site.shape, site.caught) for site in hits if site.function.endswith(".new_reader")]
    assert planted == [("elspeth.web.blobs.routes.new_reader", "except", frozenset({"ValueError"}))]
    unsafe, _, _ = _gate_findings(hits, unresolved, {})
    assert any(function.endswith(".new_reader") for _, function, _, _ in unsafe)
    fixture.write_text(original)
    clean_hits, clean_unresolved = _sites(fixture, ast.parse(original), index, raising)
    assert not any(site.function.endswith(".new_reader") for site in clean_hits)
    clean_unsafe, _, _ = _gate_findings(clean_hits, clean_unresolved, {})
    assert clean_unsafe == []


def test_gate_detects_swallowing_broad_arm_and_unresolved_receiver(tmp_path: Path) -> None:
    fixture = tmp_path / "src/elspeth/web/blobs/routes.py"
    fixture.parent.mkdir(parents=True)
    original = (_ROOT / "src/elspeth/web/blobs/routes.py").read_text()
    related = {
        _ROOT / "src/elspeth/web/sessions/service.py": ast.parse((_ROOT / "src/elspeth/web/sessions/service.py").read_text()),
        _ROOT / "src/elspeth/web/sessions/protocol.py": ast.parse((_ROOT / "src/elspeth/web/sessions/protocol.py").read_text()),
    }

    def scan(text: str) -> tuple[list[_Site], list[str]]:
        fixture.write_text(text)
        parsed = ast.parse(text)
        index = _function_index({**related, fixture: parsed})
        return _sites(fixture, parsed, index, _raising_functions(index))

    broad, broad_unresolved = scan(
        original + "\n\ndef broad_reader(service: SessionServiceProtocol, session_id):\n"
        "    try:\n        return service.get_session(session_id)\n"
        "    except Exception:\n        return None\n"
    )
    assert any(site.function.endswith(".broad_reader") and not site.reraises for site in broad)
    broad_unsafe, _, _ = _gate_findings(broad, broad_unresolved, {})
    assert any(function.endswith(".broad_reader") for _, function, _, _ in broad_unsafe)
    _, unresolved = scan(
        original + "\n\ndef unresolved_reader(receiver, run_id):\n"
        "    try:\n        return receiver.get_run(run_id)\n"
        "    except ValueError:\n        return None\n"
    )
    assert any(".unresolved_reader:" in site for site in unresolved)
    clean, clean_unresolved = scan(original)
    assert not any(site.function.endswith((".broad_reader", ".unresolved_reader")) for site in clean)
    assert not any(".unresolved_reader:" in site for site in clean_unresolved)
    clean_unsafe, _, _ = _gate_findings(clean, clean_unresolved, {})
    assert clean_unsafe == []


def test_gate_rejects_stale_reviewed_unresolved_entry() -> None:
    _, unexpected, stale = _gate_findings([], [], {("src/elspeth/web/absent.py", "absent.reader"): "reviewed receiver"})
    assert not unexpected
    assert stale == {("src/elspeth/web/absent.py", "absent.reader")}


@pytest.mark.parametrize("error_type", (SessionNotFoundError, CompositionStateNotFoundError, RunNotFoundError))
def test_absence_errors_do_not_inherit_value_error(error_type: type[Exception]) -> None:
    assert not issubclass(error_type, ValueError), error_type.__name__


def test_stored_read_handlers_do_not_catch_value_error() -> None:
    sites, unresolved = _inventory()
    unsafe, unexpected, stale = _gate_findings(sites, unresolved, _REVIEWED_UNRESOLVED)
    assert unsafe == []
    assert unexpected == set(), sorted(unexpected)
    assert stale == set(), sorted(stale)
