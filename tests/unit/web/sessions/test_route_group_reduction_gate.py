"""AST gates for exception-group presentation at the HTTP boundary."""

from __future__ import annotations

import ast
import builtins
import subprocess
import sys
from collections import Counter
from importlib.util import resolve_name
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, NamedTuple

import pytest
from fastapi import APIRouter, FastAPI
from fastapi import HTTPException as FastAPIHTTPException
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route, WebSocketRoute

from elspeth.contracts.secrets import FingerprintKeyMissingError, SecretDecryptionError
from elspeth.web.app import create_app
from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError
from elspeth.web.required_executor import RequiredGenerationUnavailable
from elspeth.web.sessions.http_group_reduction import CALL_PLACES, PUBLIC_REFUSALS
from tests.fixtures.operator_telemetry import owned_test_telemetry
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.child_environment import child_environment
from tests.helpers.tree_gate import iter_gate_files
from tests.unit.web.test_app import _settings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from elspeth.web.sessions.http_group_reduction import HttpGroupReductionCallPlace

_ROOT = Path(__file__).resolve().parents[4]
_SRC = _ROOT / "src"
_APP = "elspeth.web.app"
_SESSIONS = "elspeth.web.sessions.routes.sessions"
_EXECUTION = "elspeth.web.execution.routes"
_WORKER = "elspeth.web.sessions.composer_async_worker"
_REDUCTION = "elspeth.web.sessions.http_group_reduction"
_LEASE = "elspeth.web.coordination.lifecycle.SessionOperationLease"
_PROPOSALS = "elspeth.web.sessions.routes.composer.proposals"
_STATE = "elspeth.web.sessions.routes.composer.state"
_FORK = (_SESSIONS, "register_session_routes.fork_from_message")
_SEEDER = (_STATE, "seed_state_from_runtime_yaml")
_PROPOSAL_DRAIN = (_PROPOSALS, "_drain_proposal_lease_close")
_SEEDER_CALLERS = (
    (_STATE, "import_state_yaml"),
    ("elspeth.web.sessions.routes.workflow.library", "create_library_router.fork_entry"),
    ("elspeth.web.shareable_reviews.routes", "create_shareable_reviews_router.import_shared_pipeline"),
)
_CANCEL_GROUP = "Manual rejection preparation original cancellations"
_STATUS_KEY = (_REDUCTION, "_is_public_refusal")
_GROUP_EXEMPTIONS = {
    (_APP, "lifespan"): "Join the primary startup/shutdown failure with supervision or finalizer failures.",
    (_APP, "_run_startup_worker"): "Lifespan startup joins provisioning and supervision failures.",
    (_APP, "_service_lifespan"): "Service lifespan joins its primary and shutdown failures.",
    (_APP, "create_app"): "Factory cleanup retains construction and finalizer failures.",
    (_SESSIONS, "_close_fork_operation_leases"): (
        "Joins Tier-1 outcomes from both reverse closes for the integrity reduction. "
        "A separate kind-3 raise handles any non-integrity close group after the cleanup diagnostics."
    ),
}
_ORIGINAL_EXEMPTIONS = {
    (_PROPOSALS, "reject_composition_proposal"): "The cancellation-only raise enters proposal child custody and full lease close.",
}
_LEASE_ALLOWLIST = {
    (_WORKER, "ComposerAsyncWorker._run_started"): "Worker settlement and terminal verification keep complete groups.",
    (_WORKER, "ComposerAsyncWorker.reap_once"): "Worker reaping retains complete groups for lease and terminal custody.",
    (_WORKER, "ComposerAsyncWorker._settle_failure"): "Worker recovery retains complete groups for the new-fence settlement.",
    (_EXECUTION, "create_execution_router.evaluate_run_diagnostics"): "A7 persists diagnostic audit before the final kind-3 reduction.",
}
_STATUS_EXEMPTIONS = {
    _STATUS_KEY: "StarletteHTTPException preserves its status. The reducer classifies only 4xx statuses as public refusals.",
}
type _Key = tuple[str, str]


class _RouteCloseExemption(NamedTuple):
    count: int
    reason: str
    callers: tuple[_Key, ...] = ()


