"""Reviewed outlines refuse a changed guard, write or exit after its digest is accepted.

Each case changes one method, gives every digest that binds the method the
value of the changed body, and expects the named outline to refuse it.

An outline is a reading aid beside the digest, not a proof of the method. It
does not follow values, so an operand rebound in an elided run and an unlisted
call placed there are left to the review that a changed digest asks for.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.helpers import web_reserve_compose_proposal_transfers as compose
from tests.helpers import web_reserve_proposal_child_transfers as child
from tests.helpers import web_reserve_route_helper as route
from tests.helpers import web_reserve_terminal_sql_transfers as terminal
from tests.helpers import web_reserve_worker_caller as worker_caller
from tests.helpers import web_reserve_worker_six as worker_six
from tests.helpers import web_worker_whole_scope_origin as worker_origin
from tests.helpers.web_reserve_reviewed_order import reviewed_order_failure
from tests.helpers.web_reserve_reviewed_outlines import OUTLINES, reviewed_outline_failures
from tests.unit.architecture import test_web_landscape_mutation_fencing as fencing

ROOT = Path(__file__).resolve().parents[3]
PATHS = tuple(
    sorted(
        {
            worker_caller.APP,
            worker_caller.WORKER,
            *compose._METHOD_PATHS,
            route.HELPERS,
            terminal.SERVICE,
            terminal.REQUIRED,
            terminal.WORKERS,
            terminal.AUTHORITY,
        }
    )
)
CHECKS: tuple[Callable[..., tuple[list[str], object]], ...] = (
    compose.compose_proposal_local_transfers,
    child.proposal_child_local_contracts,
    route.route_helper_local_contracts,
    terminal.terminal_sql_local_contracts,
    worker_caller.worker_caller_local_contracts,
    worker_six.worker_six_local_contracts,
    worker_origin.worker_whole_scope_origin_local_contracts,
)
WORKER_CLASS = "ComposerAsyncWorker."
RECOVERY_WRITE = "session_operation_context=session_operation_context, required_work=partial_sql"

MUTATIONS: tuple[tuple[str, str, str, str], ...] = (
    # terminal SQL
    (
        terminal.SERVICE,
        "SessionServiceImpl._run_composer_terminal_sql",
        "scope.durable_operation_id != running.claim.operation_id",
        "False",
    ),
    (terminal.SERVICE, "SessionServiceImpl._run_composer_terminal_sql", "scope.claim_attempt != running.claim.attempt", "False"),
    (terminal.SERVICE, "SessionServiceImpl._run_composer_terminal_sql", " or (scope.proposal_id is not None)", ""),
    (
        terminal.SERVICE,
        "SessionServiceImpl._run_composer_terminal_sql",
        "attempt == 0 and cancelled is None",
        "attempt <= 1 and cancelled is None",
    ),
    (
        terminal.SERVICE,
        "SessionServiceImpl._run_composer_terminal_sql",
        "run_required_sql_in_worker(ticket, witnessed_sql) if ticket is not None else self._run_composer_sql(witnessed_sql)",
        "self._run_composer_sql(witnessed_sql) if ticket is not None else run_required_sql_in_worker(ticket, witnessed_sql)",
    ),
    (terminal.SERVICE, "SessionServiceImpl._run_composer_terminal_sql", "raise cancelled from original_failure", "pass"),
    (
        terminal.SERVICE,
        "SessionServiceImpl.fail_composer_async_operation",
        "required_work.validate_terminal_failure_work(projection_ticket=failure_projection_work)",
        "pass",
    ),
    (terminal.SERVICE, "SessionServiceImpl.fail_composer_async_operation", " or scope.claim_attempt != running.claim.attempt", ""),
    (
        terminal.SERVICE,
        "SessionServiceImpl.fail_composer_async_operation",
        "if attempted_failure is None:\n            raise\n",
        "if True:\n            raise\n",
    ),
    (
        terminal.SERVICE,
        "SessionServiceImpl.complete_composer_async_operation",
        "if attempted_response is not None and (not _can_retry(current_job, now)):",
        "if False:",
    ),
    (
        terminal.SERVICE,
        "SessionServiceImpl.complete_composer_async_operation",
        "if omitted_count and settled.status == 'completed':",
        "if omitted_count:",
    ),
    # route recovery handlers
    *(
        mutation
        for handler in route.HANDLERS
        for mutation in (
            (route.HELPERS, handler, "if required_work is None:", "if True:"),
            (route.HELPERS, handler, "required_audit=required_audit, required_work=required_work", "required_audit=required_audit"),
            (route.HELPERS, handler, RECOVERY_WRITE, "session_operation_context=foreign, required_work=partial_sql"),
        )
    ),
    # composer turn
    (compose.TURN, "_run_composer_turn", "lease.bind_required_work(required_work)", "pass"),
    (compose.TURN, "_run_composer_turn", "if lease.context != running.session_operation_context:", "if False:"),
    (compose.TURN, "run_composer_turn", "lease.bind_required_work(required_work)", "pass"),
    (compose.TURN, "run_composer_turn", "if type(required_work) is not RequiredWorkCoordinator:", "if False:"),
    # worker
    (worker_six.WORKER, WORKER_CLASS + "_run_started", "if type(lease) is not SessionOperationLease:", "if False:"),
    (worker_six.WORKER, WORKER_CLASS + "_run_started_under_lease", "if coordinator is None:", "if False:"),
    (worker_six.WORKER, WORKER_CLASS + "_settle_failure", "required_work=coordinator, failure_projection_work=failure_projection, ", ""),
    (
        worker_six.WORKER,
        WORKER_CLASS + "_settle_failure",
        "operation_kind=SessionOperationKind.COMPOSE",
        "operation_kind=SessionOperationKind.EXECUTION",
    ),
    (worker_six.WORKER, WORKER_CLASS + "_settle_failure", "if not adoption_failed:", "if False:"),
    (worker_six.WORKER, WORKER_CLASS + "_recover_failed_adoption", "self._retain_recovery_cancellations(cancellations, escaping)", "pass"),
    (
        worker_six.WORKER,
        WORKER_CLASS + "_reconcile_failed_adoption",
        "if recovery.context.fence.operation_epoch <= running.session_operation_context.fence.operation_epoch:",
        "if False:",
    ),
    (worker_six.WORKER, WORKER_CLASS + "_reconcile_failed_adoption", "recovery.bind_required_work(recovered_work)", "pass"),
    (worker_six.WORKER, WORKER_CLASS + "_reserve_failed_terminal_projection", "if len(existing) > 1:", "if False:"),
    (worker_six.WORKER, WORKER_CLASS + "_job", "required_work=coordinator, ", ""),
    # proposal acceptance
    (compose.PROPOSALS, "accept_composition_proposal", "if not is_proposal_eligible_tool(proposal.tool_name):", "if False:"),
    (compose.PROPOSALS, "accept_composition_proposal", "'error_type': 'proposal_argument_invalid'", "'error_type': 'proposal_no_change'"),
    (compose.PROPOSALS, "accept_composition_proposal", "if control_refusal is not None:", "if False:"),
    (compose.PROPOSALS, "accept_composition_proposal", "if not qualification.eligible:", "if False:"),
    (compose.PROPOSALS, "accept_composition_proposal", "validate_arguments=True", "validate_arguments=False"),
    (compose.PROPOSALS, "accept_composition_proposal", "expected=proposal_authority.admission", "expected=None"),
    (
        compose.PROPOSALS,
        "accept_composition_proposal",
        "prepared_interpretations=prepared_interpretations",
        "prepared_interpretations=None",
    ),
    # proposal settlement
    (child.SETTLEMENT, child.INTERNAL, "'REQUIRED_CONTROLS_CHANGED': 'policy_changed'", "'REQUIRED_CONTROLS_CHANGED': 'no_change'"),
    (child.SETTLEMENT, child.INTERNAL, "if draft_hash != authority.proposal.draft_hash:", "if False:"),
    (child.SETTLEMENT, child.INTERNAL, "binding=rejection_binding", "binding=required_binding"),
    (child.SETTLEMENT, child.INTERNAL, "status_code=504", "status_code=422"),
    (child.SETTLEMENT, child.INTERNAL, "publication_projection.complete_unused(handoff.publication_projection_unused)", "pass"),
    (child.SETTLEMENT, child.WRAPPER, "required_work.complete_proposal_child(child, producer, retained)", "pass"),
    (child.REQUIRED, "RequiredWorkCoordinator.for_proposal", "if existing.authority != authority:", "if False:"),
    (child.REQUIRED, "RequiredWorkCoordinator.begin_proposal_child", "if child in self._child_registrations.values():", "if False:"),
    # application factory
    (worker_origin.APP, "_create_app", "admit_local_stores(settings)", "pass"),
)


def _units() -> tuple[fencing.SourceUnit, ...]:
    return tuple(fencing._parse_source(path, (ROOT / path).read_text()) for path in PATHS)


def _failures(units: tuple[fencing.SourceUnit, ...]) -> list[str]:
    return [failure for check in CHECKS for failure in check(units)[0]]


def _accept_digest(monkeypatch: pytest.MonkeyPatch, units: tuple[fencing.SourceUnit, ...], path: str, method: str) -> None:
    """Give every digest that binds ``method`` the value of its present body."""
    node = fencing._reserve_node_at(next(unit for unit in units if unit.path == path), method)
    name = method.rsplit(".", 1)[-1]
    if compose._METHOD_PATHS.get(path) == method:
        monkeypatch.setitem(compose._REVIEWED_METHOD_SHAPES, path, compose._method_shape(compose._strip_inert_annotations(node, path)))
    for pins, key, grammar in (
        (child.GRAMMARS, name, child.grammar),
        (child.PRODUCER_GRAMMARS, name, child.grammar),
        (route.GRAMMARS, name, route.grammar),
        (terminal.GRAMMARS, name, terminal.grammar),
        (worker_caller.REVIEWED_GRAMMARS, method, worker_caller.grammar),
        (worker_six.GRAMMARS, name, worker_six.grammar),
        (worker_origin.GRAMMARS, method, worker_origin.grammar),
    ):
        if key not in pins:
            continue
        if pins is worker_caller.REVIEWED_GRAMMARS and path == worker_caller.APP:
            installed = worker_caller.direct_call_statement(node.body, ("app", "state", "composer_async_worker"), ("ComposerAsyncWorker",))
            monkeypatch.setitem(pins, key, grammar(node, prefix=node.body[: node.body.index(installed) + 1]))
        else:
            monkeypatch.setitem(pins, key, grammar(node))


def test_live_methods_match_their_reviewed_outlines() -> None:
    assert _failures(_units()) == []
    assert {method.rsplit(".", 1)[-1] for _path, method, _old, _new in MUTATIONS} == set(OUTLINES)


@pytest.mark.parametrize(
    ("path", "method", "old", "new"), MUTATIONS, ids=[f"{row[1].rsplit('.', 1)[-1]}-{index}" for index, row in enumerate(MUTATIONS)]
)
def test_outline_refuses_a_changed_method_whose_digest_was_accepted(
    path: str, method: str, old: str, new: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = _failures_with_accepted_digest(path, method, old, new, monkeypatch)
    name = method.rsplit(".", 1)[-1]
    assert any(f": {name} departs from its reviewed order at: " in failure for failure in failures), failures


SETTLED_ARM = "if committed_state_id is None:\n"


@pytest.mark.parametrize(
    ("path", "method", "old", "new", "expected"),
    (
        (
            compose.TURN,
            "_run_composer_turn",
            "if compose_base_state_id != request.state_id:",
            "if False:",
            "has a changed refusal: compose_base_state_id != request.state_id",
        ),
        (
            child.SETTLEMENT,
            child.INTERNAL,
            SETTLED_ARM,
            SETTLED_ARM + " " * 12 + "write = _persist_tool_invocations\n" + " " * 12 + "write(None)\n",
            "has an unreviewed call: _persist_tool_invocations",
        ),
    ),
    ids=("elided-refusal", "aliased-write"),
)
def test_outline_refuses_a_change_in_an_elided_arm_whose_digest_was_accepted(
    path: str, method: str, old: str, new: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = _failures_with_accepted_digest(path, method, old, new, monkeypatch)
    assert any(f": {method.rsplit('.', 1)[-1]} {expected}" in failure for failure in failures), failures


def _failures_with_accepted_digest(path: str, method: str, old: str, new: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    units = _units()
    node = fencing._reserve_node_at(next(unit for unit in units if unit.path == path), method)
    source = ast.unparse(node)
    assert old in source
    changed = _function(source.replace(old, new))
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and isinstance(changed, type(node))
    node.body = changed.body
    _accept_digest(monkeypatch, units, path, method)
    return _failures(units)


METHODS = tuple(sorted({(path, method) for path, method, _old, _new in MUTATIONS}))


@pytest.mark.parametrize(("path", "method"), METHODS, ids=[method for _path, method in METHODS])
def test_outline_refuses_each_disabled_refusal(path: str, method: str) -> None:
    name = method.rsplit(".", 1)[-1]
    node = fencing._reserve_node_at(fencing._parse_source(path, (ROOT / path).read_text()), method)
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    assert reviewed_outline_failures("live", {name: node}) == []
    for refusal in [item for item in ast.walk(node) if isinstance(item, ast.If) and isinstance(item.body[-1], ast.Raise)]:
        test, refusal.test = refusal.test, ast.Constant(value=False)
        assert reviewed_outline_failures("disabled", {name: node}) != [], ast.unparse(test)
        refusal.test = test
    assert reviewed_outline_failures("restored", {name: node}) == []


@pytest.mark.parametrize(
    ("planted", "refused"),
    (
        ("prepare()", False),
        ("store.read(None)", False),
        ("store.write(None)", True),
        ("emit = store.write\nemit(None)", True),
        ("getattr(store, 'write')(None)", True),
        ("other = store\nother.write(None)", True),
        ("partial(store.write, None)()", True),
    ),
    ids=("other-call", "other-member", "direct", "alias", "getattr", "receiver-alias", "partial"),
)
def test_a_counted_write_is_refused_in_an_elided_run_however_it_is_named(planted: str, refused: bool) -> None:
    lines = [*planted.splitlines(), "store.write(ticket)"]
    function = _function("def subject():\n" + "".join(f"    {line}\n" for line in lines))
    expected = "subject has an unreviewed call: store.write" if refused else None
    assert reviewed_order_failure(function, "...\nstore.write(ticket)", ("store.write",)) == expected


def test_outline_names_the_changed_call() -> None:
    node = fencing._reserve_node_at(
        fencing._parse_source(compose.PROPOSALS, (ROOT / compose.PROPOSALS).read_text()), "accept_composition_proposal"
    )
    calls = [
        item for item in ast.walk(node) if isinstance(item, ast.Call) and ast.unparse(item.func) == "service.accept_composition_proposal"
    ]
    assert calls
    calls[0].keywords.append(ast.keyword(arg="added", value=ast.Constant(value=None)))
    (failure,) = reviewed_outline_failures("live", {"accept_composition_proposal": node})
    assert failure.endswith("(nearest changed call: service.accept_composition_proposal)")


def test_adjacent_elisions_match_as_one() -> None:
    body = "\n".join(["prepare()"] * 200)
    function = _function("def subject():\n" + "".join(f"    {line}\n" for line in body.splitlines()))
    assert reviewed_order_failure(function, "...\n" * 6 + "write()") == "subject departs from its reviewed order at: write()"


def _function(source: str) -> ast.stmt:
    return ast.parse(source).body[0]


OUTLINE = """
if owner is None:
    raise ValueError(...)
