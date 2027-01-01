"""New engine callers must retain the typed work-admission boundary.

The checker permits additional correctly typed callers. It checks direct
calls and import aliases, not dynamic dispatch or arbitrary value aliases.
Mypy checks callers of the typed verbs; this gate checks their implementation
and the permit constructor, which Python's type system cannot make private.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
ENGINE = ROOT / "src/elspeth/engine"
SOURCE = ROOT / "src/elspeth"


def _violations(tree: ast.Module, path: str, *, engine_verbs: bool = True) -> list[str]:
    permit_names = {"AdmissionPermit"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "elspeth.engine.admission":
            permit_names.update(alias.asname or alias.name for alias in node.names if alias.name == "AdmissionPermit")

    def is_permit(node: ast.expr | None) -> bool:
        return (
            (isinstance(node, ast.Name) and node.id in permit_names)
            or (isinstance(node, ast.Attribute) and node.attr == "AdmissionPermit")
            or (isinstance(node, ast.Constant) and node.value in permit_names)
        )

    violations: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            if any(is_permit(base) for base in node.bases):
                violations.append(f"{node.name}: permit subclass")
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            function = self.functions[-1] if self.functions else None
            name = function.name if function is not None else "<module>"
            if is_permit(node.func) and (path != "admission.py" or name != "admit_work"):
                violations.append(f"{name}: permit construction")
            verb = None
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"process", "claim_ready", "runtime_preflight"}:
                verb = node.func.attr
            if isinstance(node.func, ast.Attribute) and node.func.attr == "accept" and ast.unparse(node.func.value) == "batch_runtime":
                verb = "batch accept"
            # Advancing a held iterator is a source advance wherever it is
            # written. Taking the first element of a fresh ``iter(...)`` or of
            # a generator expression is a lookup, not an advance.
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "next"
                and node.args
                and not isinstance(node.args[0], ast.GeneratorExp)
                and not (isinstance(node.args[0], ast.Call) and isinstance(node.args[0].func, ast.Name) and node.args[0].func.id == "iter")
            ):
                verb = "source advance"
            if engine_verbs and verb is not None:
                args = [] if function is None else [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
                if not any(is_permit(arg.annotation) for arg in args):
                    violations.append(f"{name}: {verb} without typed permit")
            self.generic_visit(node)

    Visitor().visit(tree)
    return violations


def test_engine_admission_verbs_require_permits() -> None:
    findings = {}
    saw_gate = False
    for parsed in iter_gate_sources(SOURCE):
        in_engine = parsed.path.is_relative_to(ENGINE)
        relative = parsed.path.relative_to(ENGINE if in_engine else SOURCE).as_posix()
        saw_gate |= in_engine and relative == "admission.py"
        found = _violations(parsed.tree, relative, engine_verbs=in_engine)
        if found:
            findings[relative] = found
    assert saw_gate, "admission module must be scanned"
    assert findings == {}


@pytest.mark.parametrize("verb", ["plugin.process(rows, ctx)", "scheduler.claim_ready()", "plugin.runtime_preflight(ctx)", "next(rows)"])
def test_admission_gate_rejects_untyped_new_callers(verb: str) -> None:
    tree = ast.parse(f"def added(rows, ctx):\n    return {verb}\n")
    assert _violations(tree, "orchestrator/source_iteration.py")
    assert _violations(tree, "added.py")


@pytest.mark.parametrize("lookup", ["next(iter(mapping.values()))", "next((item for item in items if item.ok), None)"])
def test_admission_gate_accepts_a_first_element_lookup(lookup: str) -> None:
    tree = ast.parse(f"def added(mapping, items):\n    return {lookup}\n")
    assert _violations(tree, "added.py") == []


def test_admission_gate_accepts_an_additional_typed_caller() -> None:
    tree = ast.parse(
        "from elspeth.engine.admission import AdmissionPermit as Permit\n"
        "def added(permit: Permit, plugin, rows, ctx):\n"
        "    permit.consume()\n"
        "    return plugin.process(rows, ctx)\n"
    )
    assert _violations(tree, "added.py") == []


@pytest.mark.parametrize("expression", ["AdmissionPermit()", "admission.AdmissionPermit()", "Permit()"])
def test_only_the_gate_constructs_permits(expression: str) -> None:
    tree = ast.parse(f"from elspeth.engine.admission import AdmissionPermit as Permit\ndef added():\n    return {expression}\n")
    assert _violations(tree, "added.py") == ["added: permit construction"]


# Wait loops that raise when the signal is set. They never skip work on it, so
# a wrong answer there is loud; they predate the shared reader. Keys are
# (engine-relative path, enclosing function), never line numbers.
_RAISING_WAIT_LOOPS = frozenset(
    {
        ("batch_adapter.py", "_wait_for"),
        ("orchestrator/leader_follower_drain.py", "wait_for_peer_leases"),
        ("orchestrator/leader_follower_drain.py", "drain_pending_sink_work"),
        ("executors/sink_effects.py", "_check_wait_interruptions"),
    }
)


def _raw_shutdown_reads(tree: ast.Module, path: str) -> list[str]:
    """Direct ``is_set()`` reads of a shutdown signal outside the shared reader."""
    found: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Attribute) and node.func.attr == "is_set":
                receiver = node.func.value
                name = receiver.attr if isinstance(receiver, ast.Attribute) else receiver.id if isinstance(receiver, ast.Name) else ""
                function = self.functions[-1] if self.functions else "<module>"
                if (name.endswith("shutdown_event") or name == "active_event") and (path, function) not in _RAISING_WAIT_LOOPS:
                    found.append(f"{function}: raw shutdown read")
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def test_engine_reads_the_shutdown_signal_through_the_shared_reader() -> None:
    """A stop decision goes through ``shutdown_requested``, which refuses a non-boolean answer."""
    findings = {}
    reader_seen = False
    for parsed in iter_gate_sources(ENGINE):
        relative = parsed.path.relative_to(ENGINE).as_posix()
        if relative == "admission.py":
            reader_seen = any(isinstance(node, ast.FunctionDef) and node.name == "shutdown_requested" for node in parsed.tree.body)
            continue
        found = _raw_shutdown_reads(parsed.tree, relative)
        if found:
            findings[relative] = found
    assert reader_seen, "the shared reader must exist in the admission module"
    assert findings == {}


@pytest.mark.parametrize(
    "read",
    ["ctx.shutdown_event.is_set()", "shutdown_event.is_set()", "self._shutdown_event.is_set()", "active_event.is_set()"],
)
def test_shutdown_read_gate_rejects_a_raw_read(read: str) -> None:
    tree = ast.parse(f"def added(self, ctx, shutdown_event, active_event):\n    return {read}\n")
    assert _raw_shutdown_reads(tree, "added.py") == ["added: raw shutdown read"]


def test_shutdown_read_gate_accepts_the_shared_reader_and_other_events() -> None:
    tree = ast.parse(
        "from elspeth.engine.admission import shutdown_requested\n"
        "def added(self, ctx):\n"
        "    return shutdown_requested(ctx.shutdown_event) or self._fatal_event.is_set()\n"
    )
    assert _raw_shutdown_reads(tree, "added.py") == []


# ---------------------------------------------------------------------------
# Every place a stop turns work away reports it, or is on a closed list
# ---------------------------------------------------------------------------
#
# A run ends interrupted only on the prevented-work record, and nothing
# downstream re-reads the stop signal to make up for a site that forgot to
# write it. So each stop site either reports in the branch the stop takes, or
# is listed here with the reason it need not. Keys are (engine-relative path,
# enclosing function, kind) with an exact count, never line numbers.

_REPORTERS = frozenset(
    {
        "record",
        "record_work_prevented",
        "_record_work_left_behind",
        "_record_cut_end_of_input_pass",
        "_preserve_unstarted_claim",
        "_return_claim_undecided",
    }
)
_STOP_READERS = frozenset({"shutdown_requested", "source_shutdown_requested", "user_stop_requested"})
_SHUTDOWN_SIGNALS = frozenset({"GracefulShutdownError", "interrupted_run"})
_REFUSALS = frozenset({"WorkAdmissionRefused", "LockWaitStopped"})
_SHUTDOWN_FACTORIES = frozenset({"_make_shutdown_error", "make_shutdown_error"})

_INSIDE_INTAKE = "inside the intake pass: its caller ends the pass, and the pass boundary records"
_CALLER_CHECKED = "caller-checked: the buffer stays and the caller's next stop check records"
_RAISES_REFUSAL = "raises the refusal to a handler that records"
_CLAIM_DECIDES = "the claimed row is decided or handed back by its own claim, which records a hand-back"
_FACTORY_RECORDS = "raises the signal its factory built; the factory records"
_ON_THE_RECORD = "raised on the record its caller read"
_ENTRY_SKIP = "skips an optional sweep; the loop's later check records owed work"
_CALLERS_ARE_SITES = "builds the signal for its callers; each call of it is a site of its own"
_OUTSIDE_THE_ROWS = "a lock wait stopped outside the row loop, whose own handler records: no row is in hand and no processor is in reach"
_LEAVES_THE_RUN = "a joined worker leaves: its row goes back to the run, which it neither ends nor records"
_BEFORE_ANY_ROW = "whole-run refusal before any row is admitted (named exception: no processor exists yet)"

_UNREPORTED_STOP_SITES: dict[tuple[str, str, str], tuple[int, str]] = {
    ("barrier_coordination.py", "_close_pending_empty_collector_groups", "stop check"): (1, _INSIDE_INTAKE),
    ("barrier_coordination.py", "_fire_ready_aggregation", "stop check"): (3, _INSIDE_INTAKE),
    ("barrier_coordination.py", "_flush_restored_collector_groups", "stop check"): (1, _INSIDE_INTAKE),
    ("barrier_coordination.py", "_replay_group_losses", "stop check"): (2, _INSIDE_INTAKE),
    ("executors/collector.py", "flush_restored_complete_groups", "stop check"): (1, _INSIDE_INTAKE),
    ("executors/collector.py", "_close_group", "permit refused"): (1, _INSIDE_INTAKE),
    ("executors/aggregation.py", "execute_flush", "permit refused"): (1, _CALLER_CHECKED),
    ("orchestrator/aggregation.py", "check_aggregation_timeouts", "stop check"): (1, _CALLER_CHECKED),
    # Before each node and after adopting continuations from a prior node.
    ("orchestrator/aggregation.py", "flush_remaining_aggregation_buffers", "stop check"): (2, _CALLER_CHECKED),
    ("processor.py", "handle_timeout_flush", "refusal handler"): (1, _CALLER_CHECKED),
    ("orchestrator/source_iteration.py", "_advance_for_context", "permit refused"): (1, _RAISES_REFUSAL),
    ("orchestrator/source_iteration.py", "admit_source_advance", "permit refused"): (1, _RAISES_REFUSAL),
    ("orchestrator/source_iteration.py", "check_snapshot_advance", "stop check"): (1, _RAISES_REFUSAL),
    ("orchestrator/source_iteration.py", "_source_iter", "refusal handler"): (1, _RAISES_REFUSAL),
    ("orchestrator/source_snapshot.py", "capture_source_snapshot_rows", "permit refused"): (1, _RAISES_REFUSAL),
    ("executors/transform.py", "execute_transform", "permit refused"): (1, _CLAIM_DECIDES),
    # Asks whose stop it is before the row's returned error is recorded.
    ("executors/transform.py", "execute_transform", "stop check"): (1, _CLAIM_DECIDES),
    ("processor.py", "_execute_transform_with_retry", "stop check"): (1, _CLAIM_DECIDES),
    ("token_traversal.py", "process_single_token", "stop check"): (1, _CLAIM_DECIDES),
    ("executors/sink_effects.py", "_check_wait_interruptions", "shutdown raise"): (1, _FACTORY_RECORDS),
    ("orchestrator/leader_follower_drain.py", "_raise_if_the_leader_must_end", "stop check"): (1, _FACTORY_RECORDS),
    ("orchestrator/leader_follower_drain.py", "_raise_if_the_leader_must_end", "shutdown raise"): (1, _FACTORY_RECORDS),
    ("orchestrator/leader_follower_drain.py", "drain_pending_sink_work", "shutdown raise"): (1, _FACTORY_RECORDS),
    ("orchestrator/leader_follower_drain.py", "wait_for_peer_leases", "shutdown raise"): (1, _FACTORY_RECORDS),
    ("orchestrator/sink_flush.py", "write_pending_to_sinks", "stop check"): (1, _FACTORY_RECORDS),
    ("orchestrator/sink_flush.py", "flush_and_write_sinks", "shutdown raise"): (1, _ON_THE_RECORD),
    ("orchestrator/resume.py", "run_resume_processing_loop", "stop check"): (1, _ENTRY_SKIP),
    ("orchestrator/run_state.py", "interrupted_run", "shutdown signal built"): (2, _CALLERS_ARE_SITES),
    # A worker that leaves the run, or the export of a run that has ended: the wait that a Ctrl-C cut is that Ctrl-C.
    ("orchestrator/shutdown.py", "interrupt_context", "refusal handler"): (1, _LEAVES_THE_RUN),
    ("orchestrator/run_finalization.py", "cleanup_after_the_end", "refusal handler"): (1, _OUTSIDE_THE_ROWS),
    ("orchestrator/run_finalization.py", "may_be_left_open", "refusal handler"): (1, _OUTSIDE_THE_ROWS),
    ("orchestrator/follower.py", "_run_bound", "refusal handler"): (1, _LEAVES_THE_RUN),
    ("orchestrator/run_lifecycle.py", "run", "shutdown signal built"): (1, _OUTSIDE_THE_ROWS),
    ("orchestrator/resume.py", "resume", "shutdown signal built"): (1, _OUTSIDE_THE_ROWS),
    ("orchestrator/resume.py", "reconstruct_resume_state", "shutdown signal built"): (1, _OUTSIDE_THE_ROWS),
    ("orchestrator/runtime_preflight.py", "check_admission", "permit refused"): (1, _BEFORE_ANY_ROW),
    ("orchestrator/runtime_preflight.py", "check_admission", "shutdown raise"): (1, _BEFORE_ANY_ROW),
    ("orchestrator/runtime_preflight.py", "run_transform_runtime_preflights", "shutdown raise"): (1, _BEFORE_ANY_ROW),
}


def _called_name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _reports(nodes: list[ast.stmt]) -> bool:
    """Whether a branch calls a reporter or ends the intake pass through its one exit."""
    for node in nodes:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and _called_name(sub.func) in _REPORTERS:
                return True
            if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Call) and _called_name(sub.value.func) == "_finish_intake_pass":
                return True
    return False


def _stop_polarity(test: ast.expr) -> str | None:
    """``stop`` when the test holds under a stop, ``run`` when it holds only without one, None when it reads no stop."""
    found: list[str] = []

    def walk(node: ast.AST, negated: bool) -> None:
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            walk(node.operand, not negated)
        elif isinstance(node, ast.Call) and _called_name(node.func) in _STOP_READERS:
            found.append("run" if negated else "stop")
        else:
            for sub in ast.iter_child_nodes(node):
                walk(sub, negated)

    walk(test, False)
    if not found:
        return None
    return "stop" if "stop" in found else "run"


def _is_permit_refused(test: ast.expr) -> bool:
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "permit"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _unreported_stop_sites(tree: ast.Module) -> list[tuple[str, str]]:
    """``(enclosing function, kind)`` for each stop site whose stop branch reports nothing."""
    found: list[tuple[str, str]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def _where(self) -> str:
            return self.functions[-1].name if self.functions else "<module>"

        def _function_reports(self) -> bool:
            return bool(self.functions) and _reports([self.functions[-1]])

        def visit_If(self, node: ast.If) -> None:
            polarity = _stop_polarity(node.test)
            if polarity is not None:
                if not _reports(node.body if polarity == "stop" else node.orelse):
                    found.append((self._where(), "stop check"))
            elif _is_permit_refused(node.test) and not _reports(node.body):
                found.append((self._where(), "permit refused"))
            self.generic_visit(node)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            caught = [name.id for name in ast.walk(node.type) if isinstance(name, ast.Name)] if node.type is not None else []
            if not _REFUSALS.isdisjoint(caught) and not _reports(node.body):
                found.append((self._where(), "refusal handler"))
            self.generic_visit(node)

        def visit_Raise(self, node: ast.Raise) -> None:
            raised = node.exc
            if (
                isinstance(raised, ast.Call)
                and _called_name(raised.func) in _SHUTDOWN_SIGNALS | _SHUTDOWN_FACTORIES
                and not self._function_reports()
            ):
                found.append((self._where(), "shutdown raise"))
            self.generic_visit(node)

        def visit_Return(self, node: ast.Return) -> None:
            built = node.value
            if isinstance(built, ast.Call) and _called_name(built.func) in _SHUTDOWN_SIGNALS and not self._function_reports():
                found.append((self._where(), "shutdown signal built"))
            self.generic_visit(node)

        def visit_Assign(self, node: ast.Assign) -> None:
            # A signal that is kept in a name is raised later, where the raise names no signal.
            built = [node.value.body, node.value.orelse] if isinstance(node.value, ast.IfExp) else [node.value]
            for value in built:
                if isinstance(value, ast.Call) and _called_name(value.func) in _SHUTDOWN_SIGNALS and not self._function_reports():
                    found.append((self._where(), "shutdown signal built"))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _count_unreported(sources: dict[str, ast.Module]) -> dict[tuple[str, str, str], int]:
    counts: dict[tuple[str, str, str], int] = {}
    for relative, tree in sources.items():
        for function, kind in _unreported_stop_sites(tree):
            key = (relative, function, kind)
            counts[key] = counts.get(key, 0) + 1
    return counts


def _engine_sources() -> dict[str, ast.Module]:
    return {
        parsed.path.relative_to(ENGINE).as_posix(): parsed.tree
        for parsed in iter_gate_sources(ENGINE)
        if parsed.path.relative_to(ENGINE).as_posix() != "admission.py"
    }


def test_every_stop_site_reports_or_is_on_the_closed_list() -> None:
    expected = {key: count for key, (count, _reason) in _UNREPORTED_STOP_SITES.items()}
    assert _count_unreported(_engine_sources()) == expected


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ("    if shutdown_requested(ctx.shutdown_event):\n        return []\n", "stop check"),
        ("    if not shutdown_requested(ctx.shutdown_event):\n        work()\n", "stop check"),
        ("    if queue and shutdown_requested(ctx.shutdown_event):\n        return []\n", "stop check"),
        ("    permit = admit_work(ctx.shutdown_event)\n    if permit is None:\n        return []\n", "permit refused"),
        ("    try:\n        work()\n    except WorkAdmissionRefused:\n        return []\n", "refusal handler"),
        (
            "    try:\n        work()\n    except (WorkAdmissionRefused, SourceShutdownRequested):\n        stopped = True\n",
            "refusal handler",
        ),
        ("    raise GracefulShutdownError(rows_processed=0, run_id=run_id)\n", "shutdown raise"),
        ("    raise self._make_shutdown_error()\n", "shutdown raise"),
        ("    return GracefulShutdownError(rows_processed=0, run_id=run_id)\n", "shutdown signal built"),
        ("    return interrupted_run(run_id)\n", "shutdown signal built"),
        ("    stopped = interrupted_run(run_id)\n    raise stopped\n", "shutdown signal built"),
        ("    exc = interrupted_run(run_id) if queue else None\n    raise exc\n", "shutdown signal built"),
        ("    try:\n        work()\n    except LockWaitStopped:\n        raise\n", "refusal handler"),
    ],
)
def test_stop_site_gate_finds_a_site_that_does_not_report(body: str, kind: str) -> None:
    tree = ast.parse(f"def added(self, ctx, queue, run_id):\n{body}")
    assert _unreported_stop_sites(tree) == [("added", kind)]


@pytest.mark.parametrize(
    "body",
    [
        "    if shutdown_requested(ctx.shutdown_event):\n        processor.work_prevented.record()\n        return []\n",
        "    if shutdown_requested(ctx.shutdown_event):\n        self._record_work_left_behind(pending)\n        return []\n",
        "    if shutdown_requested(ctx.shutdown_event):\n        return self._finish_intake_pass(dispositions, ctx)\n",
        "    if not shutdown_requested(ctx.shutdown_event):\n        work()\n    else:\n        self._work_prevented.record()\n",
        "    permit = admit_work(ctx.shutdown_event)\n    if permit is None:\n        self._preserve_unstarted_claim(claimed)\n        return []\n",
        "    try:\n        work()\n    except WorkAdmissionRefused:\n        processor.work_prevented.record()\n",
        "    processor.work_prevented.record()\n    raise GracefulShutdownError(rows_processed=0, run_id=run_id)\n",
        "    if shutdown_requested(ctx.shutdown_event):\n        record_work_prevented(processor.work_prevented)\n        return []\n",
        "    if self._fatal_event.is_set():\n        return []\n",
        "    if permit is not None:\n        work()\n",
    ],
)
def test_stop_site_gate_accepts_a_reporting_site_and_other_checks(body: str) -> None:
    tree = ast.parse(f"def added(self, ctx, queue, run_id):\n{body}")
    assert _unreported_stop_sites(tree) == []


@pytest.mark.parametrize(
    ("relative", "reporting_line"),
    [
        ("orchestrator/source_iteration.py", "record_work_prevented(processor.work_prevented)"),
        ("orchestrator/resume.py", "record_work_prevented(processor.work_prevented)"),
        ("orchestrator/leader_drain.py", "record_work_prevented(loop_ctx.processor.work_prevented)"),
        ("orchestrator/sink_flush.py", "work_prevented.record()"),
        ("scheduler_drain.py", "self._record_work_left_behind(pending_items)"),
    ],
)
def test_stop_site_gate_goes_red_when_a_real_site_stops_reporting(relative: str, reporting_line: str) -> None:
    """Take the reports out of a real engine file: the gate must then name sites in that file."""
    text = (ENGINE / relative).read_text()
    assert reporting_line in text
    stripped = "\n".join(line.replace(reporting_line, "pass") if line.strip() == reporting_line else line for line in text.splitlines())
    before = _count_unreported({relative: ast.parse(text)})
    after = _count_unreported({relative: ast.parse(stripped)})
    assert sum(after.values()) > sum(before.values())


# A stop in the orchestrator can end the run as interrupted, so it is a user's
# stop only after the caller's authority was asked. ``user_stop_requested``
# does both. The reads here follow a call of the same latch in their function.
_LATCH_ASKED_BY_HAND = {
    ("orchestrator/leader_follower_drain.py", "_raise_if_the_leader_must_end"): 1,
    ("orchestrator/source_iteration.py", "source_shutdown_requested"): 1,
    ("orchestrator/source_iteration.py", "run_main_processing_loop"): 2,
}


def _stop_reads_that_skip_the_caller(sources: dict[str, ast.Module]) -> dict[tuple[str, str], int]:
    """Orchestrator functions that read the stop signal without passing the caller's latch, with the number of reads."""
    counts: dict[tuple[str, str], int] = {}

    def visit(node: ast.AST, relative: str, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Call):
            name = _called_name(node.func)
            asks = any(
                keyword.arg == "check_coordination_latch"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "check_coordination_latch"
                for keyword in node.keywords
            )
            if name == "shutdown_requested" or (name == "user_stop_requested" and not asks):
                counts[(relative, function)] = counts.get((relative, function), 0) + 1
        for child in ast.iter_child_nodes(node):
            visit(child, relative, function)

    for relative, tree in sources.items():
        if relative.startswith("orchestrator/"):
            visit(tree, relative, "<module>")
    return counts