_ROUTE_CLOSE_EXEMPTIONS = {
    _SEEDER: _RouteCloseExemption(
        1,
        "The shared helper leaves presentation to its caller routes. Library fork and shared import archive first. "
        "Proven by test_seed_close_presents_integrity_leaf[seed-import-yaml], "
        "test_seed_close_presents_integrity_leaf[seed-library-fork], and "
        "test_seed_close_presents_integrity_leaf[seed-shared-import].",
        callers=_SEEDER_CALLERS,
    ),
    _PROPOSAL_DRAIN: _RouteCloseExemption(
        1,
        "_close_proposal_lease_before_commit records the close outcome on the primary failure. "
        "_close_proposal_lease_after_commit classifies cleanup after settlement. "
        "The proposal-family kind-1 CALL_PLACES cover reduction after custody in accept_composition_proposal, "
        "reject_composition_proposal and raise_required_proposal_failure. "
        "Proven by test_precommit_conflict_records_cleanup_failure_outside_http_exception_notes, "
        "test_committed_ordinary_reject_logs_cleanup_fault_without_masking_success, "
        "test_committed_ordinary_accept_logs_cleanup_fault_without_masking_success, "
        "test_committed_reject_propagates_cleanup_integrity_failure, and "
        "test_r4_accept_without_draft_hash_and_with_expired_lease.",
    ),
}
_FAULTS = (
    OperationalError,
    OSError,
    AsyncWorkerAdmissionTimeoutError,
    RequiredGenerationUnavailable,
    SecretDecryptionError,
    FingerprintKeyMissingError,
)
_HTTP_EXCEPTION_TYPES = (FastAPIHTTPException, StarletteHTTPException)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPE_BOUNDARIES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)
type _Scope = ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


class _LeaseSite(NamedTuple):
    key: _Key
    line: int
    form: str


@pytest.fixture(scope="module")
def app(tmp_path_factory: pytest.TempPathFactory) -> Iterator[FastAPI]:
    # Module scope runs before the per-test telemetry isolation, so this app owns
    # its own isolated installation (tests/fixtures/operator_telemetry.py).
    with pytest.MonkeyPatch.context() as monkeypatch, owned_test_telemetry(monkeypatch):
        application = create_app(
            _settings(tmp_path_factory.mktemp("group-gate"), composer_boot_probe_enabled=False),
            process_watchdog_factory=OwnedTestProcessWatchdog,
        )
        try:
            yield application
        finally:
            application.state.session_engine.dispose()


def _route_modules(app: FastAPI) -> set[str]:
    pending = list(app.routes)
    modules = set()
    while pending:
        route = pending.pop()
        if isinstance(route, Mount):
            pending.extend(route.routes)
        elif isinstance(route, Route | WebSocketRoute) and route.endpoint.__module__.startswith("elspeth."):
            modules.add(route.endpoint.__module__)
    return modules


def _source(module: str) -> ast.Module:
    path = _SRC.joinpath(*module.split("."))
    file = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
    return ast.parse(file.read_text(encoding="utf-8"), filename=str(file))


@pytest.fixture(scope="module")
def route_sources(app: FastAPI) -> dict[str, ast.Module]:
    return {module: _source(module) for module in sorted(_route_modules(app))}


