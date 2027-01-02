"""Fast prerequisites and adversarial controls for the expensive reserve proof.

Scope. The selected-origin pass follows imports, assignments and import calls
with a constant module name; names built at run time and starred argument lists
are outside it. The cancellation inventory lists each token use by function and
consumer; the condition a use runs under is left to the file digest.
"""

import ast
from pathlib import Path

import pytest

from tests.helpers import web_recovery_producer_contract as recovery_producer
from tests.helpers import web_reserve_compose_proposal_transfers as compose
from tests.helpers import web_reserve_composer_receiver as receiver
from tests.helpers import web_reserve_provider_mint_contract as provider
from tests.helpers import web_reserve_route_helper as route
from tests.helpers import web_reserve_terminal_sql_transfers as terminal
from tests.helpers import web_reserve_worker_caller as worker_caller
from tests.helpers import web_worker_whole_scope_origin as worker_origin
from tests.unit.architecture import test_web_landscape_mutation_fencing as fencing

ROOT = Path(__file__).parents[3]
TURN = "src/elspeth/web/sessions/composer_turn.py"
SERVICE = "src/elspeth/web/sessions/service.py"
PROTOCOL = "src/elspeth/web/sessions/protocol.py"
COMPOSER_PROTOCOL = "src/elspeth/web/composer/protocol.py"


def _source_units(paths: tuple[str, ...]) -> tuple[fencing.SourceUnit, ...]:
    return tuple(fencing._parse_source(path, (ROOT / path).read_text()) for path in paths)


def _retained_transfer_units() -> tuple[fencing.SourceUnit, ...]:
    return _source_units(
        tuple(
            sorted(
                {
                    *compose._METHOD_PATHS,
                    terminal.SERVICE,
                    terminal.REQUIRED,
                    terminal.WORKERS,
                    terminal.AUTHORITY,
                    "src/elspeth/web/composer/audit_storage.py",
                }
            )
        )
    )


def test_retained_failure_transfer_receipts_identify_exact_actual_four_calls() -> None:
    units = _retained_transfer_units()
    failures, calls = fencing._reserve_retained_failure_transfer_receipts(units)
    assert failures == []
    actual = {
        (unit.path, ast.unparse(node.func))
        for unit in units
        for node in ast.walk(unit.tree)
        if isinstance(node, ast.Call) and (unit.path, id(node)) in calls
    }
    assert len(calls) == 4
    assert actual == {
        (TURN, "lease.create_task"),
        (TURN, "_capture_retained_operation_read"),
        (TURN, "_read_retained_operation_context"),
        (SERVICE, "private_operation_failure_draft"),
    }


@pytest.mark.parametrize(
    "mutation",
    (
        "def corrupt():\n global private_operation_failure_draft\n private_operation_failure_draft = foreign\n",
        "def corrupt():\n private_operation_failure_draft.__code__ = foreign.__code__\n",
        "def corrupt():\n ComposerOperationFailureFacts.__getattribute__ = foreign\n",
    ),
)
def test_retained_failure_supplier_refuses_deferred_replacement(mutation: str) -> None:
    units = _retained_transfer_units()
    assert fencing._reserve_retained_failure_transfer_receipts(units)[0] == []
    audit = next(unit for unit in units if unit.path == "src/elspeth/web/composer/audit_storage.py")
    audit.tree.body.extend(ast.parse(mutation).body)
    failures, calls = fencing._reserve_retained_failure_transfer_receipts(units)
    assert failures == ["retained/private transfer owned supplier mutated " + audit.path]
    assert calls == frozenset()


@pytest.mark.parametrize(
    "mutation",
    (
        "from elspeth.web.composer import audit_storage as storage\ndef corrupt():\n storage.private_operation_failure_draft = foreign\n",
        "from elspeth.web.composer.audit_storage import private_operation_failure_draft as project\ndef corrupt():\n project.__code__ = foreign.__code__\n",
        "from elspeth.web.composer.audit_storage import ComposerOperationFailureFacts as Facts\ndef corrupt():\n Facts.validate_for = foreign\n",
        "import elspeth.web.composer.audit_storage as storage\ndef corrupt():\n setattr(storage, 'private_operation_failure_draft', foreign)\n",
    ),
)
def test_retained_failure_supplier_roots_refuse_sibling_mutation(mutation: str) -> None:
    units = _retained_transfer_units()
    sibling = fencing._parse_source("src/elspeth/retained_transfer_adversary.py", mutation)
    failures = fencing._reserve_selected_origin_effect_failures((*units, sibling), fencing._reserve_RETAINED_FAILURE_ORIGINS)
    assert any(sibling.path in failure for failure in failures), failures


def test_retained_failure_supplier_roots_allow_unchanged_sibling_imports() -> None:
    sibling = fencing._parse_source(
        "src/elspeth/retained_transfer_adversary.py",
        "from elspeth.web.composer import audit_storage as storage\n"
        "from elspeth.web.composer.audit_storage import private_operation_failure_draft as project\n"
        "from elspeth.web.composer.audit_storage import ComposerOperationFailureFacts as Facts\n"
        "def harmless():\n return 'ordinary unrelated value'\n",
    )
    failures = fencing._reserve_selected_origin_effect_failures(
        (*_retained_transfer_units(), sibling), fencing._reserve_RETAINED_FAILURE_ORIGINS
    )
    assert not any(sibling.path in failure for failure in failures), failures