...
ticket = reserve(...)
write(..., ticket=ticket)
"""


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        ("if owner is None: raise ValueError('x')\n prepare()\n ticket = reserve(1)\n write(ticket=ticket)", None),
        ("prepare()\n ticket = reserve(1)\n write(ticket=ticket)", "departs from its reviewed order at: if owner is None:"),
        (
            "if owner is None: raise ValueError('x')\n write(ticket=None)\n ticket = reserve(1)\n write(ticket=ticket)",
            "has an unreviewed call: write",
        ),
        (
            "if owner is None: raise ValueError('x')\n return None\n ticket = reserve(1)\n write(ticket=ticket)",
            "departs from its reviewed order at: ticket = reserve(...)",
        ),
        (
            "if owner is None: raise ValueError('x')\n if ready:\n  ticket = reserve(1)\n write(ticket=ticket)",
            "departs from its reviewed order at: ",
        ),
        (
            "if owner is None: raise ValueError('x')\n ticket = reserve(1)\n write(1)",
            "departs from its reviewed order at: write(..., ticket=ticket)",
        ),
        (
            "if owner is None: raise ValueError('x')\n else: skip()\n ticket = reserve(1)\n write(ticket=ticket)",
            "departs from its reviewed order at: ",
        ),
    ),
)
def test_outline_matching(body: str, expected: str | None) -> None:
    failure = reviewed_order_failure(_function(f"def subject():\n {body}\n"), OUTLINE, ("write",))
    if expected is None:
        assert failure is None
    else:
        assert failure is not None and f"subject {expected}" in failure