def _scope_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Walk one lexical scope, yielding nested definitions without entering them."""
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _SCOPE_BOUNDARIES):
            pending.extend(ast.iter_child_nodes(node))


def _scopes(scope: _Scope, qualname: str = "") -> Iterator[tuple[str, _Scope]]:
    yield qualname, scope
    for node in _scope_nodes(scope):
        if isinstance(node, _SCOPE_BOUNDARIES):
            name = "<lambda>" if isinstance(node, ast.Lambda) else node.name
            nested = f"{qualname}.{name}" if qualname else name
            yield from _scopes(node, nested)


def _at(sources: dict[str, ast.Module], key: _Key) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    module, qualname = key
    if module in sources:
        matches = [node for name, node in _scopes(sources[module]) if name == qualname and isinstance(node, _FUNCTIONS)]
        if len(matches) == 1:
            return matches[0]
    return None


def _label(key: _Key) -> str:
    module, qualname = key
    return f"{module}:{qualname or '<module>'}"


def _stale(sources: dict[str, ast.Module], exemptions: dict[_Key, str]) -> list[str]:
    return [f"stale exemption {_label(key)}" for key in exemptions if _at(sources, key) is None]


def _imports(module: str, nodes: Iterable[ast.AST]) -> dict[str, str]:
    bindings = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for name in node.names:
                bindings[name.asname or name.name.split(".")[0]] = name.name if name.asname else name.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            origin = node.module or ""
            if node.level:
                package = module if _SRC.joinpath(*module.split(".")).is_dir() else module.rpartition(".")[0]
                origin = resolve_name("." * node.level + origin, package)
            for name in node.names:
                bindings[name.asname or name.name] = f"{origin}.{name.name}"
    return bindings


def _symbol(node: ast.AST | None, imports: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_symbol(node.value, imports)}.{node.attr}"
    return ""


def _group_build_failures(sources: dict[str, ast.Module], exemptions: dict[_Key, str] = _GROUP_EXEMPTIONS) -> list[str]:
    failures = _stale(sources, exemptions)
    kind3_places = {(place.module, place.qualname) for place in CALL_PLACES if place.kind == 3}
    failures.extend(
        f"clause-(i) exemption {_label(key)} is not a kind-3 call place" for key in exemptions if key[0] != _APP and key not in kind3_places
    )
    constructors = {"BaseExceptionGroup", "ExceptionGroup", "builtins.BaseExceptionGroup", "builtins.ExceptionGroup"}
    for module, tree in sources.items():
        imports = _imports(module, _scope_nodes(tree))
        for qualname, scope in _scopes(tree):
            key = module, qualname
            if key in exemptions:
                continue
            names = imports | _imports(module, _scope_nodes(scope))
            for node in _scope_nodes(scope):
                if isinstance(node, ast.Call) and _symbol(node.func, names) in constructors:
                    failures.append(f"direct exception-group construction in {_label(key)}")
    return failures


def _bound_values(nodes: Iterable[ast.AST], matches: Callable[[ast.expr, set[str]], bool], names: set[str] | None = None) -> set[str]:
    """Propagate locally assigned values through direct aliases and branches."""
    bindings = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, ast.NamedExpr) or (isinstance(node, ast.AnnAssign) and node.value is not None):
            bindings.append((node.target, node.value))
        elif isinstance(node, ast.For | ast.AsyncFor) and isinstance(node.iter, ast.Tuple | ast.List):
            bindings.extend((node.target, element) for element in node.iter.elts)
    known = set() if names is None else set(names)
    while True:
        expanded = known | {ast.unparse(target) for target, value in bindings if matches(value, known)}
        if expanded == known:
            return known
        known = expanded


def _original(value: ast.expr, names: set[str], imports: dict[str, str]) -> bool:
    if isinstance(value, ast.Call):
        if _symbol(value.func, imports).rsplit(".", 1)[-1] == "original_outcome_group":
            return True
        if isinstance(value.func, ast.Attribute) and value.func.attr == "with_traceback":
            return _original(value.func.value, names, imports)
    if isinstance(value, ast.IfExp):
        return _original(value.body, names, imports) or _original(value.orelse, names, imports)
    return isinstance(value, ast.Name | ast.Attribute) and ast.unparse(value) in names


def _original_raise_failures(sources: dict[str, ast.Module]) -> list[str]:
    failures = _stale(sources, _ORIGINAL_EXEMPTIONS)
    for module, tree in sources.items():
        imports = _imports(module, _scope_nodes(tree))
        for qualname, scope in _scopes(tree):
            key = module, qualname
            nodes = list(_scope_nodes(scope))
            names = imports | _imports(module, nodes)

            def matches(value: ast.expr, bound: set[str], names: dict[str, str] = names) -> bool:
                return _original(value, bound, names)

            raw_groups = _bound_values(nodes, matches)
            for node in nodes:
                if not isinstance(node, ast.Raise) or node.exc is None or not matches(node.exc, raw_groups):
                    continue
                if (
                    key in _ORIGINAL_EXEMPTIONS
                    and isinstance(node.exc, ast.Call)
                    and node.exc.args
                    and isinstance(node.exc.args[0], ast.Constant)
                    and node.exc.args[0].value == _CANCEL_GROUP
                ):
                    continue  # This particular raise enters the custody block.
                failures.append(f"unreduced original_outcome_group raise in {_label(key)}")
    return failures


def _lease_annotation(annotation: ast.expr | None, imports: dict[str, str]) -> bool:
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        annotation = ast.parse(annotation.value, mode="eval").body
    return annotation is not None and any(_symbol(node, imports) == _LEASE for node in ast.walk(annotation))


def _lease_value(value: ast.expr, names: set[str], imports: dict[str, str]) -> bool:
    if isinstance(value, ast.Await):
        return _lease_value(value.value, names, imports)
    if isinstance(value, ast.IfExp):
        return _lease_value(value.body, names, imports) or _lease_value(value.orelse, names, imports)
    if isinstance(value, ast.Call):
        constructor = _symbol(value.func, imports)
        return constructor == _LEASE or constructor in {
            f"{_LEASE}.acquire",
            f"{_LEASE}.adopt",
            f"{_LEASE}.adopt_fork_child",
        }
    return isinstance(value, ast.Name | ast.Attribute) and ast.unparse(value) in names


def _lease_sites(module: str, tree: ast.Module, *, bare_only: bool = False) -> Iterator[_LeaseSite]:
    """Find lease contexts and `.close()` calls on recognized lease values within each lexical scope.

    Close calls count regardless of their surrounding expression, including task scheduling.
    Receiver recognition comes from annotations, known constructors and local bindings.
    """
    imports = _imports(module, _scope_nodes(tree))
    for qualname, scope in _scopes(tree):
        nodes = list(_scope_nodes(scope))
        contexts = [item for node in nodes if isinstance(node, ast.AsyncWith) for item in node.items]
        closes = []
        if not bare_only:
            closes = [
                node.func
                for node in nodes
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "close"
            ]
        if not (contexts or closes):
            continue
        names = imports | _imports(module, nodes)
        annotated = {node.arg for node in nodes if isinstance(node, ast.arg) and _lease_annotation(node.annotation, names)}
        annotated.update(
            ast.unparse(node.target) for node in nodes if isinstance(node, ast.AnnAssign) and _lease_annotation(node.annotation, names)
        )

        def matches(value: ast.expr, bound: set[str], names: dict[str, str] = names) -> bool:
            return _lease_value(value, bound, names)

        def wraps(value: ast.expr, bound: set[str], names: dict[str, str] = names) -> bool:
            if not isinstance(value, ast.Call) or _symbol(value.func, names) != f"{_REDUCTION}.route_session_operation":
                return False
            lease = value.args[0] if value.args else next((keyword.value for keyword in value.keywords if keyword.arg == "lease"), None)
            return lease is not None and matches(lease, bound)

        bound = _bound_values(nodes, matches, annotated)
        wrapped = _bound_values(nodes, lambda value, aliases, leases=bound: wraps(value, leases) or ast.unparse(value) in aliases)
        key = module, qualname
        for item in contexts:
            context = item.context_expr
            if matches(context, bound):
                yield _LeaseSite(key, context.lineno, "bare async with")
            elif not bare_only and (wraps(context, bound) or ast.unparse(context) in wrapped):
                yield _LeaseSite(key, context.lineno, "wrapped async with")
            else:
                continue
            if item.optional_vars is not None:
                annotated.add(ast.unparse(item.optional_vars))
        if closes:
            bound = _bound_values(nodes, matches, bound | annotated)
            for close in closes:
                if matches(close.value, bound):
                    yield _LeaseSite(key, close.lineno, "explicit close")


def _tree_sources() -> Iterator[tuple[str, ast.Module]]:
    for path in iter_gate_files(_SRC / "elspeth"):
        module = ".".join(path.relative_to(_SRC).with_suffix("").parts).removesuffix(".__init__")
        yield module, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _bare_lease_failures(sources: Iterable[tuple[str, ast.Module]]) -> list[str]:
    failures = []
    allowance_sources = {}
    allowance_modules = {module for module, _ in _LEASE_ALLOWLIST}
    for module, tree in sources:
        if module in allowance_modules:
            allowance_sources[module] = tree
        if any(isinstance(node, ast.AsyncWith) for node in ast.walk(tree)):
            for site in _lease_sites(module, tree, bare_only=True):
                if site.key not in _LEASE_ALLOWLIST:
                    failures.append(f"bare SessionOperationLease async with in {_label(site.key)}")
    return [*failures, *_stale(allowance_sources, _LEASE_ALLOWLIST)]


def _kind3_failures(sources: dict[str, ast.Module], places: tuple[HttpGroupReductionCallPlace, ...] = CALL_PLACES) -> list[str]:
    required = Counter((place.module, place.qualname) for place in places if place.kind == 3)
    failures = []
    for key, expected in required.items():
        if key == _FORK:
            # The fork has separate raises for reservation and both settled closes.
            expected += 1
        node = _at(sources, key)
        if node is None:
            failures.append(f"unresolved kind-3 call place {_label(key)}")
            continue
        names = _imports(key[0], _scope_nodes(sources[key[0]])) | _imports(key[0], _scope_nodes(node))
        actual = sum(
            isinstance(raised, ast.Raise)
            and isinstance(raised.exc, ast.Call)
            and _symbol(raised.exc.func, names) == f"{_REDUCTION}.reduce_for_http"
            for raised in _scope_nodes(node)
        )
        if actual < expected:
            failures.append(f"missing kind-3 raise reduce_for_http in {_label(key)} (found {actual}, expected {expected})")
    return failures


def _route_lease_failures(
    sources: dict[str, ast.Module],
    places: tuple[HttpGroupReductionCallPlace, ...] = CALL_PLACES,
) -> list[str]:
    failures = _kind3_failures(sources, places)
    available = Counter(((place.module, place.qualname), place.kind) for place in places)
    # Both explicit fork success closes feed one reduction under the fork's
    # kind-3 entry. Keep their accounting separate from other lease sites.
    fork_success_closes = 2 * available.pop((_FORK, 3), 0)
    close_exemptions = Counter({key: exemption.count for key, exemption in _ROUTE_CLOSE_EXEMPTIONS.items()})
    failures.extend(
        f"explicit close exemption {_label(helper)} requires one kind-3 call place in {_label(caller)}"
        for helper, exemption in _ROUTE_CLOSE_EXEMPTIONS.items()
        for caller in exemption.callers
        if available[(caller, 3)] != 1
    )
    for module, tree in sources.items():
        for site in _lease_sites(module, tree):
            if site.form == "explicit close" and close_exemptions[site.key]:
                close_exemptions[site.key] -= 1
                continue
            if site.form == "explicit close" and site.key == _FORK and fork_success_closes:
                fork_success_closes -= 1
                continue
            kind = 2 if site.form == "wrapped async with" else 3
            entry = (site.key, kind)
            if available[entry]:
                available[entry] -= 1
            else:
                failures.append(f"unlisted {site.form} in {_label(site.key)}:{site.line} (requires kind {kind})")
    failures.extend(f"stale explicit close exemption {_label(key)} ({count} unused)" for key, count in close_exemptions.items() if count)
    return failures


def _object(node: ast.expr, imports: dict[str, str]) -> object:
    symbol = _symbol(node, imports)
    module, dot, name = symbol.rpartition(".")
    if not dot:
        return vars(builtins).get(symbol)
    owner = sys.modules.get(module)
    return vars(owner).get(name) if owner is not None else None


def _is_4xx(call: ast.Call) -> bool:
    status = next((keyword.value for keyword in call.keywords if keyword.arg == "status_code"), None)
    if status is None and call.args:
        status = call.args[0]
    return isinstance(status, ast.Constant) and type(status.value) is int and 400 <= status.value <= 499


def _route_refusals(sources: dict[str, ast.Module]) -> set[object]:
    refusals = set()
    for module, tree in sources.items():
        imports = _imports(module, _scope_nodes(tree))
        for _, scope in _scopes(tree):
            nodes = list(_scope_nodes(scope))
            names = imports | _imports(module, nodes)
            for arm in nodes:
                if not isinstance(arm, ast.ExceptHandler) or arm.type is None:
                    continue
                if any(
                    isinstance(node, ast.Raise)
                    and isinstance(node.exc, ast.Call)
                    and _object(node.exc.func, names) in _HTTP_EXCEPTION_TYPES
                    and _is_4xx(node.exc)
                    for node in _scope_nodes(arm)
                ):
                    caught = arm.type.elts if isinstance(arm.type, ast.Tuple) else [arm.type]
                    refusals.update(_object(exception, names) for exception in caught)
    return refusals


def _handler_key(handler: Callable[..., object]) -> _Key:
    return handler.__module__, handler.__qualname__.replace(".<locals>.", ".")


def _app_handler_is_4xx(app: FastAPI, refusal: type[BaseException], sources: dict[str, ast.Module]) -> bool:
    # Starlette serves an exception with the first handler along type(exc).__mro__;
    # ``refusal`` is already that type, so walk its own MRO the same way.
    handler = next((app.exception_handlers[cls] for cls in refusal.__mro__ if cls in app.exception_handlers), None)
    if handler is None:
        return False
    module, qualname = key = _handler_key(handler)
    if module not in sources:
        sources = sources | {module: _source(module)}
    node = _at(sources, key)
    if node is None:
        return False
    imports = _imports(module, _scope_nodes(sources[module])) | _imports(module, _scope_nodes(node))
    http_module, http_qualname = _handler_key(app.exception_handlers[StarletteHTTPException])
    sibling_renderer = http_module == module and http_qualname.rpartition(".")[0] == qualname.rpartition(".")[0]

    def renders_4xx(value: ast.expr | None) -> bool:
        if isinstance(value, ast.Await):
            value = value.value
        if not isinstance(value, ast.Call):
            return False
        if _object(value.func, imports) is JSONResponse:
            return _is_4xx(value)
        if sibling_renderer and isinstance(value.func, ast.Name) and value.func.id == http_qualname.rpartition(".")[2]:
            return (
                len(value.args) == 2
                and isinstance(exception := value.args[1], ast.Call)
                and _object(exception.func, imports) in _HTTP_EXCEPTION_TYPES
                and _is_4xx(exception)
            )
        return False

    responses = [returned.value for returned in _scope_nodes(node) if isinstance(returned, ast.Return)]
    return bool(responses) and all(renders_4xx(response) for response in responses)


def _tuple_failures(app: FastAPI, sources: dict[str, ast.Module], members: tuple[type[BaseException], ...]) -> list[str]:
    failures = _stale({_REDUCTION: _source(_REDUCTION)}, _STATUS_EXEMPTIONS)
    local_refusals = _route_refusals(sources)
    for member in members:
        if member in _FAULTS:
            failures.append(f"fault class {member.__name__} in PUBLIC_REFUSALS")
        elif member is not StarletteHTTPException and member not in local_refusals and not _app_handler_is_4xx(app, member, sources):
            failures.append(f"PUBLIC_REFUSALS member {member.__name__} has no 4xx app handler or route arm")
    return failures


def test_no_direct_route_group_builds(route_sources: dict[str, ast.Module]) -> None:
    assert _group_build_failures(route_sources) == []


def test_original_outcome_group_raises_are_reduced(route_sources: dict[str, ast.Module]) -> None:
    assert _original_raise_failures(route_sources) == []


def test_bare_session_operation_leases_are_allowlisted() -> None:
    assert _bare_lease_failures(_tree_sources()) == []


def test_route_lease_sites_have_call_places_and_kind3_raises(route_sources: dict[str, ast.Module]) -> None:
    assert _route_lease_failures(route_sources) == []


def test_public_refusal_tuple_members_have_http_evidence(app: FastAPI, route_sources: dict[str, ast.Module]) -> None:
    assert _tuple_failures(app, route_sources, PUBLIC_REFUSALS) == []


def test_call_place_resolves_and_test_node_collects(route_sources: dict[str, ast.Module]) -> None:
    sources = route_sources | {module: _source(module) for module in {place.module for place in CALL_PLACES} - route_sources.keys()}
    for place in CALL_PLACES:
        key = place.module, place.qualname
        assert _at(sources, key) is not None, f"unresolved call place {_label(key)}"
    assert _at(sources, (_SESSIONS, "register_session_routes.nonexistent")) is None

    targets = sorted({place.test for place in CALL_PLACES})
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", "-p", "no:cacheprovider", "-p", "no:dotenv", *targets],
        cwd=_ROOT,
        env=child_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    collected = set(result.stdout.splitlines())
    base_ids = {node.partition("[")[0] for node in collected}
    for target in targets:
        assert target in (collected if "[" in target else base_ids), f"missing collected test node {target}"


def test_direct_group_control_derives_a_new_mounted_route_module(route_sources: dict[str, ast.Module]) -> None:
    assert _SESSIONS in route_sources
    assert _WORKER not in route_sources
    module = "elspeth.web.planted_group_gate_route"

    async def planted() -> None:
        return None

    planted.__module__ = module
    router = APIRouter()
    router.add_api_route("/planted", planted)
    application = FastAPI()
    application.include_router(router)
    derived = _route_modules(application)
    assert derived == {module}
    source = ast.parse("async def planted():\n    raise ExceptionGroup('planted', [ValueError()])\n")
    before = _group_build_failures(route_sources)
    after = _group_build_failures(route_sources | dict.fromkeys(derived, source))
    assert after == [*before, f"direct exception-group construction in {module}:planted"]


def test_fork_group_exemption_does_not_cover_sibling(route_sources: dict[str, ast.Module]) -> None:
    tree = _source(_SESSIONS)
    tree.body.extend(
        ast.parse(
            dedent("""
            def _planted_fork_sibling(errors):
                return BaseExceptionGroup("Fork lease cleanup integrity failures", errors)
            """)
        ).body
    )
    assert _group_build_failures(route_sources | {_SESSIONS: tree}) == [
        f"direct exception-group construction in {_SESSIONS}:_planted_fork_sibling"
    ]


@pytest.mark.parametrize("assignment", [False, True], ids=["direct", "assigned"])
def test_original_outcome_group_raise_control(route_sources: dict[str, ast.Module], assignment: bool) -> None:
    body = (
        "failure = original_outcome_group('planted', ValueError())\n    raise failure"
        if assignment
        else ("raise original_outcome_group('planted', ValueError())")
    )
    source = ast.parse(f"async def planted():\n    {body}\n")
    source.body.extend(route_sources[_PROPOSALS].body)
    assert _original_raise_failures(route_sources | {_PROPOSALS: source}) == [
        f"unreduced original_outcome_group raise in {_PROPOSALS}:planted"
    ]


def test_bare_lease_control(route_sources: dict[str, ast.Module]) -> None:
    source = ast.parse(
        dedent("""
        from elspeth.web.coordination.lifecycle import SessionOperationLease

        async def planted():
            async with await SessionOperationLease.acquire():
                pass
        """)
    )
    source.body.extend(route_sources[_SESSIONS].body)
    sources = {
        module: source if module == _SESSIONS else _source(module) for module in {_SESSIONS, *(module for module, _ in _LEASE_ALLOWLIST)}
    }
    assert _bare_lease_failures(sources.items()) == [f"bare SessionOperationLease async with in {_SESSIONS}:planted"]


@pytest.mark.parametrize(
    ("module", "qualname", "argument", "remaining", "expected"),
    [
        pytest.param(_EXECUTION, "create_execution_router.evaluate_run_diagnostics", "unwind_error", 0, 1, id="diagnostics"),
        pytest.param(_SESSIONS, "_close_fork_operation_leases", "integrity_error", 1, 2, id="fork-cleanup-integrity"),
        pytest.param(_SESSIONS, "_close_fork_operation_leases", "close_group", 1, 2, id="fork-cleanup-diagnostic"),
        pytest.param(*_FORK, "close_error", 1, 2, id="fork-settled-close"),
    ],
)
def test_kind3_raise_control(
    route_sources: dict[str, ast.Module], module: str, qualname: str, argument: str, remaining: int, expected: int
) -> None:
    key = module, qualname
    tree = _source(module)
    node = _at({module: tree}, key)
    assert node is not None
    (raised,) = (
        candidate
        for candidate in _scope_nodes(node)
        if isinstance(candidate, ast.Raise)
        and isinstance(candidate.exc, ast.Call)
        and isinstance(candidate.exc.func, ast.Name)
        and candidate.exc.func.id == "reduce_for_http"
        and ast.unparse(candidate.exc.args[0]) == argument
    )
    raised.exc = raised.exc.args[0]
    assert _kind3_failures(route_sources | {module: tree}) == [
        f"missing kind-3 raise reduce_for_http in {_label(key)} (found {remaining}, expected {expected})"
    ]


def test_lease_discovery_finds_real_close_and_ignores_nonlease_close(route_sources: dict[str, ast.Module]) -> None:
    sites = list(_lease_sites(_EXECUTION, route_sources[_EXECUTION]))
    assert [(site.key[1], site.form) for site in sites if site.form == "explicit close"] == [
        ("create_execution_router.validate_session_pipeline", "explicit close")
    ]
    endpoint = _at(route_sources, (_EXECUTION, "create_execution_router.websocket_run_progress"))
    assert endpoint is not None
    assert any(
        isinstance(node, ast.Await) and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == "websocket.close"
        for node in _scope_nodes(endpoint)
    )
    assert any(
        site.key == (_SESSIONS, "_close_fork_operation_leases") and site.form == "explicit close"
        for site in _lease_sites(_SESSIONS, route_sources[_SESSIONS])
    )


def test_unlisted_explicit_close_control(route_sources: dict[str, ast.Module]) -> None:
    tree = _source(_EXECUTION)
    tree.body.extend(
        ast.parse(
            dedent("""\
            async def planted(lease: SessionOperationLease):
                alias = lease
                await alias.close()
            """)
        ).body
    )
    assert _route_lease_failures(route_sources | {_EXECUTION: tree}) == [
        f"unlisted explicit close in {_EXECUTION}:planted:3 (requires kind 3)"
    ]


@pytest.mark.parametrize("scheduler", ["ensure_future", "create_task"])
def test_unlisted_scheduled_close_control(route_sources: dict[str, ast.Module], scheduler: str) -> None:
    tree = _source(_EXECUTION)
    tree.body.extend(
        ast.parse(
            dedent(f"""\
            async def planted(lease: SessionOperationLease):
                asyncio.{scheduler}(lease.close())
            """)
        ).body
    )
    assert _route_lease_failures(route_sources | {_EXECUTION: tree}) == [
        f"unlisted explicit close in {_EXECUTION}:planted:2 (requires kind 3)"
    ]


def test_proposal_drain_requires_close_exemption(route_sources: dict[str, ast.Module], monkeypatch: pytest.MonkeyPatch) -> None:
    (site,) = (site for site in _lease_sites(_PROPOSALS, route_sources[_PROPOSALS]) if site.key == _PROPOSAL_DRAIN)
    assert site.form == "explicit close"
    monkeypatch.delitem(_ROUTE_CLOSE_EXEMPTIONS, _PROPOSAL_DRAIN)
    assert _route_lease_failures(route_sources) == [f"unlisted explicit close in {_label(_PROPOSAL_DRAIN)}:{site.line} (requires kind 3)"]


def test_deleting_close_entry_and_reducer_control(route_sources: dict[str, ast.Module]) -> None:
    key = _EXECUTION, "create_execution_router.validate_session_pipeline"
    tree = _source(_EXECUTION)
    node = _at({_EXECUTION: tree}, key)
    assert node is not None
    (raised,) = (
        candidate
        for candidate in _scope_nodes(node)
        if isinstance(candidate, ast.Raise) and isinstance(candidate.exc, ast.Call) and ast.unparse(candidate.exc.func) == "reduce_for_http"
    )
    raised.exc = raised.exc.args[0]
    places = tuple(place for place in CALL_PLACES if (place.module, place.qualname) != key)
    assert len(places) == len(CALL_PLACES) - 1
    (site,) = (site for site in _lease_sites(_EXECUTION, tree) if site.key == key)
    assert _route_lease_failures(route_sources | {_EXECUTION: tree}, places) == [
        f"unlisted explicit close in {_label(key)}:{site.line} (requires kind 3)"
    ]


def test_fork_success_closes_require_shared_kind3_entry(route_sources: dict[str, ast.Module]) -> None:
    sites = [site for site in _lease_sites(_SESSIONS, route_sources[_SESSIONS]) if site.key == _FORK]
    assert [site.form for site in sites] == ["explicit close", "explicit close"]
    places = tuple(place for place in CALL_PLACES if (place.module, place.qualname) != _FORK)
    assert len(places) == len(CALL_PLACES) - 1
    assert _route_lease_failures(route_sources, places) == [
        f"unlisted explicit close in {_label(_FORK)}:{site.line} (requires kind 3)" for site in sites
    ]


@pytest.mark.parametrize("caller", _SEEDER_CALLERS, ids=["seed-import-yaml", "seed-library-fork", "seed-shared-import"])
def test_seeder_close_exemption_requires_caller_call_place(route_sources: dict[str, ast.Module], caller: _Key) -> None:
    places = tuple(place for place in CALL_PLACES if (place.module, place.qualname) != caller)
    assert len(places) == len(CALL_PLACES) - 1
    assert _route_lease_failures(route_sources, places) == [
        f"explicit close exemption {_label(_SEEDER)} requires one kind-3 call place in {_label(caller)}"
    ]


def test_public_refusal_fault_control(app: FastAPI, route_sources: dict[str, ast.Module]) -> None:
    assert _tuple_failures(app, route_sources, (*PUBLIC_REFUSALS, OSError)) == ["fault class OSError in PUBLIC_REFUSALS"]


def test_stale_exemption_control(route_sources: dict[str, ast.Module]) -> None:
    key = _APP, "nonexistent"
    before = _group_build_failures(route_sources)
    after = _group_build_failures(route_sources, _GROUP_EXEMPTIONS | {key: "Planted stale exemption."})
    assert after == [f"stale exemption {_label(key)}", *before]


def test_non_app_group_exemption_requires_kind3_call_place(route_sources: dict[str, ast.Module]) -> None:
    key = _SESSIONS, "register_session_routes.update_session"
    assert _at(route_sources, key) is not None
    assert _group_build_failures(route_sources, _GROUP_EXEMPTIONS | {key: "Planted kind-2 exemption."}) == [
        f"clause-(i) exemption {_label(key)} is not a kind-3 call place"
    ]

    app_exemptions = {key: reason for key, reason in _GROUP_EXEMPTIONS.items() if key[0] == _APP}
    assert _group_build_failures({_APP: route_sources[_APP]}, app_exemptions) == []