@pytest.mark.parametrize(
    "fault",
    (
        "authority",
        "binding",
        "callee",
        "task_supplier",
        "join",
        "cancellation",
        "reader_forwarding",
        "capture_failure",
        "outcome_guard",
        "import",
        "dependency_rebound",
        "private_callee",
        "private_argument",
        "private_forwarding",
        "private_nominal_guard",
    ),
)
def test_retained_failure_transfers_refuse_changed_source(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    units = _retained_transfer_units()
    assert fencing._reserve_retained_failure_transfer_receipts(units)[0] == []
    index = {unit.path: unit for unit in units}
    turn = fencing._reserve_node_at(index[TURN], "_run_composer_turn")
    history = turn.body[37].body[6]
    reader = next(
        node for node in ast.walk(history) if isinstance(node, ast.Call) and ast.unparse(node.func) == "_read_retained_operation_context"
    )
    audit = index["src/elspeth/web/composer/audit_storage.py"]
    if fault in {"authority", "binding"}:
        next(keyword for keyword in reader.keywords if keyword.arg == fault).value = ast.Name(id="foreign", ctx=ast.Load())
    elif fault == "callee":
        reader.func = ast.Name(id="foreign_reader", ctx=ast.Load())
    elif fault == "task_supplier":
        history.value.func.value = ast.Name(id="foreign_lease", ctx=ast.Load())
    elif fault == "join":
        turn.body[37].body[8].value.value.args[0] = ast.Name(id="foreign_task", ctx=ast.Load())
    elif fault == "cancellation":
        turn.body[37].body[11].body[0] = ast.Pass()
    elif fault == "reader_forwarding":
        declaration = fencing._reserve_node_at(index[TURN], "_read_retained_operation_context")
        declaration.body.insert(1, ast.parse("foreign(authority)").body[0])
    elif fault == "capture_failure":
        declaration = fencing._reserve_node_at(index[TURN], "_capture_retained_operation_read")
        declaration.body[0].handlers[0].body = [ast.parse("return foreign(read)").body[0]]
    elif fault == "outcome_guard":
        declaration = fencing._reserve_node_at(index[TURN], "_RetainedOperationReadOutcome.__post_init__")
        declaration.body[0].test = ast.Constant(value=False)
    elif fault == "import":
        imported = next(
            node for node in index[TURN].tree.body if isinstance(node, ast.ImportFrom) and node.module == "elspeth.web.async_workers"
        )
        imported.module = "foreign.async_workers"
    elif fault == "dependency_rebound":
        audit.tree.body.append(
            ast.parse("def mutate():\n global build_private_tool_evidence\n build_private_tool_evidence = foreign\n").body[0]
        )
    elif fault in {"private_callee", "private_argument"}:
        method = fencing._reserve_node_at(index[SERVICE], "SessionServiceImpl.fail_composer_async_operation")
        call = next(
            node for node in ast.walk(method) if isinstance(node, ast.Call) and ast.unparse(node.func) == "private_operation_failure_draft"
        )
        if fault == "private_callee":
            call.func = ast.Name(id="foreign_projection", ctx=ast.Load())
        else:
            call.keywords[0].value = ast.Name(id="foreign_failure", ctx=ast.Load())
    else:
        declaration = fencing._reserve_node_at(audit, "private_operation_failure_draft")
        if fault == "private_forwarding":
            declaration.body.insert(2, ast.parse("foreign(failure)").body[0])
        else:
            declaration.body[1].test = ast.Constant(value=False)
    for unit in units:
        ast.fix_missing_locations(unit.tree)
    # Re-admit the changed caller grammar: structural history/call checks must
    # still refuse, rather than succeeding only because an old digest differs.
    if fault in {"authority", "binding", "callee", "task_supplier", "join", "cancellation"}:
        monkeypatch.setitem(compose._REVIEWED_METHOD_SHAPES, TURN, compose._method_shape(compose._strip_inert_annotations(turn, TURN)))
    elif fault in {"private_callee", "private_argument"}:
        monkeypatch.setitem(terminal.GRAMMARS, terminal.FAIL, terminal.grammar(method))
    failures, calls = fencing._reserve_retained_failure_transfer_receipts(units)
    assert failures
    assert calls == frozenset()


@pytest.mark.parametrize("fault", ("omit_admission", "foreign_worker_app", "foreign_return"))
def test_reviewed_app_whole_scope_matches_live_source_and_refuses_drift(fault: str) -> None:
    units = _source_units((worker_origin.APP, worker_origin.WORKER, worker_origin.TURN))
    assert worker_origin.worker_whole_scope_origin_local_contracts(units)[0] == []
    assert worker_caller.worker_caller_local_contracts(units)[0] == []
    factory = fencing._reserve_node_at(units[0], "_create_app")
    if fault == "omit_admission":
        admission = next(
            node
            for node in ast.walk(factory)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == "admit_local_stores"
        )
        admission.value = ast.Constant(value=None)
    elif fault == "foreign_worker_app":
        constructor = next(
            node for node in ast.walk(factory) if isinstance(node, ast.Call) and ast.unparse(node.func) == "ComposerAsyncWorker"
        )
        argument = next(keyword for keyword in constructor.keywords if keyword.arg == "app")
        assert ast.unparse(argument.value) == "app"
        argument.value = ast.Name(id="foreign_app", ctx=ast.Load())
    else:
        final_return = factory.body[-1]
        assert isinstance(final_return, ast.Return) and ast.unparse(final_return.value) == "app"
        final_return.value = ast.Name(id="foreign_app", ctx=ast.Load())
    ast.fix_missing_locations(units[0].tree)
    assert worker_origin.worker_whole_scope_origin_local_contracts(units)[0] == [
        "worker whole scope: complete finite whole-body grammar changed _create_app"
    ]
    expected_caller_failures = [] if fault == "foreign_return" else ["worker caller: complete finite executed grammar changed _create_app"]
    assert worker_caller.worker_caller_local_contracts(units)[0] == expected_caller_failures


@pytest.mark.parametrize("fault", ("recovery_guard", "review_identity_guard", "recovery_default", "recovery_import"))
def test_reviewed_writer_recipes_match_live_source_and_refuse_recovery_drift(fault: str) -> None:
    canonical_units = fencing._production_units()
    assert fencing._reserve_recipe_failures(canonical_units) == []
    units = tuple(fencing._parse_source(item.path, item.source) if item.path == COMPOSER_PROTOCOL else item for item in canonical_units)
    unit = next(item for item in units if item.path == COMPOSER_PROTOCOL)
    symbol = "ComposerResult"
    if fault == "recovery_guard":
        method = fencing._reserve_node_at(unit, "ComposerResult.__post_init__")
        # The owned review-identity guard precedes the existing recovery guard.
        guard = method.body[1]
        assert isinstance(guard, ast.If)
        assert ast.unparse(guard.test).startswith("self.graph_recovery_intent is not None and ")
        guard.test = ast.Constant(value=False)
    elif fault == "review_identity_guard":
        method = fencing._reserve_node_at(unit, "ComposerResult.__post_init__")
        guard = method.body[0]
        assert isinstance(guard, ast.If)
        assert ast.unparse(guard.test) == (
            "self.graph_review_identity is not None and type(self.graph_review_identity) is not AdvisorGraphReviewIdentity"
        )
        guard.test = ast.Constant(value=False)
    elif fault == "recovery_default":
        owner = fencing._reserve_node_at(unit, symbol)
        field = next(
            node
            for node in owner.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "recovery_audit_drafts"
        )
        assert isinstance(field.value, ast.Tuple) and field.value.elts == []
        field.value = ast.Constant(value=None)
    else:
        symbol = "module-bindings"
        imported = next(
            node
            for node in ast.walk(unit.tree)
            if isinstance(node, ast.ImportFrom) and node.module == "elspeth.web.composer.graph_recovery"
        )
        imported.module = "unreviewed.recovery"
    assert fencing._reserve_recipe_failures(units) == ["writer target/field recipe changed " + COMPOSER_PROTOCOL + ":" + symbol]
    assert fencing._reserve_recipe_failures(canonical_units) == []


@pytest.mark.parametrize(
    "path",
    (
        TURN,
        SERVICE,
        PROTOCOL,
        "src/elspeth/web/required_work.py",
        "src/elspeth/web/async_workers.py",
        "src/elspeth/web/required_executor.py",
        "src/elspeth/web/coordination/composer_operation_authority.py",
        "src/elspeth/web/sessions/composer_operation_errors.py",
        "src/elspeth/web/sessions/composer_operations.py",
        "src/elspeth/web/sessions/composer_async_worker.py",
    ),
)
def test_reviewed_source_guard_matches_live_source_and_refuses_changed_bytes(path: str) -> None:
    paths = (*fencing._reserve_FULL_SOURCE_PATHS, *fencing._reserve_CANCEL_CONSUMERS)
    sources = {item: (ROOT / item).read_text() for item in paths}
    if path in fencing._reserve_CANCEL_CONSUMERS:
        check = fencing._reserve_cancel_consumer_failures
        expected = "owned cancellation consumer changed " + path
    else:
        check = fencing._reserve_full_source_failures
        expected = "full source changed " + path
    assert check(sources) == []
    sources[path] += "\n# controlled unreviewed source change\n"
    assert check(sources) == [expected]
    tree = ast.parse((ROOT / path).read_text())
    function = next(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    function.body.insert(0, ast.parse("unreviewed_effect()\n").body[0])
    sources[path] = ast.unparse(tree)
    assert check(sources) == [expected]


@pytest.mark.parametrize(
    ("path", "old_digest"),
    (
        ("src/elspeth/web/required_work.py", "7d04c0cecccc6587da79b83ac8d290769f93fd46b19f06e021912d643592b5d1"),
        # The pins that preceded the standalone-recovery ownership change (dc67bdd2f).
        ("src/elspeth/web/async_workers.py", "40b670cb74242c59fa129fefb6cee2fcd6f1e03127a1128e484d651fadd7b034"),
        ("src/elspeth/web/required_executor.py", "4ce38dc66023afa5696374adf59c26af9a0fe1465eb056d873f61934c14b45f9"),
        (SERVICE, "45f15a607b271ed709248984e4da55d6aaf6dd52f03a2293159d816fa830eca7"),
        (PROTOCOL, "175f6ad59656431748d5472fb7892915a9c247641da6944915b2a5d41d046083"),
        # The immediately preceding saved-state adapter digests.
        (SERVICE, "563c6ac82a7bc4d38a2f53f3a1fb92fc185b348f4c8beb453cf0fd3d594aaf7f"),
        (PROTOCOL, "94f67d3422db11fec528296e7ff26be19412c9466ed0764a420748f2a5623219"),
        (SERVICE, "0f3c73376a723e845d1b941b179b1216b4eb2bf90795248bf047f31321fa453f"),
        (PROTOCOL, "beb1eb52fd86889a7be728c01c0ea81d18dfff18c5e2b3864472e04f805927c8"),
        # Before execution reads scoped visibility and classified committed checkpoint damage.
        (SERVICE, "a92eecc26e19614974cc3a94c26fc65b30df181e624febfa3cf1d3199b1b23fb"),
        (PROTOCOL, "ab5014b5a0a68a0a29d742acfd72c3c1c56620d33d302f9307dce98cf7d4dfc4"),
        # Before saved-state reads separated an absent checkpoint from an unreadable one.
        (SERVICE, "1c2c790a522ec844aa30ab354b745fb1fb4bdaa8a5b8206650c2ddacf8a1891a"),
        (PROTOCOL, "59b1b50b16fbf19dacb59d210b65d4b7241d877a818a267d49352e35f3368a04"),
        # Before fork reads selected the transcript through the requested user message.
        (SERVICE, "60b316180102a88f17ed34f7876dc61955f0aef7d9f2120cbb164bbf90947801"),
        (PROTOCOL, "f5eb9a3fc2ee2b2e3cbdc5c71f381bf2015a3d509127a77abf57fd6e9b165236"),
        # Before closed prompt cards named their files.
        (SERVICE, "0db90499960370a0be4ea09b9631cc74f55ff7aabc510e688187005327e45e98"),
        (PROTOCOL, "036f36d804e5479920da87c6fc0c2795cfc93876ebf93acbbe140972853ebcd1"),
        (
            "src/elspeth/web/coordination/composer_operation_authority.py",
            "21ce974db2b688f578141feb109a49abb96721deb9b7b1ba27111bbb4f09b66b",
        ),
        (
            "src/elspeth/web/coordination/composer_operation_authority.py",
            "7f361988a25e31ccfca43404a8c605d965335f4dcfc1986b59c97f6fd9f49847",
        ),
        ("src/elspeth/web/sessions/composer_operation_errors.py", "990f34740742ced097f6199cf174cfe9e3e79a9071ea3d8102d492bcc89ddc19"),
        ("src/elspeth/web/sessions/composer_operations.py", "895edd79e2c73867f8a22d5d5ed44dc325dcb0a3fba3c484b6a1666492474f01"),
        (TURN, "387e76e614f5835265f5940c61f0c96342933fc3ecacdd23843ae7b54b15c3ce"),
        ("src/elspeth/web/sessions/composer_async_worker.py", "ce8543b819fbcf7e6b613a808724df892bf17a120831941cf9ff83cebf3191ee"),
    ),
)
def test_previous_source_guard_refuses_current_source(path: str, old_digest: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sources = {item: (ROOT / item).read_text() for item in (*fencing._reserve_FULL_SOURCE_PATHS, *fencing._reserve_CANCEL_CONSUMERS)}
    if path in fencing._reserve_CANCEL_CONSUMERS:
        check = fencing._reserve_cancel_consumer_failures
        assert check(sources) == []
        monkeypatch.setitem(fencing._reserve_CANCEL_CONSUMERS, path, old_digest)
        assert check(sources) == ["owned cancellation consumer changed " + path]
    else:
        check = fencing._reserve_full_source_failures
        assert check(sources) == []
        guards = fencing._reserve_full_source_guards()
        guards[path]["sha256"] = old_digest
        monkeypatch.setattr(fencing, "_reserve_full_source_guards", lambda: guards)
        assert check(sources) == ["full source changed " + path]


def test_retained_operation_context_cannot_be_replaced_at_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
    assert compose.compose_proposal_local_transfers(units)[0] == []
    method = fencing._reserve_node_at(units[0], "_run_composer_turn")
    calls = receiver.composer_dispatch_calls(method.body[37].body[22])
    assert calls is not None
    ordinary = next(call for call in calls if call.func.attr == "compose")
    context = next(keyword for keyword in ordinary.keywords if keyword.arg == "retained_operation_context")
    assert ast.unparse(context.value) == "retained_operation_context"
    context.value = ast.Name(id="foreign_context", ctx=ast.Load())
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer complete executed method grammar changed " + TURN]
    monkeypatch.setitem(compose._REVIEWED_METHOD_SHAPES, TURN, compose._method_shape(compose._strip_inert_annotations(method, TURN)))
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer retained operation context argument changed"]


@pytest.mark.parametrize(
    ("index", "message"),
    (
        (1, "composer retained operation context admission changed"),
        (2, "composer pair admission guard changed"),
        (3, "composer owner, service, binding or context admission changed"),
    ),
)
@pytest.mark.parametrize("fault", ("alter", "move"))
def test_composer_admission_structure_refuses_drift_even_with_rebound_grammar(
    index: int, message: str, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
    method = fencing._reserve_node_at(units[1], "ComposerServiceImpl.compose")
    if fault == "alter":
        method.body[index].test = ast.Constant(value=False)
    else:
        method.body[index], method.body[index + 1] = method.body[index + 1], method.body[index]
    monkeypatch.setitem(compose._REVIEWED_METHOD_SHAPES, compose.SERVICE, compose._method_shape(method))
    assert compose.compose_proposal_local_transfers(units)[0] == [message]


@pytest.mark.parametrize("fault", ("authority", "binding", "join", "outcome", "error", "context", "move"))
def test_history_receiver_prefix_refuses_changed_transfer_without_body_hash(fault: str) -> None:
    method = fencing._reserve_node_at(_source_units((TURN,))[0], "_run_composer_turn")
    prefix = method.body[37].body[4:16] + method.body[37].body[17:22]
    assert receiver.receiver_transfer_prefix(prefix)
    if fault in {"authority", "binding"}:
        read = next(
            node
            for node in ast.walk(prefix[2])
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "_read_retained_operation_context"
        )
        keyword = next(item for item in read.keywords if item.arg == fault)
        keyword.value = ast.Name(id="foreign", ctx=ast.Load())
    elif fault == "join":
        prefix[4].value.value.args[0] = ast.Name(id="foreign_task", ctx=ast.Load())
    elif fault == "outcome":
        prefix[5].test = ast.Constant(value=False)
    elif fault == "error":
        prefix[6].body[-1] = ast.Pass()
    elif fault == "context":
        prefix[9].value = ast.Name(id="foreign_context", ctx=ast.Load())
    else:
        prefix[9], prefix[10] = prefix[10], prefix[9]
    assert not receiver.receiver_transfer_prefix(prefix)


@pytest.mark.parametrize("contract", ("compose", "route"))
@pytest.mark.parametrize("fault", ("foreign_receiver", "changed_ordinal"))
def test_reviewed_turn_grammar_matches_live_source_and_refuses_reserve_drift(contract: str, fault: str) -> None:
    if contract == "compose":
        units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
        check = compose.compose_proposal_local_transfers
        expected = "composer complete executed method grammar changed " + TURN
    else:
        units = _source_units((TURN, route.HELPERS))
        check = route.route_helper_local_contracts
        expected = "route helpers: complete finite grammar changed _run_composer_turn"
    failures, _ = check(units)
    assert failures == []
    unit = units[0]
    method = fencing._reserve_node_at(unit, "_run_composer_turn")
    reservations = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "reserve"
    ]
    assert len(reservations) == 1
    reservation = reservations[0]
    if fault == "foreign_receiver":
        reservation.func.value = ast.Name(id="foreign_work", ctx=ast.Load())
    else:
        ordinals = [keyword for keyword in reservation.keywords if keyword.arg == "transition_ordinal"]
        assert len(ordinals) == 1
        ordinals[0].value = ast.Constant(value=999)
    failures, _ = check(units)
    assert failures == [expected]


@pytest.mark.parametrize("fault", ("policy", "refusal-context", "refusal-callee", "refusal-cancellation", "settlement-reason"))
def test_d1_reviewed_bindings_preserve_policy_refusal_and_settlement_authority(fault: str) -> None:
    """Actual recipe checks detect drift in the newly reviewed dependencies."""
    canonical = fencing._production_units()
    assert fencing._reserve_recipe_failures(canonical) == []
    path = compose.SETTLEMENT if fault == "settlement-reason" else compose.PROPOSALS
    original = next(unit for unit in canonical if unit.path == path)
    changed = fencing._parse_source(path, original.source)
    symbol = (
        "accept_composition_proposal"
        if fault == "policy"
        else "_settle_pipeline_proposal_under_compose_lock"
        if fault == "settlement-reason"
        else "_reject_legacy_proposal_refusal"
    )
    method = fencing._reserve_node_at(changed, symbol)
    if fault == "policy":
        worker = next(
            call
            for call in ast.walk(method)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "run_sync_in_worker"
            and call.args
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == "execute_tool"
        )
        policy = next(keyword for keyword in worker.keywords if keyword.arg == "secret_wiring_policy")
        worker.keywords.remove(policy)
    elif fault == "settlement-reason":
        reasons = next(
            node.value
            for node in ast.walk(method)
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "reason_by_code"
        )
        index = next(index for index, key in enumerate(reasons.keys) if key.value == "NO_CHANGE")
        reasons.values[index] = ast.Constant(value="operator_rejected")
    else:
        rejection = next(
            call
            for call in ast.walk(method)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "reject_composition_proposal"
        )
        if fault == "refusal-context":
            keyword = next(keyword for keyword in rejection.keywords if keyword.arg == "session_operation_context")
            keyword.value = ast.Name(id="foreign_context", ctx=ast.Load())
        elif fault == "refusal-callee":
            rejection.func.value = ast.Name(id="foreign_service", ctx=ast.Load())
        else:
            draining = next(
                call
                for call in ast.walk(method)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_await_with_deferred_cancellation"
            )
            next(keyword for keyword in draining.keywords if keyword.arg == "state").value = ast.Constant(value=None)
    units = tuple(changed if unit.path == path else unit for unit in canonical)
    assert fencing._reserve_recipe_failures(units) == ["writer target/field recipe changed " + path + ":" + symbol]


@pytest.mark.parametrize("fault", ("omit", "include"))
def test_provider_turn_contract_binds_private_transcript_filter(fault: str) -> None:
    unit = _source_units((TURN,))[0]
    actual = fencing._reserve_node_at(unit, "_run_composer_turn")
    expected = ast.parse(provider.CONTRACTS["elspeth.web.sessions.composer_turn:_run_composer_turn"]).body[0]
    assert provider._shape(actual) == provider._shape(expected)
    calls = [node for node in ast.walk(actual) if isinstance(node, ast.Call) and ast.unparse(node.func) == "service.get_messages"]
    assert len(calls) == 1
    call = calls[0]
    keywords = [keyword for keyword in call.keywords if keyword.arg == "include_private_evidence"]
    assert len(keywords) == 1 and isinstance(keywords[0].value, ast.Constant) and keywords[0].value.value is False
    if fault == "omit":
        call.keywords.remove(keywords[0])
    else:
        keywords[0].value = ast.Constant(value=True)
    assert provider._shape(actual) != provider._shape(expected)


@pytest.mark.parametrize("change", ("descriptor", "shared-import-default", "shared-import-type", "omit-through"))
def test_reviewed_terminal_namespace_matches_live_source_and_refuses_new_descriptor(change: str) -> None:
    units = _source_units((SERVICE, terminal.REQUIRED, terminal.WORKERS, terminal.AUTHORITY))
    failures, _ = terminal.terminal_sql_local_contracts(units)
    assert failures == []
    owner, _ = terminal.find(units[0].tree, terminal.CLASS)
    if change == "descriptor":
        owner.body.append(ast.parse("def reserve(self, request):\n    return request\n").body[0])
    elif change == "omit-through":
        read, _ = terminal.find(units[0].tree, terminal.CLASS + ".get_messages")
        index = [arg.arg for arg in read.args.kwonlyargs].index("through")
        del read.args.kwonlyargs[index]
        del read.args.kw_defaults[index]
        # Later readers; without them the namespace is exactly the one before get_messages took the bound.
        for name in (".closed_prompt_file_names", ".has_run_events"):
            later, _ = terminal.find(units[0].tree, terminal.CLASS + name)
            owner.body.remove(later)
        assert terminal.namespace_grammar(owner) == "4c04ab17ec4b6d7d9b5a04e0b9ada1e427dea623c5de59d057106450375e2b1c"
    else:
        create, _ = terminal.find(units[0].tree, terminal.CLASS + ".create_session")
        assert [param.arg for param in create.args.kwonlyargs] == ["shared_import"]
        assert ast.unparse(create.args.kwonlyargs[0].annotation) == "ImportRecord | None"
        assert ast.unparse(create.args.kw_defaults[0]) == "None"
        if change == "shared-import-default":
            create.args.kw_defaults[0] = ast.Name("other", ast.Load())
        else:
            create.args.kwonlyargs[0].annotation = ast.Name("object", ast.Load())
    ast.fix_missing_locations(units[0].tree)
    failures, _ = terminal.terminal_sql_local_contracts(units)
    assert "terminal SQL transfer: finite current service declaration namespace changed" in failures


@pytest.mark.parametrize("fault", ("receiver", "owner", "work", "context", "await", "escape", "unawaited", "late_capture", "result"))
def test_direct_composer_dispatch_requires_the_retained_authority(fault: str) -> None:
    units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
    assert compose.compose_proposal_local_transfers(units)[0] == []
    assert compose._source3_local_transfers(units)[0] == []
    method = fencing._reserve_node_at(units[0], "_run_composer_turn")
    invoke = method.body[37].body[22]
    calls = receiver.composer_dispatch_calls(invoke)
    assert calls == (invoke.body[1].value.value,)
    (call,) = calls
    assert ast.unparse(call.func) == "composer.compose"
    if fault == "receiver":
        call.func.value = ast.Name(id="foreign_composer", ctx=ast.Load())
    elif fault in {"owner", "work", "context"}:
        keyword_name = {"owner": "provider_owner", "work": "required_work", "context": "session_operation_context"}[fault]
        keyword = next(item for item in call.keywords if item.arg == keyword_name)
        keyword.value = ast.Name(id="foreign_authority", ctx=ast.Load())
    elif fault == "unawaited":
        invoke.body[1].value = call
    elif fault == "late_capture":
        invoke.body.insert(2, ast.parse("await unreviewed_effect()").body[0])
    elif fault == "result":
        invoke.body[2].value = ast.Name(id="foreign_result", ctx=ast.Load())
    else:
        invoke.body.insert(1, ast.parse("await unreviewed_effect()" if fault == "await" else "unreviewed_effect(composer)").body[0])
    assert receiver.composer_dispatch_calls(invoke) is None
    expected = (
        "composer turn compose call universe changed"
        if fault == "receiver"
        else "composer turn direct await, authority or result capture changed"
    )
    assert compose._source3_local_transfers(units)[0] == [expected]
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer complete executed method grammar changed " + TURN]


def test_composer_receiver_binds_live_await_and_refuses_retired_entry() -> None:
    units = _source_units((TURN, compose.SERVICE, receiver.APP, receiver.DTO))
    failures, receipt = receiver.composer_receiver_local_contracts(units)
    assert failures == []
    turn = fencing._reserve_node_at(units[0], "_run_composer_turn")
    statement = turn.body[37].body[22].body[1]
    assert isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Await)
    assert receipt["receiver_dominance_path"]["await_statement"] == (TURN, id(statement))
    assert receipt["compose_call"] == (TURN, id(statement.value.value))
    service = fencing._reserve_node_at(units[1], "ComposerServiceImpl")
    service.body.append(ast.parse("async def compose_recovery(self): pass").body[0])
    assert "Composer receiver: retired recovery dispatch method" in receiver.composer_receiver_local_contracts(units)[0]


@pytest.mark.parametrize("method_name", ("compose", "compose_recovery"))
def test_second_composer_dispatch_is_rejected_even_after_result_capture(method_name: str) -> None:
    units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
    assert compose.compose_proposal_local_transfers(units)[0] == []
    method = fencing._reserve_node_at(units[0], "_run_composer_turn")
    invoke = method.body[37].body[22]
    invoke.body.insert(3, ast.parse(f"await composer.{method_name}()").body[0])
    assert compose._source3_local_transfers(units)[0] == ["composer turn compose call universe changed"]
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer complete executed method grammar changed " + TURN]


@pytest.mark.parametrize(
    "fault",
    (
        "mount",
        "mode",
        "user",
        "custody",
        "producer",
        "supplier",
        "default",
        "receiver_escape",
        "services_write",
        "join",
        "join_wait",
        "join_await",
        "late_join",
        "budget",
        "deadline",
        "provider_handler",
        "refusal_handler",
        "refusal_audit",
        "refusal_status",
    ),
)
def test_guarded_title_interval_refuses_drift_even_with_rebound_grammar(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    units = _source_units((TURN, compose.SERVICE, compose.PROPOSALS, compose.SETTLEMENT))
    method = fencing._reserve_node_at(units[0], "_run_composer_turn")
    invoke = method.body[37].body[22]
    title = receiver.composer_title_prelude(invoke)
    assert title is not None
    assert receiver.composer_dispatch_calls(invoke) is not None
    call = next(
        node for node in ast.walk(title.body[2]) if isinstance(node, ast.Call) and ast.unparse(node.func) == "maybe_auto_title_session"
    )
    if fault in {"mount", "mode", "user", "custody"}:
        argument = {
            "mount": "prompt_guard_mount",
            "mode": "prompt_guard_mode",
            "user": "user_message",
            "custody": "provider_custody",
        }[fault]
        next(keyword for keyword in call.keywords if keyword.arg == argument).value = ast.Name(id="foreign", ctx=ast.Load())
    elif fault == "producer":
        title.body[1].value.func.value = ast.Name(id="foreign_work", ctx=ast.Load())
    elif fault == "supplier":
        call.func = ast.Name(id="foreign_title", ctx=ast.Load())
    elif fault == "default":
        title.body[2].args.args.append(ast.arg(arg="value"))
        title.body[2].args.defaults.append(ast.parse("mutate_receiver()", mode="eval").body)
    elif fault in {"receiver_escape", "services_write"}:
        statement = "foreign_effect(composer)" if fault == "receiver_escape" else "services.composer_service = foreign"
        title.body[2].body.insert(0, ast.parse(statement).body[0])
    elif fault == "join":
        title.body[4].value.value.func = ast.Name(id="foreign_join", ctx=ast.Load())
    elif fault == "join_wait":
        next(keyword for keyword in title.body[4].value.value.keywords if keyword.arg == "wait_until_complete").value = ast.Constant(
            value=False
        )
    elif fault == "join_await":
        title.body[4].value = title.body[4].value.value
    elif fault == "late_join":
        invoke.body.insert(3, title.body.pop(4))
    elif fault == "budget":
        title.body[5].value = ast.Constant(value=999.0)
    elif fault == "deadline":
        title.body[6].test = ast.Constant(value=False)
    elif fault == "provider_handler":
        invoke.handlers[3].type = ast.Name(id="OpenAIError", ctx=ast.Load())
    elif fault == "refusal_handler":
        invoke.handlers[9].type = ast.Name(id="ForeignRefusal", ctx=ast.Load())
    elif fault == "refusal_audit":
        invoke.handlers[9].body[3].body[0] = ast.Pass()
    else:
        invoke.handlers[9].body[-1].exc.keywords[0].value = ast.Constant(value=200)
    ast.fix_missing_locations(units[0].tree)
    assert receiver.composer_title_prelude(invoke) is None
    assert receiver.composer_dispatch_calls(invoke) is None
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer complete executed method grammar changed " + TURN]
    monkeypatch.setitem(compose._REVIEWED_METHOD_SHAPES, TURN, compose._method_shape(compose._strip_inert_annotations(method, TURN)))
    assert compose.compose_proposal_local_transfers(units)[0] == ["composer turn direct await, authority or result capture changed"]


def test_missing_shared_prerequisite_refuses_reserve_instead_of_granting_certificate() -> None:
    unit = fencing._parse_source("src/elspeth/web/reserve_control.py", "def run(required_work):\n    required_work.reserve(request)\n")
    proof = fencing._reserve_ReserveProof((unit,))
    assert proof.failures
    call = next(node for node in ast.walk(unit.tree) if isinstance(node, ast.Call))
    assert proof.prove(unit, call) is None
    assert any("unknown mutation receiver .reserve" in row for row in fencing._mutation_callable_escapes((unit,)))


def test_real_landscape_reserve_still_requires_current_coordination_authority() -> None:
    unit = fencing._parse_source(
        "src/elspeth/web/reserve_control.py",
        "from elspeth.core.landscape.execution.sink_effects import SinkEffectRepository\n"
        "def run(effects: SinkEffectRepository):\n"
        "    effects.reserve(request)\n",
    )
    calls = fencing.scan_production_calls((unit,))
    assert len(calls) == 1
    assert calls[0].method == "reserve"
    assert fencing._caller_authority_violations((unit,))


@pytest.mark.parametrize("codec", ("encode_composer_failure_cursor", "decode_composer_failure_cursor"))
def test_landscape_to_domain_cursor_codec_remains_a_sessions_dependency(codec: str) -> None:
    unit = fencing._parse_source(
        fencing._RUN_LIFECYCLE_PATH,
        f"from elspeth.web.sessions.composer_operations import {codec}\n"
        f"class RunLifecycleRepository:\n    def complete_run(self, value):\n        return {codec}(value)\n",
    )
    assert fencing._cross_database_violations((unit,))


@pytest.mark.parametrize(
    "fault",
    (
        None,
        "early_capture",
        "suspend",
        "escape",
        "rebind",
        "deferred_default",
        "pre_suspend",
        "join",
        "supplier",
        "unknown_definition",
        "title_default",
        "title_escape",
        "title_services_write",
        "title_mount_getter",
        "empty_dispatch",
        "extra_dispatch",
        "foreign_dispatch",
    ),
)
def test_captured_composer_receiver_interval_is_closed_after_history(fault: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = (
        TURN,
        "src/elspeth/web/sessions/routes/_helpers.py",
        "src/elspeth/web/sessions/composer_app_services.py",
        "src/elspeth/web/sessions/_auto_title.py",
        compose.SERVICE,
    )
    units = _source_units(paths)
    if fault not in {None, "empty_dispatch", "extra_dispatch", "foreign_dispatch"}:
        original = units[0]
        source = original.source
        capture = "        composer = services.composer_service\n"
        if fault == "early_capture":
            assert source.count(capture) == 1
            source = source.replace(capture, "").replace(
                "        from openai import OpenAIError\n", capture + "        from openai import OpenAIError\n"
            )
        elif fault == "deferred_default":
            source = source.replace(
                "async def settle_post_provider(result: ComposerResult)",
                "async def settle_post_provider(result: ComposerResult = mutate_receiver())",
            )
        elif fault == "pre_suspend":
            source = source.replace(capture, "        await foreign_effect()\n" + capture)
        elif fault == "join":
            source = source.replace(
                "history_outcome, _ = await _join_freeform_owned_task(history_task,",
                "history_outcome, _ = await foreign_join(history_task,",
            )
        elif fault == "supplier":
            source = source.replace(
                "_read_retained_operation_context(\n                    authority=", "foreign_read(\n                    authority="
            )
        elif fault == "unknown_definition":
            source = source.replace(capture, "        def foreign(default=mutate_receiver()):\n            pass\n" + capture)
        elif fault == "title_default":
            source = source.replace("async def run_owned_title()", "async def run_owned_title(value=mutate_receiver())")
        elif fault == "title_escape":
            source = source.replace(
                "async def run_owned_title() -> None:\n",
                "async def run_owned_title() -> None:\n                    foreign_effect(composer)\n",
            )
        elif fault == "title_services_write":
            source = source.replace(
                "async def run_owned_title() -> None:\n",
                "async def run_owned_title() -> None:\n                    services.composer_service = foreign\n",
            )
        elif fault == "title_mount_getter":
            getter_unit = units[4]
            getter = fencing._reserve_node_at(getter_unit, "ComposerServiceImpl.composer_prompt_guard_mount")
            getter.body.insert(0, ast.parse("foreign_effect(self)").body[0])
            ast.fix_missing_locations(getter_unit.tree)
        else:
            extra = {"suspend": "await foreign_effect()", "escape": "foreign_effect(composer)", "rebind": "composer = foreign"}[fault]
            source = source.replace(capture, capture + "        " + extra + "\n")
        if fault != "title_mount_getter":
            assert source != original.source
            units = (fencing._parse_source(TURN, source), *units[1:])
    turn = fencing._reserve_node_at(units[0], "_run_composer_turn")
    dispatch = next(node for node in ast.walk(turn) if isinstance(node, ast.Call) and ast.unparse(node.func) == "composer.compose")
    if fault in {"empty_dispatch", "extra_dispatch", "foreign_dispatch"}:
        foreign = ast.parse("composer.compose()", mode="eval").body
        selected = {"empty_dispatch": (), "extra_dispatch": (dispatch, foreign), "foreign_dispatch": (foreign,)}[fault]
        monkeypatch.setattr(receiver, "composer_dispatch_calls", lambda _invoke: selected)
    dto = units[2]
    factory = fencing._reserve_node_at(dto, "composer_app_services")
    read = next(keyword.value for keyword in factory.body[-1].value.keywords if keyword.arg == "composer_service")
    failures, receipt = fencing._reserve_captured_composer_receiver(units, (dto.path, id(read)), (TURN, id(dispatch)))
    if fault is None:
        assert failures == []
        binding = turn.body[37].body[16]
        assert ast.unparse(binding) == "composer = services.composer_service"
        assert receipt == ((TURN, id(binding)), (TURN, id(dispatch)))
    else:
        assert failures
        assert receipt is None


DIAGNOSTICS = "src/elspeth/web/execution/routes.py"
DIAGNOSTICS_CALLER = "create_execution_router.evaluate_run_diagnostics"
DIAGNOSTICS_CONTRACT = "elspeth.web.execution.routes:" + DIAGNOSTICS_CALLER


def _provider_mint_units() -> tuple[fencing.SourceUnit, ...]:
    paths = {"src/" + qualified.split(":", 1)[0].replace(".", "/") + ".py" for qualified in provider.CONTRACTS}
    # Include the actual route even before its missing contract is repaired.
    return _source_units(tuple(sorted({*paths, DIAGNOSTICS})))


def _provider_mint_rows(units, sites):
    return {(unit.path, ast.unparse(node)) for unit in units for node in ast.walk(unit.tree) if (unit.path, id(node)) in sites}


@pytest.mark.parametrize("fault", ("identity", "clock", "elapsed"))
def test_provider_mint_contract_binds_attempt_identity_and_database_clock(fault: str) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    quota = next(unit for unit in units if provider._module(unit) == provider.QUOTA)
    binder = provider._node(quota, "_bind_attempt_call")
    assert binder is not None
    returned = binder.body[-1]
    assert isinstance(returned, ast.Return) and isinstance(returned.value, ast.Call)
    field = {"identity": "call_id", "clock": "started_at", "elapsed": "finished_at"}[fault]
    keyword = next(item for item in returned.value.keywords if item.arg == field)
    keyword.value = ast.Name(id="foreign", ctx=ast.Load())
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == [
        "provider mint complete producer/retention/caller contract changed elspeth.web.composer.provider_quota:_bind_attempt_call"
    ]
    assert receipt is None


@pytest.mark.parametrize("binding", ("time", "replace", "timedelta", "ComposerLLMCall"))
def test_provider_mint_attempt_dependencies_refuse_import_replacement(binding: str) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    quota = next(unit for unit in units if provider._module(unit) == provider.QUOTA)
    quota.tree.body.append(ast.parse(f"from foreign import {binding}").body[0])
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == ["provider mint selected constructor/family/binding import origin changed elspeth.web.composer.provider_quota"]
    assert receipt is None


@pytest.mark.parametrize("mutate_import", (True, False))
def test_provider_mint_contract_checks_header_refusal_evidence(mutate_import: bool) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    module = "elspeth.contracts.composer_llm_audit"
    audit = next(unit for unit in units if provider._module(unit) == module)
    if mutate_import:
        audit.tree.body.append(ast.parse("from foreign import InvalidHTTPHeaderValue").body[0])
        expected = "provider mint selected constructor/family/binding import origin changed " + module
    else:
        field = "ComposerLLMCall.is_header_refusal"
        classifier = provider._node(audit, field)
        assert isinstance(classifier, ast.FunctionDef)
        classifier.body = [ast.Return(value=ast.Constant(value=True))]
        expected = "provider mint complete producer/retention/caller contract changed " + module + ":" + field
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == [expected]
    assert receipt is None


def test_provider_mint_contract_covers_actual_diagnostics_caller_without_closing_common_premises() -> None:
    units = _provider_mint_units()
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == []
    assert receipt is not None
    assert _provider_mint_rows(units, receipt["owner_constructor_calls"]) == {
        (TURN, "ProviderInvocationOwner(service=service, required_work=provider_binding)"),
        (
            DIAGNOSTICS,
            "ProviderInvocationOwner(service=session_service, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))",
        ),
    }
    assert _provider_mint_rows(units, receipt["mint_calls"]) == {
        (TURN, "provider_owner.mint(ProviderInvocationFamily.TITLE)"),
        (DIAGNOSTICS, "owner.mint(ProviderInvocationFamily.PRIMARY)"),
        ("src/elspeth/web/composer/pipeline_planner.py", "provider_owner.mint(ProviderInvocationFamily.PLANNER)"),
        ("src/elspeth/web/composer/service.py", "provider_owner.mint(ProviderInvocationFamily.PRIMARY)"),
        ("src/elspeth/web/composer/advisor_checkpoint.py", "provider_owner.mint(ProviderInvocationFamily.ADVISOR)"),
    }
    unit = next(item for item in units if item.path == DIAGNOSTICS)
    endpoint = provider._node(unit, DIAGNOSTICS_CALLER)
    assert endpoint is not None
    assert (DIAGNOSTICS, id(endpoint)) in receipt["caller_regions"]
    dependencies = [row for row in receipt["dependencies"] if row["unit_path"] == DIAGNOSTICS]
    assert {row["node_id"] for row in dependencies} == {id(node) for node in ast.walk(endpoint) if isinstance(node, ast.Call)}
    assert all(row["qualification"] == "COMMON_ORIGIN_RECEIVER_EFFECT_PROOF_REQUIRED" for row in dependencies)
    assert all(row["execution_role"] == "UNCLASSIFIED_COMMON_EXECUTION_ROLE_REQUIRED" for row in dependencies)
    member_dependencies = [row for row in receipt["receiver_dependencies"] if row["unit_path"] == DIAGNOSTICS]
    assert {row["node_id"] for row in member_dependencies} == {id(node) for node in ast.walk(endpoint) if isinstance(node, ast.Attribute)}
    assert all(row["qualification"] == "COMMON_SOURCE_RECEIVER_MEMBER_EFFECT_PROOF_REQUIRED" for row in member_dependencies)
    assert receipt["remaining_premises"] == (
        "UNKNOWN_COMMON_SOURCE_IMPORT_BINDING_CLOSURE",
        "UNKNOWN_COMMON_RECEIVER_MEMBER_OUTSIDE_EFFECT_CLOSURE",
        "UNKNOWN_REQUIRED_BINDING_COORDINATOR_AUTHORITY_CONTEXT_CUSTODY",
    )
    quota = next(item for item in units if provider._module(item) == provider.QUOTA)
    mint = provider._node(quota, "ProviderInvocationOwner.mint")
    assert mint is not None
    assert receipt["validated_transfer_methods"] == frozenset({(quota.path, id(mint))})


@pytest.mark.parametrize(
    "fault",
    (
        "service",
        "coordinator",
        "role",
        "lease_authority",
        "context",
        "receiver",
        "family",
        "completion",
        "audit",
        "refusal_status",
        "dispatch",
    ),
)
def test_provider_mint_diagnostics_contract_refuses_authority_receiver_and_audit_drift(fault: str) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    unit = next(item for item in units if item.path == DIAGNOSTICS)
    endpoint = provider._node(unit, DIAGNOSTICS_CALLER)
    assert endpoint is not None
    calls = {
        expression: next(node for node in ast.walk(endpoint) if isinstance(node, ast.Call) and ast.unparse(node.func) == expression)
        for expression in (
            "ProviderInvocationOwner",
            "RequiredWorkBinding",
            "SessionOperationLease.acquire",
            "owner.mint",
            "composer.explain_run_diagnostics",
            "coordinator.assert_completed",
            "_persist_run_diagnostics_llm_calls",
        )
    }
    foreign = ast.Name(id="foreign", ctx=ast.Load())
    if fault == "service":
        next(keyword for keyword in calls["ProviderInvocationOwner"].keywords if keyword.arg == "service").value = foreign
    elif fault == "coordinator":
        calls["RequiredWorkBinding"].args[0] = foreign
    elif fault == "role":
        calls["RequiredWorkBinding"].args[3] = ast.parse("RequiredWorkRole.TITLE", mode="eval").body
    elif fault == "lease_authority":
        calls["SessionOperationLease.acquire"].args[0] = foreign
    elif fault == "context":
        next(
            keyword for keyword in calls["composer.explain_run_diagnostics"].keywords if keyword.arg == "session_operation_context"
        ).value = foreign
    elif fault == "receiver":
        calls["owner.mint"].func.value = foreign
    elif fault == "family":
        calls["owner.mint"].args[0] = ast.parse("ProviderInvocationFamily.TITLE", mode="eval").body
    elif fault == "completion":
        calls["coordinator.assert_completed"].func = foreign
    elif fault == "audit":
        calls["_persist_run_diagnostics_llm_calls"].func = foreign
    elif fault == "refusal_status":
        handler = next(
            node
            for node in ast.walk(endpoint)
            if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name) and node.type.id == "PromptGuardRefused"
        )
        refusal = handler.body[-1].exc
        assert isinstance(refusal, ast.Call)
        next(keyword for keyword in refusal.keywords if keyword.arg == "status_code").value = ast.Constant(value=200)
    else:
        calls["composer.explain_run_diagnostics"].func.value = foreign
    ast.fix_missing_locations(unit.tree)
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == ["provider mint complete producer/retention/caller contract changed " + DIAGNOSTICS_CONTRACT]
    assert receipt is None


@pytest.mark.parametrize(
    "binding",
    (
        "ProviderInvocationOwner",
        "ProviderInvocationFamily",
        "RequiredWorkBinding",
        "RequiredWorkRole",
        "RequiredWorkCoordinator",
        "RequiredWorkAuthority",
        "RequiredAuthorityKind",
        "SessionOperationLease",
        "SessionOperationKind",
    ),
)
def test_provider_mint_diagnostics_contract_refuses_import_origin_drift(binding: str) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    unit = next(item for item in units if item.path == DIAGNOSTICS)
    imported = next(
        alias
        for node in unit.tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if (alias.asname or alias.name) == binding
    )
    imported.name = "Foreign" + binding
    imported.asname = binding
    # Caller source is unchanged: the qualified import check must catch this.
    actual = provider._node(unit, DIAGNOSTICS_CALLER)
    assert provider._shape(actual) == provider._shape(ast.parse(provider.CONTRACTS[DIAGNOSTICS_CONTRACT]).body[0])
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == ["provider mint selected constructor/family/binding import origin changed elspeth.web.execution.routes"]
    assert receipt is None


@pytest.mark.parametrize("with_mint", (False, True))
def test_provider_mint_contract_refuses_additional_qualified_outside_constructor_and_mint(with_mint: bool) -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    source = (
        "from __future__ import annotations\n"
        "from elspeth.web.composer.provider_quota import ProviderInvocationOwner as Owner, ProviderInvocationFamily as Family\n"
        "def outside(service, binding):\n"
        "    owner = Owner(service=service, required_work=binding)\n"
        + ("    return owner.mint(Family.PRIMARY)\n" if with_mint else "    return owner\n")
    )
    outside = fencing._parse_source("src/elspeth/provider_mint_universe_control.py", source)
    failures, receipt = provider.provider_mint_local_contracts((*units, outside))
    assert failures == ["provider mint actual qualified constructor/mint call universe changed"]
    assert receipt is None


def test_provider_mint_contract_does_not_treat_unqualified_mint_spelling_as_owned_custody() -> None:
    units = _provider_mint_units()
    failures, receipt = provider.provider_mint_local_contracts(units)
    assert failures == [] and receipt is not None
    unrelated = fencing._parse_source(
        "src/elspeth/provider_mint_unrelated_control.py",
        "from __future__ import annotations\ndef unrelated(value):\n    return value.mint('ordinary value')\n",
    )
    failures, enlarged = provider.provider_mint_local_contracts((*units, unrelated))
    assert failures == [] and enlarged is not None
    assert enlarged["mint_calls"] == receipt["mint_calls"]
    assert enlarged["owner_constructor_calls"] == receipt["owner_constructor_calls"]


def test_provider_mint_callable_escape_remains_an_unclosed_common_premise() -> None:
    units = _provider_mint_units()
    assert provider.provider_mint_local_contracts(units)[0] == []
    carrier = fencing._parse_source(
        "src/elspeth/provider_mint_carrier_control.py",
        "from __future__ import annotations\n"
        "from elspeth.web.composer.provider_quota import ProviderInvocationOwner\n"
        "def retain():\n    return ProviderInvocationOwner\n",
    )
    failures, receipt = provider.provider_mint_local_contracts((*units, carrier))
    assert failures == [] and receipt is not None
    escaped = next(
        node
        for node in ast.walk(carrier.tree)
        if isinstance(node, ast.Name) and node.id == "ProviderInvocationOwner" and isinstance(node.ctx, ast.Load)
    )
    assert (carrier.path, id(escaped)) in receipt["unclosed_callable_carriers"]


_RECOVERY_REGISTRATION_PATHS = (
    "src/elspeth/web/app.py",
    "src/elspeth/web/async_workers.py",
    "src/elspeth/web/application_finalizers.py",
    "src/elspeth/web/process_recovery.py",
    "src/elspeth/composer_mcp/standalone.py",
)
_RECOVERY_WORKER = "src/elspeth/web/async_workers.py"
_RECOVERY_STANDALONE = "src/elspeth/composer_mcp/standalone.py"
_RECOVERY_UNIVERSE = "recovery registration call/escape universe changed"
_RECOVERY_STANDALONE_UNIVERSE = "recovery standalone registration call/escape universe changed"
_RECOVERY_STANDALONE_BODY = "recovery standalone registration unowned-process guard/forwarding contract changed"
_RECOVERY_REGISTRATION_ARGUMENTS = (
    "drain_seconds=1.0, instance_draining=threading.Event(), generation_unavailable=threading.Event(), recovery_callback=print"
)


def _recovery_registration_sources() -> dict[str, str]:
    return {path: (ROOT / path).read_text() for path in _RECOVERY_REGISTRATION_PATHS}


def _recovery_contract_failures(sources: dict[str, str]) -> list[str]:
    units = tuple(fencing._parse_source(path, source) for path, source in sources.items())
    failures, stores, globals_ = recovery_producer.recovery_cell_contract(units)
    assert bool(failures) != (len(stores) == 2 and len(globals_) == 1)
    return failures


def test_recovery_registration_admits_exactly_the_web_owner_and_guarded_standalone_site() -> None:
    failures, stores, globals_ = recovery_producer.recovery_cell_contract(fencing._production_units())
    assert failures == [] and len(stores) == 2 and len(globals_) == 1
    assert _recovery_contract_failures(_recovery_registration_sources()) == []


@pytest.mark.parametrize(
    ("before", "after"),
    (
        ("from elspeth.web.managed_launch import admitted_web_settings", "from other import admitted_web_settings"),
        ("admitted = admitted_web_settings(settings)", "admitted = settings"),
        ("admitted = admitted_web_settings(settings)", "admitted = admitted_web_settings(None)"),
        ("admitted = admitted_web_settings(settings)", "settings_from_env()\n    admitted = admitted_web_settings(settings)"),
        ("admitted = admitted_web_settings(settings)", "threading.Event()\n    admitted = admitted_web_settings(settings)"),
        ("settings_from_env() if admitted is None else admitted", "settings_from_env() if settings is None else settings"),
        ("drain_seconds=resolved_settings.composer_async_drain_seconds", "drain_seconds=settings.composer_async_drain_seconds"),
    ),
)
def test_recovery_registration_requires_managed_admission_before_settings_and_watchdog(before: str, after: str) -> None:
    sources = _recovery_registration_sources()
    app = "src/elspeth/web/app.py"
    assert _recovery_contract_failures(sources) == []
    assert sources[app].count(before) == 1
    sources[app] = sources[app].replace(before, after)
    assert _recovery_contract_failures(sources) == ["recovery caller complete executed producer/dominance/transfer contract changed"]


@pytest.mark.parametrize(
    ("module", "body", "expected"),
    (
        pytest.param(
            "from elspeth.web.async_workers import configure_required_executor_recovery\n",
            "    configure_required_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_UNIVERSE],
            id="third-direct-registration",
        ),
        pytest.param(
            "from elspeth.web import async_workers\n",
            "    async_workers.configure_required_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_UNIVERSE],
            id="third-qualified-registration",
        ),
        pytest.param(
            "from elspeth.web.async_workers import configure_standalone_executor_recovery\n",
            "    configure_standalone_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_STANDALONE_UNIVERSE],
            id="second-standalone-registration",
        ),
        pytest.param(
            "from elspeth.web.async_workers import configure_standalone_executor_recovery\n",
            "    return configure_standalone_executor_recovery\n",
            ["recovery registration callable escape src/elspeth/web/unreviewed_recovery_site.py"],
            id="standalone-registration-escape",
        ),
    ),
)
def test_recovery_registration_refuses_an_unreviewed_site(module: str, body: str, expected: list[str]) -> None:
    sources = _recovery_registration_sources()
    sources["src/elspeth/web/unreviewed_recovery_site.py"] = (
        "from __future__ import annotations\nimport threading\n" + module + "def unreviewed():\n" + body
    )
    assert _recovery_contract_failures(sources) == expected


@pytest.mark.parametrize(
    ("module", "body", "expected"),
    (
        pytest.param(
            "from elspeth.composer_mcp.standalone import configure_standalone_executor_recovery\n",
            "    configure_standalone_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_STANDALONE_UNIVERSE],
            id="standalone-wrapper-through-its-reexport",
        ),
        pytest.param(
            "from elspeth.composer_mcp import standalone\n",
            "    standalone.configure_standalone_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_STANDALONE_UNIVERSE],
            id="standalone-wrapper-through-its-module",
        ),
        pytest.param(
            "from elspeth.web.app import configure_required_executor_recovery\n",
            "    configure_required_executor_recovery(" + _RECOVERY_REGISTRATION_ARGUMENTS + ")\n",
            [_RECOVERY_UNIVERSE],
            id="base-registration-through-the-app-reexport",
        ),
        pytest.param(
            "from elspeth.web import async_workers\n",
            "    async_workers._RECOVERY_CALLBACK = None\n",
            ["recovery producer qualified binding/member replacement src/elspeth/web/unreviewed_recovery_site.py"],
            id="outside-reset-of-the-guard-cell",
        ),
        pytest.param(
            "from elspeth.web import async_workers\n",
            "    async_workers._INSTANCE_DRAINING = None\n",
            ["recovery producer qualified binding/member replacement src/elspeth/web/unreviewed_recovery_site.py"],
            id="outside-reset-of-a-producer-cell-control",
        ),
        pytest.param(
            "from elspeth.web import async_workers\n",
            '    setattr(async_workers, "_RECOVERY_CALLBACK", None)\n',
            ["recovery producer reflected replacement src/elspeth/web/unreviewed_recovery_site.py"],
            id="reflected-reset-of-the-guard-cell",
        ),
    ),
)
def test_recovery_registration_refuses_reexported_calls_and_guard_cell_resets(module: str, body: str, expected: list[str]) -> None:
    sources = _recovery_registration_sources()
    sources["src/elspeth/web/unreviewed_recovery_site.py"] = (
        "from __future__ import annotations\nimport threading\n" + module + "def unreviewed():\n" + body
    )
    assert _recovery_contract_failures(sources) == expected


@pytest.mark.parametrize(
    ("old", "new"),
    (
        pytest.param("instance_draining=draining,\n", "instance_draining=threading.Event(),\n", id="drain-event-not-the-recovery-event"),
        pytest.param("recovery_callback=recovery.required_generation_expired,\n", "recovery_callback=print,\n", id="callback-replaced"),
        pytest.param("drain_seconds=10.0,\n", "drain_seconds=1.0,\n", id="drain-seconds-changed"),
    ),
)
def test_recovery_standalone_call_arguments_are_pinned(old: str, new: str) -> None:
    sources = _recovery_registration_sources()
    assert sources[_RECOVERY_STANDALONE].count(old) == 1
    sources[_RECOVERY_STANDALONE] = sources[_RECOVERY_STANDALONE].replace(old, new)
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_UNIVERSE]


def test_recovery_standalone_call_must_not_be_repeated_or_conditional() -> None:
    call = "        configure_standalone_executor_recovery(\n"
    sources = _recovery_registration_sources()
    assert sources[_RECOVERY_STANDALONE].count(call) == 1
    sources[_RECOVERY_STANDALONE] = sources[_RECOVERY_STANDALONE].replace(
        call, "        for _ in range(2):\n            configure_standalone_executor_recovery(\n"
    )
    # The loop body must stay syntactically valid; re-indent the original argument block under it.
    start = sources[_RECOVERY_STANDALONE].index("            configure_standalone_executor_recovery(\n")
    end = sources[_RECOVERY_STANDALONE].index("        )\n", start) + len("        )\n")
    block = sources[_RECOVERY_STANDALONE][start:end]
    lines = block.splitlines(keepends=True)
    reindented = lines[0] + "".join("    " + line for line in lines[1:])
    sources[_RECOVERY_STANDALONE] = sources[_RECOVERY_STANDALONE][:start] + reindented + sources[_RECOVERY_STANDALONE][end:]
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_UNIVERSE]


def test_recovery_registration_refuses_removal_of_either_reviewed_site() -> None:
    sources = _recovery_registration_sources()
    del sources[_RECOVERY_STANDALONE]
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_UNIVERSE]

    call = "        configure_standalone_executor_recovery(\n"
    sources = _recovery_registration_sources()
    assert sources[_RECOVERY_STANDALONE].count(call) == 1
    sources[_RECOVERY_STANDALONE] = sources[_RECOVERY_STANDALONE].replace(call, "        dict(\n")
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_UNIVERSE]

    forward = "    configure_required_executor_recovery(\n        drain_seconds=drain_seconds,\n"
    sources = _recovery_registration_sources()
    assert sources[_RECOVERY_WORKER].count(forward) == 1
    sources[_RECOVERY_WORKER] = sources[_RECOVERY_WORKER].replace(forward, "    dict(\n        drain_seconds=drain_seconds,\n")
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_BODY]

    owner = "        configure_required_executor_recovery(\n            drain_seconds=resolved_settings.composer_async_drain_seconds,\n"
    sources = _recovery_registration_sources()
    assert sources["src/elspeth/web/app.py"].count(owner) == 1
    sources["src/elspeth/web/app.py"] = sources["src/elspeth/web/app.py"].replace(
        owner, "        dict(\n            drain_seconds=resolved_settings.composer_async_drain_seconds,\n"
    )
    assert _recovery_contract_failures(sources) == ["recovery caller complete executed producer/dominance/transfer contract changed"]


