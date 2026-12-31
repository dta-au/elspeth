"""Finite sink reserve facts and adversarial read-dependency controls."""

import ast
import hashlib
from collections import Counter
from pathlib import Path

import pytest

from elspeth_lints.core.ast_dump import stable_ast_dump
from tests.unit.architecture import test_web_landscape_mutation_fencing as fencing

ROOT = Path(__file__).parents[3]
COORDINATOR = "src/elspeth/engine/executors/sink_effects.py"
READ_HELPER = "src/elspeth/engine/executors/sink_disposition_reason.py"
READ_ORIGIN = "elspeth.engine.executors.sink_disposition_reason.resolve_sink_disposition_reason"
WEB = "src/elspeth/web/execution/service.py"
INITIAL = "src/elspeth/engine/orchestrator/run_lifecycle.py"
RESUME = "src/elspeth/engine/orchestrator/resume.py"
EXPORT = "src/elspeth/engine/orchestrator/audit_export_effects.py"
SOURCE_PATHS = (
    "src/elspeth/core/landscape/factory.py",
    "src/elspeth/core/landscape/execution_repository.py",
    "src/elspeth/core/landscape/execution/__init__.py",
    "src/elspeth/core/landscape/execution/sink_effects.py",
    "src/elspeth/core/landscape/execution/sink_effect_reservation.py",
    COORDINATOR,
    "src/elspeth/engine/executors/sink.py",
    EXPORT,
    "src/elspeth/contracts/sink_effects.py",
    "src/elspeth/web/required_work.py",
    "src/elspeth/engine/orchestrator/sink_flush.py",
    "src/elspeth/engine/orchestrator/export.py",
    "src/elspeth/core/payload_store.py",
    "src/elspeth/engine/orchestrator/authority_guard.py",
    "src/elspeth/web/coordination/lifecycle.py",
    "src/elspeth/web/coordination/repository.py",
    WEB,
    INITIAL,
    RESUME,
    "src/elspeth/core/payload_ledger/runtime.py",
    "src/elspeth/core/payload_ledger/permit.py",
    "src/elspeth/core/landscape/execution/result_payloads.py",
    "src/elspeth/engine/orchestrator/export_renewal.py",
    READ_HELPER,
)


@pytest.fixture(scope="module")
def sink_units() -> tuple[fencing.SourceUnit, ...]:
    return tuple(fencing._parse_source(path, (ROOT / path).read_text()) for path in SOURCE_PATHS)


def _changed_unit(units: tuple[fencing.SourceUnit, ...], path: str, before: str, after: str) -> tuple[fencing.SourceUnit, ...]:
    original = next(unit for unit in units if unit.path == path)
    assert original.source.count(before) == 1
    changed = fencing._parse_source(path, original.source.replace(before, after))
    return tuple(changed if unit.path == path else unit for unit in units)


def test_actual_sink_receipt_retains_only_its_three_non_web_reserve_calls(sink_units: tuple[fencing.SourceUnit, ...]) -> None:
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(sink_units)
    assert failures == []
    calls = Counter(
        (unit.path, ast.unparse(node.func.value))
        for unit in sink_units
        for node in ast.walk(unit.tree)
        if isinstance(node, ast.Call) and (unit.path, id(node)) in receipt["reserve_calls"]
    )
    assert calls == {
        (COORDINATOR, "self._effects"): 1,
        ("src/elspeth/core/landscape/execution/sink_effects.py", "self._reservation"): 2,
    }
    assert receipt["read_dependency_origins"] == frozenset({READ_ORIGIN})


@pytest.mark.parametrize(
    ("path", "before", "after"),
    (
        (WEB, "payload_store = FilesystemPayloadStore.open_existing(binding)", "payload_store = FilesystemPayloadStore(root)"),
        (WEB, "payload_store = payload_context.store", "payload_store = payload_context.store\n                payload_store = other"),
        (WEB, "return stage_for_permit(db, root=root", "return stage_for_permit(db, root=other"),
        (WEB, "from elspeth.core.payload_ledger.permit import", "from foreign.permit import"),
        (WEB, "binding = require_ready_payload_root(landscape_db, root)", "binding = other"),
        (WEB, "payload_context=payload_context,", "payload_context=None,"),
        (WEB, "payload_policy=payload_policy,", "payload_policy=other,"),
        (INITIAL, "factory = RecorderFactory(self._db, payload_store=active)", "factory = header_factory"),
        (INITIAL, "factory = header_factory", "factory = other"),
        (
            INITIAL,
            "payload_store = payload_context.activate(token=coordination_token,",
            "payload_store = payload_context.activate(token=other,",
        ),
        (RESUME, "payload_store = RunPayloadStore.resume(", "payload_store = other.resume("),
        (RESUME, "active.authority.token != coordination_token", "False"),
        (EXPORT, "check_coordination_latch=check_export_authority", "check_coordination_latch=None"),
        (COORDINATOR, "hold_sink_member(store, durable)", "hold_sink_member(store, other)"),
        ("src/elspeth/web/coordination/repository.py", "composer_job=True,", "composer_job=False,"),
    ),
)
def test_sink_receipt_requires_exact_staged_or_resumed_store_and_authority(
    sink_units: tuple[fencing.SourceUnit, ...], path: str, before: str, after: str
) -> None:
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(_changed_unit(sink_units, path, before, after))
    assert failures and not receipt