def test_every_orchestrator_stop_check_asks_the_callers_authority() -> None:
    assert _stop_reads_that_skip_the_caller(_engine_sources()) == _LATCH_ASKED_BY_HAND


@pytest.mark.parametrize(
    ("read", "skips"),
    [
        ("shutdown_requested(event)", 1),
        ("user_stop_requested(event, check_coordination_latch=None)", 1),
        ("user_stop_requested(event, check_coordination_latch=check_coordination_latch)", 0),
    ],
)
def test_the_authority_gate_finds_a_stop_check_that_skips_the_caller(read: str, skips: int) -> None:
    tree = ast.parse(f"def added(event, check_coordination_latch):\n    return {read}\n")
    assert sum(_stop_reads_that_skip_the_caller({"orchestrator/added.py": tree}).values()) == skips


def test_a_fourth_whole_run_refusal_turns_the_gate_red() -> None:
    """The refusals before any row is admitted are an exact count, not an open exemption."""
    relative = "orchestrator/runtime_preflight.py"
    listed = {key: count for key, (count, reason) in _UNREPORTED_STOP_SITES.items() if reason == _BEFORE_ANY_ROW}
    assert sum(listed.values()) == 3
    assert {key[0] for key in listed} == {relative}
    text = (ENGINE / relative).read_text()
    assert _count_unreported({relative: ast.parse(text)}) == listed
    added = text + "\n\ndef added(run_id):\n    raise GracefulShutdownError(rows_processed=0, run_id=run_id)\n"
    assert _count_unreported({relative: ast.parse(added)}) != listed