@pytest.mark.parametrize(
    ("old", "new"),
    (
        pytest.param(
            "    if _RECOVERY_CALLBACK is not None or _SHARED_EXECUTOR is not None or _GENERATION_CUSTODIAN is not None:\n",
            "    if _SHARED_EXECUTOR is not None or _GENERATION_CUSTODIAN is not None:\n",
            id="existing-owner-guard-dropped",
        ),
        pytest.param(
            '        raise RequiredGenerationUnavailable("Standalone executor requires an unowned process")\n',
            "        pass\n",
            id="refusal-dropped",
        ),
        pytest.param(
            "        recovery_callback=recovery_callback,\n    )\n\n\ndef _retain_generation_recovery",
            "        recovery_callback=recovery_callback,\n        application_finalizer_owner=None,\n    )\n\n\ndef _retain_generation_recovery",
            id="forwarding-changed",
        ),
    ),
)
def test_recovery_standalone_registration_body_is_pinned(old: str, new: str) -> None:
    sources = _recovery_registration_sources()
    assert sources[_RECOVERY_WORKER].count(old) == 1
    sources[_RECOVERY_WORKER] = sources[_RECOVERY_WORKER].replace(old, new)
    assert _recovery_contract_failures(sources) == [_RECOVERY_STANDALONE_BODY]