@pytest.mark.parametrize("fault", ["conditional-import", "late-import", "foreign-import", "call-in-handler"])
def test_export_effect_import_must_dominate_publication_in_its_cleanup_body(sink_units: tuple[fencing.SourceUnit, ...], fault: str) -> None:
    path = "src/elspeth/engine/orchestrator/export.py"
    original = next(unit for unit in sink_units if unit.path == path)
    changed = fencing._parse_source(path, original.source)
    cleanup = fencing._reserve_node_at(changed, "export_landscape").body[-1]
    assert isinstance(cleanup, ast.Try)
    supplier = next(
        node
        for node in cleanup.body
        if isinstance(node, ast.ImportFrom) and node.module == "elspeth.engine.orchestrator.audit_export_effects"
    )
    effect = cleanup.body[-1]
    assert (
        isinstance(effect, ast.Expr)
        and isinstance(effect.value, ast.Call)
        and ast.unparse(effect.value.func) == "execute_audit_export_effect"
    )
    if fault == "conditional-import":
        cleanup.body[cleanup.body.index(supplier)] = ast.If(test=ast.Name("condition", ast.Load()), body=[supplier], orelse=[])
    elif fault == "late-import":
        cleanup.body.remove(supplier)
        cleanup.body.append(supplier)
    elif fault == "foreign-import":
        supplier.module = "foreign.effects"
    else:
        cleanup.body.remove(effect)
        cleanup.handlers[0].body.insert(0, effect)
    changed = fencing._parse_source(path, ast.unparse(ast.fix_missing_locations(changed.tree)))
    units = tuple(changed if unit.path == path else unit for unit in sink_units)
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(units)
    expected = (
        "sink-effect normal executor import or binding changed"
        if fault in {"conditional-import", "foreign-import"}
        else "sink-effect normal callback transfer changed"
    )
    assert failures == [expected + " execute_audit_export_effect"]


@pytest.mark.parametrize(
    ("path", "before", "after", "expected"),
    (
        (
            "src/elspeth/engine/executors/sink.py",
            "bind_original_headers=sink.bind_original_header_contract",
            "bind_original_headers=foreign",
            "sink-effect original-header supplier changed _write_primary_effect",
        ),
        (
            "src/elspeth/engine/executors/sink.py",
            "if ctx.run_mode is RunMode.LIVE and failsink.needs_resume_field_resolution",
            "if failsink.needs_resume_field_resolution",
            "sink-effect original-header supplier changed _publish_fallback_effect",
        ),
        (
            "src/elspeth/engine/orchestrator/audit_export_effects.py",
            "coordinator = SinkEffectCoordinator(",
            "coordinator = SinkEffectCoordinator(bind_original_headers=foreign,",
            "sink-effect audit export request construction or transfer changed",
        ),
    ),
)
def test_sink_receipt_refuses_replaced_or_misrouted_header_binder(
    sink_units: tuple[fencing.SourceUnit, ...], path: str, before: str, after: str, expected: str
) -> None:
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(_changed_unit(sink_units, path, before, after))
    assert failures == [expected]