def _changed_source_unit(units: tuple[fencing.SourceUnit, ...], path: str, old: str, new: str) -> tuple[fencing.SourceUnit, ...]:
    source = next(unit.source for unit in units if unit.path == path)
    assert source.count(old) == 1
    return tuple(fencing._parse_source(path, source.replace(old, new)) if unit.path == path else unit for unit in units)


CANCEL_ROUTE = fencing._reserve_CANCEL_ROUTE_PATH
CANCEL_WORKER = "src/elspeth/web/sessions/composer_async_worker.py"


@pytest.mark.parametrize(
    ("path", "old", "new", "expected"),
    (
        (
            CANCEL_WORKER,
            "owner.cancel(COMPOSER_CANCEL_REQUESTED)",
            "owner.cancel(COMPOSER_SHUTDOWN)",
            f"cancellation cause use changed {CANCEL_WORKER}:ComposerAsyncWorker._watch",
        ),
        (
            CANCEL_WORKER,
            "owner.cancel(COMPOSER_CANCEL_REQUESTED)",
            "owner.cancel(COMPOSER_CANCEL_REQUESTED)\n                    foreign(COMPOSER_LEASE_LOST)",
            f"cancellation cause use changed {CANCEL_WORKER}:ComposerAsyncWorker._watch",
        ),
        (
            TURN,
            "_COMPOSER_OPERATION_SHUTDOWN: Final = COMPOSER_SHUTDOWN\n",
            "_COMPOSER_OPERATION_SHUTDOWN: Final = COMPOSER_SHUTDOWN\ndef leak():\n    foreign(COMPOSER_LEASE_LOST)\n",
            f"cancellation cause use changed {TURN}:leak",
        ),
        (
            CANCEL_ROUTE,
            "request.app.state.composer_async_operation_authority",
            "request.app.state.foreign_authority",
            "cancellation route: _authority departs from its reviewed order at: return cast(",
        ),
        (
            CANCEL_ROUTE,
            "        _authority(request).request_cancel,",
            "        foreign(request).request_cancel,",
            "cancellation route: cancel_composer_operation departs from its reviewed order at: await run_sync_in_worker(",
        ),
        (
            CANCEL_ROUTE,
            '            headers={"Cache-Control": "no-store"},\n        ) from exc\n\n\ndef composer_operation_deadline',
            '            headers={"Cache-Control": "no-store"},\n        ) from exc\n    except Exception:\n        return\n\n\n'
            "def composer_operation_deadline",
            "cancellation route: _damage_refuses_only_its_session departs from its reviewed order at: try:",
        ),
    ),
    ids=("cause", "extra-use", "new-symbol", "authority", "receiver", "suppressed-error"),
)
def test_cancellation_uses_are_checked_by_site(path: str, old: str, new: str, expected: str) -> None:
    units = _source_units((*fencing._reserve_CANCEL_USES, CANCEL_ROUTE))
    assert fencing._reserve_cancel_use_failures(units) == []
    failures = fencing._reserve_cancel_use_failures(_changed_source_unit(units, path, old, new))
    assert len(failures) == 1 and failures[0].startswith(expected), failures


@pytest.mark.parametrize(
    ("path", "old", "new", "symbol"),
    (
        (
            compose.PROPOSALS,
            "    durable_transition = False\n",
            '    setattr(lease, "sta" + "tus", None)\n    durable_transition = False\n',
            "accept_composition_proposal",
        ),
        (
            "src/elspeth/contracts/freeze.py",
            "object.__setattr__(instance, name, frozen)",
            "object.__setattr__(instance, name, frozen)\n            object.__setattr__(instance, name, frozen)",
            "freeze_fields",
        ),
    ),
    ids=("new-writer", "repeated-writer"),
)
def test_computed_attribute_writes_are_admitted_by_site(path: str, old: str, new: str, symbol: str) -> None:
    units = _source_units((*fencing._reserve_REFLECTIVE_WRITERS, compose.PROPOSALS))
    assert fencing._reserve_reflective_writer_failures(units) == []
    source = next(unit.source for unit in units if unit.path == path)
    line = next(line for line in source.splitlines() if old.strip() in line)
    indent = line[: len(line) - len(line.lstrip())]
    changed = source.replace(line, "\n".join(indent + part.strip() for part in new.strip().splitlines()), 1)
    units = tuple(fencing._parse_source(path, changed) if unit.path == path else unit for unit in units)
    assert fencing._reserve_reflective_writer_failures(units) == [f"unknown reflective writer {path}:{symbol}"]