@pytest.mark.parametrize(
    ("before", "after"),
    (
        ("self._effects.reserve(request.reservation, coordination_token=coordination_token)", "foreign.reserve(request.reservation)"),
        (
            "reservation = self._effects.reserve(request.reservation, coordination_token=coordination_token)",
            "reservation = self._effects.reserve(request.reservation, coordination_token=foreign)",
        ),
        ("effect.state is not SinkEffectState.FINALIZED or not durable_members", "not durable_members"),
        ("len(token_ids) != len(durable_members) or", "False or"),
        ("[member.ordinal for member in durable_members] != list(range(len(durable_members)))", "False"),
        (
            'if compute_pipeline_membership_hash(members) != effect.membership_or_manifest_hash:\n            raise LandscapeRecordError("sink routing context does not bind the original effect membership")',
            'if False:\n            raise LandscapeRecordError("sink routing context does not bind the original effect membership")',
        ),
        ("hydrated = self._hydrate_member(durable)", "foreign(self._factory)\n                hydrated = self._hydrate_member(durable)"),
    ),
    ids=("foreign-reserve", "foreign-fence", "nonfinalized", "duplicate-members", "sparse-ordinals", "membership-hash", "factory-escape"),
)
def test_sink_receipt_refuses_changed_authority_or_membership(sink_units: tuple[fencing.SourceUnit, ...], before: str, after: str) -> None:
    changed = _changed_unit(sink_units, COORDINATOR, before, after)
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(changed)
    assert failures == ["sink-effect owner source shape changed SinkEffectCoordinator"]


@pytest.mark.parametrize(
    ("module", "owner", "before", "after"),
    (
        (
            "execution_repository",
            "ExecutionRepository",
            "settle_on(conn, self._payload_store, sites, prior=True)",
            "settle_on(conn, self._payload_store, sites, prior=False)",
        ),
        (
            "execution/sink_effect_reservation",
            "SinkEffectReservation",
            "existing=_member_payloads(prior.values())",
            "existing=()",
        ),
        *(
            (
                "execution/sink_effects",
                "SinkEffectRepository",
                f"self._reservation.reserve({request}, coordination_token=coordination_token)",
                f"self._reservation.reserve({request}, coordination_token=other)",
            )
            for request in ("request", "built")
        ),
    ),
)
def test_sink_receipt_binds_prior_evidence_and_both_reserve_delegations(
    sink_units: tuple[fencing.SourceUnit, ...], module: str, owner: str, before: str, after: str
) -> None:
    changed = _changed_unit(sink_units, f"src/elspeth/core/landscape/{module}.py", before, after)
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(changed)
    assert failures == [f"sink-effect owner source shape changed {owner}"]
    assert not receipt


FRESH_CALL = "                result = sink.reconcile_fresh_member_effect(plan, member, effect_input, attempt_ctx)\n"