SELECTED_IMPORT = "from elspeth.web.required_work import RequiredWorkCoordinator"
SELECTED_MODULE = "import elspeth.web.required_work as rwm\n"
PASS_MODULE = "import elspeth.web.zz_y as mod\nunreviewed(mod)\n"
PASSED = "selected module capability passed to unreviewed caller src/elspeth/web/zz_user.py:2"


def _binding_failures(binder: str, user: str) -> set[str]:
    """Report what ``binder`` and ``user`` add to the pass over inert versions of themselves."""

    def failures(binder_source: str, user_source: str) -> set[str]:
        sources = {
            "src/elspeth/__init__.py": "",
            "src/elspeth/web/__init__.py": "",
            "src/elspeth/web/required_work.py": "class RequiredWorkCoordinator:\n    pass\n",
            "src/elspeth/web/zz_y.py": binder_source,
            "src/elspeth/web/zz_user.py": user_source,
        }
        return set(fencing._reserve_selected_origin_effect_failures(tuple(fencing._parse_source(*item) for item in sources.items())))

    return failures(binder, user) - failures("x = 1\n", "x = 1\n")


@pytest.mark.parametrize(
    "binder",
    (
        SELECTED_IMPORT + "\n",
        "from elspeth.web import required_work\n",
        SELECTED_MODULE,
        "import elspeth.web.required_work\n",
        SELECTED_MODULE + "alias = rwm\n",
        SELECTED_MODULE + "X = Y = rwm.RequiredWorkCoordinator\n",
        "import dataclasses\n",
        "import builtins\n",
        "import importlib\nm = importlib.import_module('elspeth.web.required_work')\n",
        "m = __import__('elspeth.web.required_work', fromlist=['x'])\n",
        "X = __import__('elspeth.web.required_work', fromlist=['x']).RequiredWorkCoordinator\n",
        f"if True:\n    {SELECTED_IMPORT}\n",
        f"import os\nif os.environ:\n    pass\nelse:\n    {SELECTED_IMPORT}\n",
        f"try:\n    {SELECTED_IMPORT}\nexcept ImportError:\n    pass\n",
        f"try:\n    pass\nexcept ImportError:\n    {SELECTED_IMPORT}\n",
        f"try:\n    pass\nfinally:\n    {SELECTED_IMPORT}\n",
        f"import contextlib\nwith contextlib.nullcontext():\n    {SELECTED_IMPORT}\n",
        f"match 1:\n    case 1:\n        {SELECTED_IMPORT}\n",
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING or __package__:\n    {SELECTED_IMPORT}\n",
        f"from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    {SELECTED_IMPORT}\n",
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    {SELECTED_IMPORT}\n",
    ),
)
def test_every_module_binding_of_a_selected_origin_selects_its_module(binder: str) -> None:
    assert PASSED in _binding_failures(binder, PASS_MODULE)


@pytest.mark.parametrize(
    ("binder", "line"),
    (
        (SELECTED_MODULE + "(X := rwm.RequiredWorkCoordinator)\n", 2),
        (SELECTED_MODULE + "X, Y = rwm.RequiredWorkCoordinator, 1\n", 2),
        (SELECTED_MODULE + "for X in (rwm.RequiredWorkCoordinator,):\n    pass\n", 2),
        (SELECTED_MODULE + "if X := rwm.RequiredWorkCoordinator:\n    pass\n", 2),
        (f"def f():\n    global X\n    {SELECTED_IMPORT} as X\n", 3),
        (SELECTED_MODULE + "def f():\n    global X\n    X = rwm.RequiredWorkCoordinator\n", 4),
        (f"def f():\n    global X\n    {SELECTED_IMPORT} as local\n    X = local\n", 4),
        (f"class K:\n    {SELECTED_IMPORT}\n", 1),
    ),
    ids=("walrus", "tuple", "for", "if-walrus", "global-import", "global-assignment", "global-local-alias", "class-body"),
)
def test_unsupported_bindings_of_a_selected_origin_are_refused(binder: str, line: int) -> None:
    assert f"unsupported binding of a selected origin src/elspeth/web/zz_y.py:{line}" in _binding_failures(binder, "x = 1\n")