def _failures_with_accepted_digest(changed: tuple[fencing.SourceUnit, ...], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    owner = fencing._reserve_node_at(next(unit for unit in changed if unit.path == COORDINATOR), "SinkEffectCoordinator")
    digest = hashlib.sha256(stable_ast_dump(owner).encode()).hexdigest()
    monkeypatch.setitem(fencing._reserve_SINK_OWNER_DIGESTS, "SinkEffectCoordinator", digest)
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(changed)
    return failures


@pytest.mark.parametrize(
    ("planted", "expected"),
    (
        ("", None),
        ("                call = sink.reconcile_fresh_member_effect\n", "repository or sink use changed _reconcile_member"),
        ("                self._effects.reserve(None)\n", "repository or sink use changed _reconcile_member"),
        ("                lost = self._effects.mark_response_lost\n", "repository or sink use changed _reconcile_member"),
        ('                lost = getattr(self._effects, "mark_response_lost")\n', "repository or sink use changed _reconcile_member"),
        ("                self._factory.execution.complete_operation(None)\n", "repository or sink use changed _reconcile_member"),
        ("                sink.reconcile_member_effect = sink.reconcile_fresh_member_effect\n", "member is replaced _reconcile_member"),
        ("                self._effects = foreign\n", "member is replaced _reconcile_member"),
        ("                sink = foreign\n", "receiver is aliased or replaced _reconcile_member"),
        ("                owner = self\n", "receiver is aliased or replaced _reconcile_member"),
        ("                self.__dict__['_effects'].finalize(None)\n", "namespace is read _reconcile_member"),
        ("                self.__getattribute__('_effects').finalize(None)\n", "namespace is read _reconcile_member"),
        ("                helper(sink)\n", "repository or sink use changed _reconcile_member"),
        ("                helper(target=sink)\n", "repository or sink use changed _reconcile_member"),
    ),
    ids=(
        "unchanged",
        "sink-callable-alias",
        "repository-write",
        "repository-callable-alias",
        "reflected-callable-alias",
        "factory-write",
        "sink-member-replacement",
        "repository-replacement",
        "sink-rebinding",
        "owner-alias",
        "namespace-lookup",
        "attribute-lookup",
        "sink-argument",
        "sink-keyword-argument",
    ),
)
def test_sink_receipt_checks_coordinator_uses_after_its_digest_is_accepted(
    sink_units: tuple[fencing.SourceUnit, ...], planted: str, expected: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = _changed_unit(sink_units, COORDINATOR, FRESH_CALL, planted + FRESH_CALL)
    failures = _failures_with_accepted_digest(changed, monkeypatch)
    assert failures == ([] if expected is None else [f"sink-effect coordinator {expected}"])


@pytest.mark.parametrize("member", ("factory.execution", "factory.execution.sink_effects"))
def test_sink_receipt_refuses_a_second_repository_member(
    sink_units: tuple[fencing.SourceUnit, ...], member: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = "        self._effects = factory.execution.sink_effects\n"
    changed = _changed_unit(sink_units, COORDINATOR, kept, f"{kept}        self._second = {member}\n")
    changed = _changed_unit(changed, COORDINATOR, FRESH_CALL, "                self._second.finalize(None)\n" + FRESH_CALL)
    assert _failures_with_accepted_digest(changed, monkeypatch) == ["sink-effect coordinator members changed"]


@pytest.mark.parametrize(
    ("before", "after"),
    (
        ("type(state) is not NodeStateCompleted", "False"),
        ("len(decisive) != 1", "len(decisive) < 1"),
        ("item.row_id != row_id", "False"),
        ("state.input_hash != row_hash", "False"),
        ('config["routes"][edge.label] != item.pending_sink_name', "False"),
        ("factory.payload_store.retrieve(event.reason_ref) != reason_bytes", "False"),
        ("    candidates = []", "    factory.execution.sink_effects.reserve(None)\n    candidates = []"),
        ("from elspeth.contracts.audit import NodeStateCompleted", "from foreign.audit import NodeStateCompleted"),
        ("    candidates = []", "    resolve_sink_disposition_reason = foreign\n    candidates = []"),
    ),
    ids=(
        "nominal-completed",
        "ambiguous-gates",
        "foreign-row",
        "row-hash",
        "sink-identity",
        "payload-custody",
        "write",
        "import",
        "rebind",
    ),
)
def test_sink_receipt_refuses_changed_read_helper(sink_units: tuple[fencing.SourceUnit, ...], before: str, after: str) -> None:
    changed = _changed_unit(sink_units, READ_HELPER, before, after)
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(changed)
    assert failures == ["sink-effect read dependency source changed " + READ_HELPER]


def test_sink_receipt_requires_its_read_helper_source(sink_units: tuple[fencing.SourceUnit, ...]) -> None:
    failures, _ = fencing._reserve_sink_effect_disjoint_receipts(tuple(unit for unit in sink_units if unit.path != READ_HELPER))
    assert failures == ["sink-effect read dependency source missing " + READ_HELPER]


@pytest.mark.parametrize(
    "mutation",
    (
        "from elspeth.engine.executors import sink_disposition_reason as reasons\ndef corrupt():\n reasons.resolve_sink_disposition_reason = foreign\n",
        "from elspeth.engine.executors.sink_disposition_reason import resolve_sink_disposition_reason as resolve\ndef corrupt():\n resolve.__code__ = foreign.__code__\n",
        "import elspeth.engine.executors.sink_disposition_reason as reasons\ndef corrupt():\n setattr(reasons, 'resolve_sink_disposition_reason', foreign)\n",
    ),
    ids=("module-alias", "callable-alias", "reflection"),
)
def test_common_origin_proof_refuses_read_helper_replacement(sink_units: tuple[fencing.SourceUnit, ...], mutation: str) -> None:
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(sink_units)
    assert failures == []
    sibling = fencing._parse_source("src/elspeth/sink_read_adversary.py", mutation)
    failures = fencing._reserve_selected_origin_effect_failures((*sink_units, sibling), receipt["read_dependency_origins"])
    assert any(sibling.path in failure for failure in failures), failures


@pytest.mark.parametrize(
    "source",
    (
        "from elspeth.core.payload_ledger import permit as p\np.stage_for_permit = other",
        "from elspeth.core.landscape.execution import result_payloads as records\nrecords.hold_sink_member = other",
        "from elspeth.core.payload_ledger.runtime import RunPayloadContext as context\ncontext.activate = other",
        "from elspeth.engine.orchestrator.export_renewal import ExportRenewal as renewal\nrenewal.reserve = other",
    ),
)
def test_common_origin_proof_refuses_payload_issuer_replacement(sink_units: tuple[fencing.SourceUnit, ...], source: str) -> None:
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(sink_units)
    assert failures == []
    sibling = fencing._parse_source("src/elspeth/sink_payload_replacement.py", source)
    failures = fencing._reserve_selected_origin_effect_failures((*sink_units, sibling), receipt["store_origins"])
    assert any(sibling.path in failure for failure in failures), failures


def test_common_origin_proof_allows_unchanged_read_helper_imports(sink_units: tuple[fencing.SourceUnit, ...]) -> None:
    failures, receipt = fencing._reserve_sink_effect_disjoint_receipts(sink_units)
    assert failures == []
    sibling = fencing._parse_source(
        "src/elspeth/sink_read_adversary.py",
        "from elspeth.engine.executors import sink_disposition_reason as reasons\n"
        "from elspeth.engine.executors.sink_disposition_reason import resolve_sink_disposition_reason as resolve\n"
        "def harmless():\n return 'ordinary unrelated value'\n",
    )
    failures = fencing._reserve_selected_origin_effect_failures((*sink_units, sibling), receipt["read_dependency_origins"])
    assert not any(sibling.path in failure for failure in failures), failures


def test_wait_checks_heartbeat_and_revalidates_both_sides_of_renewal(sink_units: tuple[fencing.SourceUnit, ...]) -> None:
    coordinator = next(unit for unit in sink_units if unit.path == COORDINATOR)
    commit = fencing._reserve_node_at(coordinator, "SinkEffectCoordinator._commit")
    [dispatch] = [n for n in ast.walk(coordinator.tree) if isinstance(n, ast.Call) and ast.unparse(n.func) == "self._commit"]
    assert ast.unparse(dispatch.args[4]) == "heartbeat"
    [wait] = [node for node in commit.body if isinstance(node, ast.FunctionDef) and node.name == "check_wait"]
    expected = ast.parse("""
heartbeat.check_and_raise()
if acquired:
    self._guard_external_effect()
    heartbeat.refresh_and_check(coordination_token=coordination_token)
    self._guard_external_effect()
    return
now = self._clock.monotonic()
if next_authority_check is None or now >= next_authority_check:
    self._guard_external_effect()
    next_authority_check = now + 1.0
""")
    assert isinstance(wait.body[0], ast.Nonlocal)
    assert [ast.dump(node) for node in wait.body[1:5]] == [ast.dump(node) for node in expected.body]
    [guard] = [
        node
        for node in ast.walk(commit)
        if isinstance(node, ast.With) and any(ast.unparse(i) == "guard_publication_wait(check_wait)" for i in node.items)
    ]
    assert [ast.unparse(stmt) for stmt in guard.body] == ["result = sink.commit_effect(plan, ctx)"]
    parent = next(fencing._ancestors(guard))
    assert isinstance(parent, ast.Try)
    assert parent is commit.body[-5] and parent.body[0] is guard
    assert not any(isinstance(n, ast.Return) for stmt in commit.body[-5:-2] for n in ast.walk(stmt))
    assert ast.unparse(ast.Module(body=commit.body[-2:], type_ignores=[])) == ast.unparse(
        ast.parse("""
self._record_returned(attempt, attempt_result, heartbeat, coordination_token=coordination_token, input_kind=plan.input_kind)
return result, attempt.attempt_id
""")
    )
    # Every commit supplies its heartbeat. Input kind affects only the subsequent export check.
    record = fencing._reserve_node_at(coordinator, "SinkEffectCoordinator._record_returned")
    attempt = record.body[1]
    assert isinstance(attempt, ast.Try)
    assert ast.unparse(ast.Module(body=attempt.body, type_ignores=[])) == ast.unparse(
        ast.parse("""
if heartbeat is not None:
    try:
        heartbeat.refresh_and_check(coordination_token=coordination_token)
    except BaseException:
        self._effects.mark_response_lost(attempt.attempt_id, coordination_token=coordination_token, member_timing=result.member_timing)
        raise
if input_kind is not None:
    self._guard_export_result(input_kind)
return self._effects.record_attempt_result(result, coordination_token=coordination_token)
""")
    )
    refresh = fencing._reserve_node_at(coordinator, "_SinkEffectLeaseHeartbeat.refresh_and_check")
    assert list(map(ast.unparse, refresh.body[1:])) == [
        "self.check_and_raise()",
        "self._renew(coordination_token, background=False)",
        "self.check_and_raise()",
    ]