@pytest.mark.parametrize("module", ("elspeth.web.required_work", "math", "dataclasses"))
def test_star_import_of_a_selected_module_is_refused(module: str) -> None:
    assert _binding_failures(f"from {module} import *\n", "x = 1\n") == {"star import may reach protected origin src/elspeth/web/zz_y.py:1"}


@pytest.mark.parametrize(
    ("user", "expected"),
    (
        ("mod.RequiredWorkCoordinator = object\n", "selected origin attribute replaced"),
        ("mod.rwm.RequiredWorkCoordinator = object\n", "selected origin attribute replaced"),
        ("setattr(mod.rwm, 'RequiredWorkCoordinator', object)\n", "selected origin reflected replacement"),
        ("unreviewed(mod.rwm.RequiredWorkCoordinator)\n", "selected owner capability passed to unreviewed caller"),
    ),
    ids=("reexport-store", "nested-store", "nested-setattr", "nested-load"),
)
def test_selected_origins_resolve_through_a_module_that_binds_them(user: str, expected: str) -> None:
    failures = _binding_failures(SELECTED_MODULE + SELECTED_IMPORT + "\n", "import elspeth.web.zz_y as mod\n" + user)
    assert f"{expected} src/elspeth/web/zz_user.py:2" in failures


@pytest.mark.parametrize(
    "body",
    (
        f"    try:\n        {SELECTED_IMPORT}\n    except ImportError:\n        return None\n    return RequiredWorkCoordinator\n",
        f"    if c:\n        {SELECTED_IMPORT}\n    return RequiredWorkCoordinator\n",
    ),
    ids=("try", "if"),
)
def test_conditional_local_import_of_a_selected_origin_cannot_escape(body: str) -> None:
    line = 1 + body.count("\n")
    assert f"selected capability escaped by return/yield src/elspeth/web/zz_y.py:{line}" in _binding_failures(
        "def f(c):\n" + body, "x = 1\n"
    )


@pytest.mark.parametrize(
    ("binder", "user"),
    (
        ("import json\n", PASS_MODULE),
        ("import json\n", "import elspeth.web.zz_y as mod\nmod.json = 1\n"),
        (SELECTED_MODULE, "import elspeth.web.zz_y as mod\nreviewed = 1\n"),
        (f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {SELECTED_IMPORT}\n", "x = 1\n"),
        ("for X in (int, str):\n    pass\nA, B = 1, 2\n", PASS_MODULE),
        (f"def f():\n    {SELECTED_IMPORT}\n    return 1\n", PASS_MODULE),
    ),
    ids=("other-module", "other-attribute", "not-passed", "static-only", "ordinary-bindings", "unused-local-import"),
)
def test_unrelated_bindings_select_nothing(binder: str, user: str) -> None:
    assert _binding_failures(binder, user) == set()


LAZY_EXPORT = SELECTED_MODULE + "def __getattr__(name):\n    value = object()\n    globals()[name] = value\n    return value\n"


@pytest.mark.parametrize(
    ("binder", "user", "expected"),
    (
        (LAZY_EXPORT, "x = 1\n", None),
        (
            LAZY_EXPORT.replace("    value =", "    name = 'rwm'\n    value ="),
            "x = 1\n",
            "selected origin mapping replaced src/elspeth/web/zz_y.py:5",
        ),
        (LAZY_EXPORT.replace("__getattr__", "cache"), "x = 1\n", "selected origin mapping replaced src/elspeth/web/zz_y.py:4"),
        (
            LAZY_EXPORT,
            "import elspeth.web.zz_y as mod\nmod.__getattr__('rwm')\n",
            "module attribute hook used directly src/elspeth/web/zz_user.py:2",
        ),
        (LAZY_EXPORT + "__getattr__('rwm')\n", "x = 1\n", "module attribute hook used directly src/elspeth/web/zz_y.py:6"),
    ),
    ids=("cached-export", "rebound-name", "ordinary-function", "outside-call", "own-call"),
)
def test_lazy_export_cache_adds_names_without_replacing_any(binder: str, user: str, expected: str | None) -> None:
    failures = _binding_failures(binder, user)
    if expected is None:
        assert failures == set()
    else:
        assert expected in failures


@pytest.mark.parametrize(
    ("imported", "refused"), (("from vendor import Base", False), (SELECTED_IMPORT + " as Base", True)), ids=("outside", "selected")
)
def test_guarded_builtin_fallback_is_accepted_only_beside_an_unselected_import(imported: str, refused: bool) -> None:
    failures = _binding_failures(f"try:\n    {imported}\nexcept ImportError:\n    Base = object\n", "x = 1\n")
    assert ("selected imported binding has no unique source producer elspeth.web.zz_y:Base" in failures) is refused


@pytest.mark.parametrize(
    ("change", "protected", "closed"),
    (
        (("", ""), "elspeth.other.Origin", True),
        (("", ""), "elspeth.demo.core.Orchestrator", False),
        (("name in _EXPORTS", "name not in _EXPORTS"), "elspeth.other.Origin", False),
        (("import_module('elspeth.demo.core')", "import_module(name)"), "elspeth.other.Origin", False),
        (("), name)", "), 'Impostor')"), "elspeth.other.Origin", False),
    ),
    ids=("unprotected", "protected", "open-names", "open-module", "other-name"),
)
def test_lazy_export_reflection_is_closed_only_for_finite_unprotected_names(change: tuple[str, str], protected: str, closed: bool) -> None:
    units = (
        fencing._parse_source("src/elspeth/demo/__init__.py", fencing._d8_lazy_package_source("elspeth.demo.core").replace(*change)),
        fencing._parse_source("src/elspeth/demo/core.py", "class Orchestrator:\n    pass\n"),
    )
    assert bool(fencing._reserve_finite_export_reflections(units, frozenset({protected}))) is closed


FUTURE_ANNOTATIONS = "from __future__ import annotations\n"


@pytest.mark.parametrize("module", ("async_workers", "app", "process_recovery", "application_finalizers"))
def test_recovery_producer_contract_requires_postponed_annotations(module: str) -> None:
    """A dataclass evaluates its class annotations unless its module postpones them."""
    path = "src/elspeth/web/" + module.replace(".", "/") + ".py"
    sources = _recovery_registration_sources()
    assert _recovery_contract_failures(sources) == []
    assert sources[path].count(FUTURE_ANNOTATIONS) == 1
    changed = sources | {path: sources[path].replace(FUTURE_ANNOTATIONS, "")}
    assert _recovery_contract_failures(changed) == ["recovery producer definition annotations must be postponed"]


@pytest.mark.parametrize("module", sorted({contract.split(":", 1)[0] for contract in provider.CONTRACTS}))
def test_provider_mint_contract_requires_postponed_annotations(module: str) -> None:
    changed = tuple(
        fencing._parse_source(unit.path, unit.source.replace(FUTURE_ANNOTATIONS, "")) if provider._module(unit) == module else unit
        for unit in _provider_mint_units()
    )
    assert provider.provider_mint_local_contracts(changed)[0] == ["provider mint postponed definition contract changed " + module]


def test_web_permit_start_and_failed_stage_keep_the_original_authority() -> None:
    [unit] = _source_units(("src/elspeth/web/execution/service.py",))
    stage = fencing._reserve_node_at(unit, "_stage_web_payloads")
    guard = stage.body[-2]
    assert isinstance(guard, ast.If)
    assert ast.unparse(guard.test) == "permit.run_id != run_id"
    assert isinstance(guard.body[0], ast.Raise)
    assert (
        ast.unparse(stage.body[-1]) == "return stage_for_permit(db, root=root, permit=permit, expected_blobs=expected_blobs, policy=policy)"
    )
    dispose = fencing._reserve_node_at(unit, "_dispose_failed_web_stage")
    assert ast.unparse(dispose.body[1]) == "pre_effect_guard()"
    [decision] = [stmt for stmt in dispose.body if isinstance(stmt, ast.Assign) and ast.unparse(stmt.targets[0]) == "decision"]
    assert (
        ast.unparse(decision.value)
        == "cancellation_for_permit(stage.db, root=stage.store.binding.root, permit=permit, policy=stage.store.policy)"
    )
    start = dispose.body.index(decision)
    identity, mode, _, materialize, success = dispose.body[start + 1 :]
    assert (
        isinstance(identity, ast.If)
        and ast.unparse(identity.test) == "decision.staging != stage.store.authority or decision.binding != stage.store.binding"
    )
    assert len(identity.body) == 1 and isinstance(identity.body[0], ast.Raise)
    assert isinstance(mode, ast.If) and ast.unparse(mode.test) == "decision.mode is not PayloadRunMode.CANCELLED"
    assert [ast.unparse(stmt) for stmt in mode.body] == ["return False"]
    assert isinstance(materialize, ast.Expr) and isinstance(materialize.value, ast.Call)
    call = materialize.value
    assert ast.unparse(call.func) == "RecorderFactory(stage.db).run_lifecycle.materialize_cancelled_permit"
    assert ast.unparse(call.args[0]) == "permit"
    assert {kw.arg: ast.unparse(kw.value) for kw in call.keywords} == {
        "payload_admission": "decision",
        "openrouter_catalog_sha256": "envelope.openrouter_catalog_sha256",
        "openrouter_catalog_source": "envelope.openrouter_catalog_source",
        "initiated_by_user_id": "user_id",
        "auth_provider_type": "auth_provider_type",
        "web_plugin_policy_evidence": "replace(evidence, admission_decision=admission_decision) if evidence is not None else None",
        "pre_effect_guard": "pre_effect_guard",
    }
    assert ast.unparse(success) == "return True"
