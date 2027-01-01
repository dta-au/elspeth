"""Closed inventory of every reader that loads a stored composition head or a stored review event.

A stored decision review with an unregistered term makes the session
inconsistent. That rule only holds if every
reader of stored data meets it, so this gate enumerates, by AST, every site in
``src/elspeth`` that loads a stored head or reads stored review events, and
requires each to carry a pinned disposition that the gate then proves:

* ``Refuses`` -- the function calls a refusal directly or through a checked
  helper whose behaviour-bearing definitions all reach the refusal.
* ``RefusesThrough`` -- the function calls a named choke, and that exact
  definition calls a refusal.
* ``RefusedByCaller`` -- every function that references it (a call, or a
  callback handed over by name) is listed, and each one refuses.
* ``Behind`` -- it runs only after a named choke point that refuses. The gate
  proves the choke refuses; that the site is reachable only through it is the
  pinned reason, not a proof.
* ``ReadOnlyRender`` -- a read that writes nothing derived from the review
  and reaches no provider.
* ``Producer`` -- the record-producing helper itself; its caller is the site.
* ``FreshWrite`` -- reads back rows the same call has just written.
* ``OtherEvents`` -- reads only review events of another kind or source.

Companion checks close the related classes:

* every route that reserves a session operation receipt performs each pinned
  refusal check before it reserves, so a repeat of the operation answers the
  same refusal (a receipt replays only what it stored);
* a walk from every refusal up its callers to the routes lists every broad
  ``except`` arm whose ``try`` covers the refusal or a call toward it; an arm
  is proven only when its whole body is a bare ``raise`` or an earlier arm of
  the same ``try`` re-raises the refusal error, and every other arm carries a
  pinned reason. Callers are found by name; a name with several definitions
  is followed only through pinned callers, and ``self.x`` links only to the
  same class's ``x``;
* every call that reaches a model provider is pinned, and the composer
  turn's provider calls are proven to run after the turn admission.

The live gate scans the worktree's ``src/elspeth`` tree. In-file controls run
the same checks on live sources and on ASTs changed in memory to remove a
refusal, add a load site, or add an unproven broad except arm.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, TypedDict

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "src" / "elspeth"

# Call targets that load a stored head: hydrating a stored record, or
# producing a stored ``CompositionStateRecord``.
_HYDRATE_TARGETS = frozenset(
    {
        "state_from_record",
        "state_from_committed_record",
        "_state_from_record",
        "restored_draft",
        "pipeline_dict_from_record",
        "composition_payload_from_record",
    }
)
_RECORD_TARGETS = frozenset(
    {
        "get_state",
        "get_state_in_session",
        "get_current_state",
        "get_last_validated_state",
        "get_state_versions",
        "get_state_history_page",
        "_row_to_state_record",
        "composition_record_from_row",
        "_effective_state_record_on_connection",
        "_active_run_state_record",
    }
)
# A ``select`` (or ``select_from`` / ``Table.select``) naming this table reads
# stored review events.
_EVENT_TABLE = "interpretation_events_table"
_EVENT_TARGET = "interpretation_events"
_REFUSAL_PREFIX = "refuse_unregistered_stored_decision"
_ROUTE_METHODS = frozenset({"get", "post", "put", "patch", "delete"})
_RECEIPT_RESERVE = "reserve_or_replay_operation_receipt"
_TURN_ADMISSION = "load_graph_recovery_context"
_TURN_RUNNER = "web/sessions/composer_turn.py:_run_composer_turn"
_PROVIDER_CALLS = frozenset({"compose", "explain_run_diagnostics", "_litellm_acompletion", "acompletion", "completion"})


@dataclass(frozen=True, slots=True)
class BroadArm:
    """One ``except`` arm catching ``Exception``/``BaseException`` (or bare), with the range its ``try`` body covers.

    ``proven`` names how the gate proves the arm hands a refusal on unchanged:
    ``"bare_reraise"`` (the arm's whole body is a bare ``raise``) or
    ``"typed_first"`` (an earlier arm of the same ``try`` names the refusal
    error and its whole body is a bare ``raise``). Any other arm needs a pinned
    reason.
    """

    line: int
    body_start: int
    body_end: int
    proven: str | None


@dataclass(slots=True)
class FunctionFacts:
    module: str
    qualname: str
    name: str
    stub: bool
    route_method: str | None
    # The innermost enclosing class (``module:Class``), the owner ``self.x`` refers to.
    owner: str | None
    calls: list[tuple[str, int, ast.Call]] = field(default_factory=list)
    # name -> (line, owner): owner is set when the name was reached through
    # ``self``/``cls``, which can only mean a definition of that owner.
    references: dict[str, list[tuple[int, str | None]]] = field(default_factory=dict)
    targets: set[str] = field(default_factory=set)
    target_lines: list[int] = field(default_factory=list)
    broad_arms: list[BroadArm] = field(default_factory=list)
    exceptional_prechecks: set[int] = field(default_factory=set)

    @property
    def key(self) -> str:
        return f"{self.module}:{self.qualname}"

    def call_names(self) -> set[str]:
        return {name for name, _line, _node in self.calls}

    def arms_enclosing(self, lines: list[int]) -> list[BroadArm]:
        return [arm for arm in self.broad_arms if any(arm.body_start <= line <= arm.body_end for line in lines)]


def _callee(node: ast.expr) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _names_event_table(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Name) and child.id == _EVENT_TABLE for child in ast.walk(node))


def _reads_events(call: ast.Call) -> bool:
    name = _callee(call.func)
    if name not in {"select", "select_from"}:
        return False
    if isinstance(call.func, ast.Attribute) and _names_event_table(call.func.value) and name == "select":
        return True
    return any(_names_event_table(argument) for argument in call.args)


def _is_stub(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A protocol or abstract stub: only a docstring, ``...``, ``pass`` or ``raise NotImplementedError``."""
    for statement in node.body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        if isinstance(statement, ast.Pass):
            continue
        if (
            isinstance(statement, ast.Raise)
            and statement.exc is not None
            and _callee(statement.exc.func if isinstance(statement.exc, ast.Call) else statement.exc) == "NotImplementedError"
        ):
            continue
        return False
    return True


def _is_broad(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_callee(item) in {"Exception", "BaseException"} for item in types)


_REFUSAL_ERROR = "UnregisteredStoredDecisionReviewError"


def _is_bare_reraise(handler: ast.ExceptHandler) -> bool:
    return len(handler.body) == 1 and isinstance(handler.body[0], ast.Raise) and handler.body[0].exc is None


def _names_refusal_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(_callee(item) == _REFUSAL_ERROR for item in types)


def _broad_arms(node: ast.Try | ast.TryStar) -> list[BroadArm]:
    arms: list[BroadArm] = []
    shielded = False
    for handler in node.handlers:
        if _names_refusal_error(handler) and _is_bare_reraise(handler):
            shielded = True
        if _is_broad(handler):
            proven = "bare_reraise" if _is_bare_reraise(handler) else "typed_first" if shielded else None
            body_end = node.body[-1].end_lineno
            arms.append(
                BroadArm(line=handler.lineno, body_start=node.body[0].lineno, body_end=body_end or node.body[-1].lineno, proven=proven)
            )
    return arms


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Walk ``node`` without entering nested function or class bodies (a lambda's body is the function's own)."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield child
        yield from _own_nodes(child)


def _nested_definitions(node: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """The function and class definitions directly owned by ``node``, at any statement depth."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield child
        else:
            yield from _nested_definitions(child)


def _route_method(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute) and decorator.func.attr in _ROUTE_METHODS:
            return decorator.func.attr
    return None


def _function_facts(module: str, qualname: str, node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str | None) -> FunctionFacts:
    facts = FunctionFacts(
        module=module, qualname=qualname, name=node.name, stub=_is_stub(node), route_method=_route_method(node), owner=owner
    )
    for own in _own_nodes(node):
        if isinstance(own, ast.Call):
            # A reference is a call, or a function handed to a call by name (a
            # callback such as a worker body).
            for referenced in (own.func, *own.args, *(keyword.value for keyword in own.keywords)):
                referenced_name = _callee(referenced)
                if referenced_name is not None:
                    through_self = (
                        isinstance(referenced, ast.Attribute)
                        and isinstance(referenced.value, ast.Name)
                        and referenced.value.id in {"self", "cls"}
                    )
                    facts.references.setdefault(referenced_name, []).append((referenced.lineno, owner if through_self else None))
            name = _callee(own.func)
            if name is not None:
                facts.calls.append((name, own.lineno, own))
                if name in _HYDRATE_TARGETS or name in _RECORD_TARGETS:
                    facts.targets.add(name)
                    facts.target_lines.append(own.lineno)
            if _reads_events(own):
                facts.targets.add(_EVENT_TARGET)
                facts.target_lines.append(own.lineno)
        elif isinstance(own, (ast.Try, ast.TryStar)):
            facts.broad_arms.extend(_broad_arms(own))
        elif isinstance(own, ast.ExceptHandler) and own.type is not None and _callee(own.type) == "InconsistentSessionDataError":
            facts.exceptional_prechecks.update(
                call.lineno for call in _own_nodes(own) if isinstance(call, ast.Call) and _callee(call.func) == _PENDING_EVENT_REFUSAL
            )
    return facts


def _visit(functions: dict[str, FunctionFacts], module: str, node: ast.AST, stack: list[str], owner: str | None) -> None:
    for child in _nested_definitions(node):
        if isinstance(child, ast.ClassDef):
            _visit(functions, module, child, [*stack, child.name], f"{module}:{'.'.join([*stack, child.name])}")
            continue
        qualname = ".".join([*stack, child.name])
        # A second definition of the same qualname (a property setter, a
        # conditional definition) is keyed apart so neither hides.
        ordinal = 2
        while f"{module}:{qualname}" in functions:
            qualname = ".".join([*stack, child.name]) + f"#{ordinal}"
            ordinal += 1
        facts = _function_facts(module, qualname, child, owner)
        functions[facts.key] = facts
        _visit(functions, module, child, [*stack, child.name], owner)


def _parsed_modules(src: Path) -> Iterator[tuple[str, ast.Module]]:
    for parsed in iter_gate_sources(src):
        yield parsed.path.relative_to(src).as_posix(), parsed.tree


def _scan_modules(modules: Iterable[tuple[str, ast.Module]]) -> dict[str, FunctionFacts]:
    functions: dict[str, FunctionFacts] = {}
    for module, tree in modules:
        _visit(functions, module, tree, [], None)
    return functions


def _raw_reader_uses(tree: ast.Module) -> list[int]:
    """Find raw imports (including aliases), references and qualified uses.

    The readiness constructor has an injected parameter named state_from_record.
    Plain names refer to the raw reader only where it is defined or imported.
    """
    bindings: list[int] = []
    references: list[int] = []
    qualified: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.alias, ast.FunctionDef)) and node.name == "state_from_record":
            bindings.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id == "state_from_record" and isinstance(node.ctx, ast.Load):
            references.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "state_from_record":
            qualified.append(node.lineno)
    return sorted(bindings + references + qualified if bindings else qualified)


def _reviewed_modules(src: Path) -> Iterator[tuple[str, ast.Module]]:
    # The per-function targets below are sets. Also catch an extra raw read
    # in an already-reviewed function or a raw import behind a route alias.
    expected = {
        "web/sessions/converters.py": 3,  # definition, shared admission, import preview
        "web/composer/turn_effects.py": 2,  # import and guarded comparison
        "web/coordination/repository.py": 2,  # import and verification of the proposed source settlement
        "web/sessions/pending_interpretation.py": 3,  # import, unsaved candidate and source settlement report
        "web/sessions/service.py": 4,  # import, two fresh rows and the shared patch candidate
    }
    for parsed in iter_gate_sources(src):
        module = parsed.path.relative_to(src).as_posix()
        if "state_from_record" in parsed.source:
            lines = _raw_reader_uses(parsed.tree)
            assert len(lines) == expected.pop(module, 0), (module, lines)
        yield module, parsed.tree
    assert not expected, f"Missing reviewed raw readers: {expected}"


def scan(src: Path) -> dict[str, FunctionFacts]:
    """Every function in ``src`` with its calls, references, load targets and broad except arms."""
    return _scan_modules(_reviewed_modules(src))


_CHECKPOINT_GUARD_CHAIN = {
    "require_copyable_state": "require_readable_reviews",
    "require_readable_stored_state": "require_readable_reviews",
    "require_editable_stored_graph": "require_readable_reviews",
    "_read_revert_target_on_connection": "require_editable_stored_graph",
}


def refusers(functions: dict[str, FunctionFacts]) -> frozenset[str]:
    """Prove direct refusals and each hop of the checkpoint guard chain.

    Protocol and abstract stubs are not definitions with behaviour and are left
    out; a name with no other definition does not refuse.
    """
    by_name: dict[str, list[FunctionFacts]] = defaultdict(list)
    for facts in functions.values():
        if not facts.stub:
            by_name[facts.name].append(facts)
    direct = {
        name
        for name, definitions in by_name.items()
        if all(any(call.startswith(_REFUSAL_PREFIX) for call in definition.call_names()) for definition in definitions)
    }
    proven = {name for name in by_name if name.startswith(_REFUSAL_PREFIX)} | direct
    for wrapper, downstream in _CHECKPOINT_GUARD_CHAIN.items():
        if downstream in proven and by_name[wrapper] and all(downstream in facts.call_names() for facts in by_name[wrapper]):
            proven.add(wrapper)
    return frozenset(proven)


def _is_nested(functions: dict[str, FunctionFacts], key: str) -> bool:
    parent = key.rsplit(".", 1)[0]
    return parent != key and parent in functions


def _reference_index(functions: dict[str, FunctionFacts]) -> dict[str, list[str]]:
    """Name -> the functions referencing it."""
    index: dict[str, list[str]] = defaultdict(list)
    for other, facts in functions.items():
        for name in facts.references:
            index[name].append(other)
    return dict(index)


def _referrers(functions: dict[str, FunctionFacts], index: dict[str, list[str]], key: str) -> dict[str, list[int]]:
    """Functions that reference ``key``'s name, with the lines; a nested function only within its enclosing function."""
    name = functions[key].name
    owner = functions[key].owner
    parent = key.rsplit(".", 1)[0] if _is_nested(functions, key) else None
    found: dict[str, list[int]] = {}
    for other in index.get(name, []):
        if other == key:
            continue
        if parent is not None and other != parent and not other.startswith(parent + "."):
            continue
        lines = [line for line, through in functions[other].references[name] if through is None or through == owner]
        if lines:
            found[other] = lines
    return found


def _calls_a_refusal(facts: FunctionFacts, refusing: frozenset[str]) -> bool:
    return bool(facts.call_names() & refusing)


# --------------------------------------------------------------------------- #
# Dispositions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Refuses:
    pass


@dataclass(frozen=True, slots=True)
class RefusesThrough:
    """The function calls the named choke (by its name) and that exact definition calls a refusal."""

    choke: str


@dataclass(frozen=True, slots=True)
class RefusedByCaller:
    callers: frozenset[str]


@dataclass(frozen=True, slots=True)
class Behind:
    chokes: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class ReadOnlyRender:
    reason: str


@dataclass(frozen=True, slots=True)
class Producer:
    reason: str


@dataclass(frozen=True, slots=True)
class FreshWrite:
    reason: str


@dataclass(frozen=True, slots=True)
class OtherEvents:
    reason: str


Disposition = Refuses | RefusesThrough | RefusedByCaller | Behind | ReadOnlyRender | Producer | FreshWrite | OtherEvents

_TURN = "web/sessions/service.py:SessionServiceImpl.load_graph_recovery_context._sync"
_RUN_START = "web/execution/service.py:ExecutionServiceImpl._execute_locked"
_RESOLVE = "web/sessions/service.py:SessionServiceImpl.resolve_interpretation_event._sync"
_EVENT_WRITER = "web/coordination/repository.py:_RepositoryInterpretationMutations._create_pending"
_PIPELINE_SETTLEMENT = "web/sessions/routes/composer/pipeline_settlement.py:_settle_pipeline_proposal_under_compose_lock"
_FORK_ROUTE = "web/sessions/routes/sessions.py:register_session_routes.fork_from_message"
_REVERT_ROUTE = "web/sessions/routes/composer/state.py:revert_state"
_CHECKPOINT_REFUSAL = "require_readable_stored_state"
_PENDING_EVENT_REFUSAL = "refuse_unregistered_pending_decision_events"
_PENDING_PRECHECK = "web/sessions/service.py:SessionServiceImpl.refuse_unregistered_pending_decision_events._sync"
_FORK_STAGING = "web/sessions/service.py:SessionServiceImpl.fork_session._sync"
_PIPELINE_ACCEPT = "web/composer/pipeline_commit.py:prepare_pipeline_proposal_commit"
_TOOL_GUARD = "web/interpretation_state.py:reconcile_authoritative_reviews"
_IN_TURN = "runs inside a compose turn, after the turn admission has read the head and its pending decision events"

# Keys are ``<module under src/elspeth>:<qualname>``; values are the exact set of
# load targets the function holds and its disposition.
_LOAD_SITES: dict[str, tuple[frozenset[str], Disposition]] = {
    "web/audit_readiness/routes.py:create_audit_readiness_router.explain": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        ReadOnlyRender("GET narrative of the head; writes nothing and calls no provider"),
    ),
    "web/audit_readiness/service.py:ReadinessService.compute_snapshot": (
        frozenset({"get_current_state", "_state_from_record"}),
        RefusesThrough("web/execution/service.py:ExecutionServiceImpl.validate_state"),
    ),
    "web/blobs/prompt_text_routes.py:create_prompt_text_router.save_prompt_text": (
        frozenset({"get_current_state"}),
        Refuses(),
    ),
    "web/blobs/prompt_text_routes.py:create_prompt_text_router.save_prompt_text.approve_stored_bytes": (
        frozenset({"_row_to_state_record", _EVENT_TARGET}),
        RefusedByCaller(frozenset({"web/blobs/prompt_text_routes.py:create_prompt_text_router.save_prompt_text"})),
    ),
    "web/blobs/service.py:_active_run_pipeline_dict": (
        frozenset({"pipeline_dict_from_record"}),
        ReadOnlyRender("reads an active run's blob references to decide whether a blob may be deleted; writes nothing from them"),
    ),
    "web/composer/tool_batch.py:run_tool_batch._do_dispatch": (
        frozenset({"get_state_in_session", "get_last_validated_state", "state_from_committed_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/composer/turn_effects.py:TurnEvidence.accept_checkpoint": (
        frozenset({"state_from_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/composer/tutorial_service.py:_require_tutorial_launch_readiness": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        Behind((_RUN_START,), "checks the tutorial head before a run; the run itself starts through the run-start refusal"),
    ),
    "web/coordination/repository.py:_RepositoryBlobMutations._require_blob_deletion_retention_clear": (
        frozenset({"pipeline_dict_from_record", "_active_run_state_record", "composition_record_from_row", "state_from_committed_record"}),
        ReadOnlyRender("checks active runs and the published pipeline for file references without copying or changing their reviews"),
    ),
    "web/coordination/repository.py:_RepositoryInterpretationMutations._create_pending": (
        frozenset({_EVENT_TARGET, "state_from_record"}),
        Refuses(),
    ),
    "web/coordination/repository.py:_RepositoryInterpretationMutations.record_auto_interpreted_no_surfaces_event": (
        frozenset({_EVENT_TARGET}),
        FreshWrite("reads back the marker row it has just inserted"),
    ),
    "web/coordination/repository.py:_RepositoryInterpretationMutations.record_session_opt_out": (
        frozenset({_EVENT_TARGET}),
        OtherEvents("reads only the session opt-out marker row"),
    ),
    "web/execution/routes.py:create_execution_router.validate_session_pipeline": (
        frozenset({"get_current_state", "state_from_committed_record", "get_state"}),
        Refuses(),
    ),
    "web/execution/service.py:ExecutionServiceImpl._approval_inputs_from_frozen": (
        frozenset({"state_from_committed_record", "get_state_in_session"}),
        Behind((_RUN_START,), "reads the run's frozen state after the run start has checked the head"),
    ),
    "web/execution/service.py:ExecutionServiceImpl.compile_approval_binding": (
        frozenset({"get_state", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/execution/service.py:ExecutionServiceImpl._execute_locked": (
        frozenset({"get_state", "get_current_state", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/execution/service.py:ExecutionServiceImpl._run_pipeline": (
        frozenset({"get_state_in_session", "state_from_committed_record"}),
        Behind((_RUN_START,), "executes a run the run start has admitted"),
    ),
    "web/execution/service.py:ExecutionServiceImpl.validate": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        RefusesThrough("web/execution/service.py:ExecutionServiceImpl.validate_state"),
    ),
    _TURN_RUNNER: (
        frozenset({"_state_from_record"}),
        Behind((_TURN,), "hydrates the head the turn admission has already read and checked"),
    ),
    "web/composer/held_draft.py:HeldDraft.after": (
        frozenset({"state_from_committed_record"}),
        Behind((_TURN,), "compares the head the turn holds with the decision just written on it"),
    ),
    "web/sessions/converters.py:pipeline_dict_from_record": (
        frozenset({"state_from_committed_record"}),
        Producer("record-to-runtime-dict helper; its caller is the site"),
    ),
    "web/sessions/converters.py:preview_stored_graph": (
        frozenset({"state_from_record"}),
        ReadOnlyRender("previews the unsaved graph for import admission without writing it or acting on reviews"),
    ),
    "web/sessions/converters.py:_admit_stored_composition": (
        frozenset({"state_from_record"}),
        Producer("shared hydration helper for copy and committed reads"),
    ),
    "web/sessions/converters.py:require_readable_stored_state": (
        frozenset({"state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/protocol.py:CompositionStateRecord.admitted": (
        frozenset({"state_from_committed_record"}),
        Producer("record hydration helper; its caller is the site"),
    ),
    "web/sessions/converters.py:stored_metadata_after_decision": (
        frozenset({"state_from_committed_record"}),
        RefusedByCaller(frozenset({_RESOLVE})),
    ),
    "web/sessions/converters.py:state_from_record": (
        frozenset({"composition_payload_from_record"}),
        Producer("record hydration helper; its caller is the site"),
    ),
    "web/sessions/dead_site_supersession.py:supersede_dead_site_pending_interpretation_events": (
        frozenset({_EVENT_TARGET, "state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/graph_recovery.py:read_editable_checkpoint": (
        frozenset({"composition_payload_from_record", "state_from_committed_record"}),
        Behind((_TURN,), "graph recovery runs only inside a compose turn, after its admission"),
    ),
    "web/sessions/graph_recovery.py:require_editable_stored_graph": (
        frozenset({"state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/mutation_capabilities.py:_SessionComposerMutations.create_pipeline_composition_proposal": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/sessions/pending_interpretation.py:_SessionPendingInterpretationPlanner.plan": (
        frozenset({"state_from_committed_record", "state_from_record"}),
        Behind((_EVENT_WRITER,), "plans inside the event writer's transaction, which the dead-site sweep refuses before commit"),
    ),
    "web/sessions/pending_interpretation.py:_SessionPendingInterpretationValidator.__call__": (
        frozenset({"state_from_record"}),
        Behind((_EVENT_WRITER,), "validates a candidate inside the event writer's transaction, refused before commit"),
    ),
    "web/sessions/pending_interpretation.py:StoredDraft.restored_draft": (
        frozenset({"state_from_committed_record"}),
        Producer("restores the draft of the one record it holds; its caller is the site"),
    ),
    "web/sessions/pending_interpretation.py:_rows_with_unfit_reviews_open": (
        frozenset({"restored_draft"}),
        Behind(
            (
                _EVENT_WRITER,
                _RESOLVE,
                "web/sessions/dead_site_supersession.py:supersede_dead_site_pending_interpretation_events",
                "web/blobs/prompt_text_routes.py:create_prompt_text_router.save_prompt_text",
                _PIPELINE_SETTLEMENT,
            ),
            "judges one step inside the event writer, the resolve, the dead-site sweep, a prompt-file save or the check of a "
            "settled pipeline proposal, each refused before commit",
        ),
    ),
    "web/sessions/pending_interpretation.py:_find_node_spec_from_state_record": (
        frozenset({"restored_draft"}),
        Behind(
            (_EVENT_WRITER, _RESOLVE),
            "reads the workflow of a decision inside the event writer, the resolve, the sweep of open reviews at a new head "
            "or the replay of an accepted proposal, each refused before commit",
        ),
    ),
    "web/sessions/pending_interpretation.py:_source_data_contract_demand_from_state_record": (
        frozenset({"state_from_committed_record"}),
        Behind(
            (_EVENT_WRITER, _RESOLVE), "derives a data-contract card inside the event writer or the resolve, each refused before commit"
        ),
    ),
    "web/sessions/prompt_file_approval.py:_current_node_options": (
        frozenset({"composition_record_from_row"}),
        Refuses(),
    ),
    "web/sessions/prompt_file_approval.py:assert_prompt_file_approvals": (
        frozenset({_EVENT_TARGET}),
        OtherEvents("reads prompt-file approval events only"),
    ),
    "web/sessions/prompt_file_approval.py:editor_save_settles_pending_card": (
        frozenset({_EVENT_TARGET}),
        OtherEvents("reads prompt-file approval events only"),
    ),
    "web/sessions/prompt_file_approval.py:record_prompt_file_approval": (
        frozenset({_EVENT_TARGET}),
        OtherEvents("reads prompt-file approval events only"),
    ),
    "web/sessions/prompt_file_approval.py:record_prompt_file_card_approvals": (
        frozenset({_EVENT_TARGET}),
        OtherEvents("reads prompt-file approval events only"),
    ),
    "web/sessions/proposal_authority.py:_verify_committed_pipeline_authority": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Behind((_PIPELINE_SETTLEMENT,), "hashes a committed head to verify a replay binding; the settlement refuses it before any write"),
    ),
    "web/sessions/routes/_helpers.py:_open_decision_matters": (
        frozenset({"get_state_in_session", "_state_from_record"}),
        ReadOnlyRender("GET list of the cards; reads what each open decision is about from its card's draft and writes nothing"),
    ),
    "web/sessions/routes/composer/pipeline_settlement.py:_settle_pipeline_proposal_under_compose_lock": (
        frozenset({"get_state", "_state_from_record"}),
        Refuses(),
    ),
    "web/sessions/routes/composer/proposals.py:accept_composition_proposal": (
        frozenset({"get_current_state", "_state_from_record"}),
        Behind(
            (_PIPELINE_ACCEPT, _TOOL_GUARD), "an accept settles through the pipeline accept or the re-executed tool's guard, each refusing"
        ),
    ),
    "web/sessions/routes/composer/state.py:get_current_state": (
        frozenset({"_state_from_record"}),
        ReadOnlyRender("GET of the head; writes nothing and calls no provider"),
    ),
    "web/sessions/routes/composer/state.py:get_state_versions": (
        frozenset({"get_state_history_page"}),
        ReadOnlyRender("GET of the version list; writes nothing and calls no provider"),
    ),
    "web/sessions/routes/composer/state.py:get_state_yaml": (
        frozenset({"_state_from_record"}),
        Refuses(),
    ),
    "web/sessions/routes/composer/state.py:open_cards_of_a_copied_session": (
        frozenset({"get_current_state"}),
        RefusesThrough("web/sessions/routes/composer/state.py:_surface_reverted_interpretation_reviews"),
    ),
    "web/sessions/routes/composer/state.py:revert_state": (
        frozenset({"get_state", "get_current_state"}),
        Refuses(),
    ),
    "web/sessions/routes/composer/state.py:revert_state._repair_reverted_surfacing_debt": (
        frozenset({"get_state_in_session"}),
        Behind(
            ("web/sessions/routes/composer/state.py:_surface_reverted_interpretation_reviews",),
            "hands the replayed revert's head to the surfacing repair, which refuses before it writes",
        ),
    ),
    "web/sessions/routes/composer/state.py:revert_state._replay": (
        frozenset({"get_state_in_session"}),
        ReadOnlyRender("answers a completed revert from its recorded result; writes nothing"),
    ),
    "web/sessions/routes/composer/state.py:_surface_reverted_interpretation_reviews": (
        frozenset({"_state_from_record"}),
        Refuses(),
    ),
    "web/sessions/routes/interpretation.py:register_interpretation_routes.list_interpretations": (
        frozenset({"_state_from_record"}),
        ReadOnlyRender("GET counts source rows on the admitted current graph and refuses an unreadable head before display"),
    ),
    "web/sessions/routes/interpretation.py:register_interpretation_routes.resolve_interpretation": (
        frozenset({"get_current_state"}),
        Behind((_RESOLVE,), "the resolve itself refuses the event and the head before any write"),
    ),
    "web/sessions/routes/sessions.py:register_session_routes.fork_from_message": (
        frozenset({"get_state_in_session"}),
        Refuses(),
    ),
    "web/sessions/routes/workflow/approvals.py:create_approvals_router.request_approval": (
        frozenset({"get_current_state", "get_state"}),
        RefusesThrough("web/execution/service.py:ExecutionServiceImpl.compile_approval_binding"),
    ),
    "web/sessions/routes/workflow/inspect.py:create_workflow_inspect_router.inspect_workflow_state": (
        frozenset({"get_state_in_session", "state_from_committed_record"}),
        ReadOnlyRender("GET of the public workflow form; writes only its own access record"),
    ),
    "web/sessions/routes/workflow/library.py:create_library_router.publish_entry": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/routes/workflow/reviews.py:create_reviews_router.attest_review": (
        frozenset({"get_state"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl.commit_composition_response._sync": (
        frozenset({"_row_to_state_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/sessions/service.py:SessionServiceImpl.complete_composer_async_operation._sync": (
        frozenset({"_row_to_state_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/sessions/service.py:SessionServiceImpl._effective_gates_meta_of_head": (
        frozenset({"_effective_state_record_on_connection"}),
        Behind(
            (_TURN,),
            "reads the gates of the head persist_compose_turn has just compared under its write lock, inside the admitted turn; "
            "an unreadable row is an integrity failure",
        ),
    ),
    "web/sessions/service.py:SessionServiceImpl._effective_state_record_on_connection": (
        frozenset({"_row_to_state_record"}),
        Producer("builds the effective record for its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.fork_session": (
        frozenset({"get_state_in_session"}),
        Behind(
            (_FORK_ROUTE, _FORK_STAGING), "the fork route refuses the fork point before staging, and staging's copy check refuses again"
        ),
    ),
    "web/sessions/service.py:SessionServiceImpl.fork_session._sync": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_current_state._sync": (
        frozenset({"_effective_state_record_on_connection"}),
        Producer("returns the head record to its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_last_validated_state": (
        frozenset({"_row_to_state_record"}),
        Producer("returns a stored record to its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.fork_term_answers._sync": (
        frozenset({_EVENT_TARGET, "_row_to_state_record"}),
        OtherEvents("reads only this owner's accepted or amended vague terms at the parent checkpoint"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_prompt_review_snapshot._sync": (
        frozenset({_EVENT_TARGET, "_row_to_state_record"}),
        OtherEvents("reads prompt-template review events only"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_state_in_session": (
        frozenset({"get_state"}),
        Producer("returns a stored record to its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_state._sync": (
        frozenset({"_effective_state_record_on_connection"}),
        Producer("returns a stored record to its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_state_versions": (
        frozenset({"get_state_history_page"}),
        Producer("returns stored records to its caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.get_state_history_page._sync": (
        frozenset({"_row_to_state_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl._graph_review_on_connection.read_state": (
        frozenset({"state_from_committed_record"}),
        Producer("reads the committed graph review that the effective record carries"),
    ),
    "web/sessions/service.py:SessionServiceImpl.list_interpretation_events._sync": (
        frozenset({_EVENT_TARGET}),
        ReadOnlyRender("lists review events for display; writes nothing"),
    ),
    "web/sessions/service.py:SessionServiceImpl.load_graph_recovery_context._sync": (
        frozenset({"_row_to_state_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl.prepare_graph_recovery._sync": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Behind((_TURN,), "a reset compares the newest draft of its own turn, after the admission of the turn"),
    ),
    "web/sessions/service.py:SessionServiceImpl._pending_decision_reviews_on_connection": (
        frozenset({_EVENT_TARGET}),
        RefusedByCaller(frozenset({_TURN, _PENDING_PRECHECK})),
    ),
    "web/sessions/service.py:SessionServiceImpl._read_revert_target_on_connection": (
        frozenset({"_effective_state_record_on_connection"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl._load_staged_fork_from_transaction": (
        frozenset({"_row_to_state_record"}),
        Behind((_FORK_ROUTE, _FORK_STAGING), "reloads a child the refused-before-staging fork has already staged"),
    ),
    "web/sessions/service.py:SessionServiceImpl.persist_compose_turn": (
        frozenset({"_row_to_state_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/sessions/service.py:SessionServiceImpl._preflight_state_pair._read": (
        frozenset({"_row_to_state_record", "_effective_state_record_on_connection"}),
        Behind(
            (_EVENT_WRITER, _RESOLVE),
            "preflights the anchor and live heads for the event writer or the resolve, each refused before commit",
        ),
    ),
    "web/sessions/service.py:SessionServiceImpl._row_to_state_record": (
        frozenset({"composition_record_from_row"}),
        Producer("admitted SQL record returned to the caller"),
    ),
    "web/sessions/service.py:SessionServiceImpl.read_current_composition_graph._sync": (
        frozenset({"_row_to_state_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl._read_pipeline_settlement_replay": (
        frozenset({_EVENT_TARGET, "_row_to_state_record", "state_from_committed_record"}),
        Behind((_PIPELINE_SETTLEMENT,), "rebuilds a settled pipeline's replay; the settlement refuses the replayed head"),
    ),
    "web/sessions/service.py:SessionServiceImpl.replay_pipeline_composition_proposal._sync": (
        frozenset({"_row_to_state_record"}),
        Behind((_PIPELINE_SETTLEMENT,), "rebuilds a settled pipeline's replay; the settlement refuses the replayed head"),
    ),
    "web/sessions/service.py:SessionServiceImpl.resolve_interpretation_event._read_pending_event": (
        frozenset({_EVENT_TARGET}),
        Behind((_RESOLVE,), "preflight read for the resolve, which refuses the event before any write"),
    ),
    "web/sessions/service.py:SessionServiceImpl.resolve_interpretation_event._sync": (
        frozenset(
            {
                _EVENT_TARGET,
                "_effective_state_record_on_connection",
                "state_from_record",
                "restored_draft",
                "_row_to_state_record",
            }
        ),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl.revert_state_for_operation_receipt._sync": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl.save_composition_state_with_interpretations._sync": (
        frozenset({"_row_to_state_record"}),
        FreshWrite("reads back the head it has just written"),
    ),
    "web/sessions/service.py:SessionServiceImpl.settle_fork_operation_receipt._sync": (
        frozenset({"_row_to_state_record"}),
        Refuses(),
    ),
    "web/sessions/service.py:SessionServiceImpl._settle_pipeline_composition_proposal._sync": (
        frozenset({"_row_to_state_record", "state_from_record", "state_from_committed_record"}),
        Behind((_PIPELINE_SETTLEMENT,), "writes the candidate the pipeline settlement has prepared and refused"),
    ),
    "web/sessions/service.py:SessionServiceImpl._supersede_dead_site_pending_interpretation_events._build_state_record": (
        frozenset({"_row_to_state_record"}),
        Behind(
            ("web/sessions/dead_site_supersession.py:supersede_dead_site_pending_interpretation_events",),
            "builds the record the dead-site sweep reads; the sweep refuses before it retires anything",
        ),
    ),
    "web/sessions/service.py:SessionServiceImpl._validate_terminal_graph_review": (
        frozenset({"_row_to_state_record", "state_from_committed_record"}),
        Behind((_TURN,), _IN_TURN),
    ),
    "web/shareable_reviews/service.py:_build_snapshot": (
        frozenset({"state_from_committed_record"}),
        RefusedByCaller(frozenset({"web/shareable_reviews/service.py:ShareableReviewService.mark_ready_for_review"})),
    ),
    "web/shareable_reviews/service.py:ShareableReviewService.get_shareable_link": (
        frozenset({"get_current_state"}),
        ReadOnlyRender("re-mints a link for an existing mark; stores no new snapshot"),
    ),
    "web/shareable_reviews/service.py:ShareableReviewService.mark_ready_for_review": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        Refuses(),
    ),
    "web/shareable_reviews/service.py:ShareableReviewService.preview_shareable_files": (
        frozenset({"get_current_state", "state_from_committed_record"}),
        ReadOnlyRender("previews the files a share would hold; stores nothing"),
    ),
}

# Every site this release fixed must be found and must refuse (positive control).
_KNOWN_REFUSING_SITES = frozenset(
    {
        _FORK_ROUTE,
        "web/sessions/routes/composer/state.py:revert_state",
        _TURN,
        "web/sessions/routes/workflow/library.py:create_library_router.publish_entry",
        "web/sessions/routes/composer/state.py:get_state_yaml",
        "web/sessions/routes/workflow/reviews.py:create_reviews_router.attest_review",
        _RESOLVE,
        _PIPELINE_SETTLEMENT,
    }
)

# Each route must run all of its pinned checks before any call that can
# reserve a receipt. A receipt replays only what it stored.
_RECEIPT_OBLIGATIONS = {
    _FORK_ROUTE: (_CHECKPOINT_REFUSAL,),
    _REVERT_ROUTE: ("require_editable_stored_graph", _PENDING_EVENT_REFUSAL),
}

# Where a function's name has more than one definition, callers found by name
# would be unrelated code, so the walk follows these pinned callers instead.
# The gate proves each pinned caller references the name; a new ambiguous hop
# stops the walk and fails the gate until its callers are pinned here.
_VERSION_LIST = "web/sessions/service.py:SessionServiceImpl.get_state_versions"
_PINNED_CALLERS: dict[str, frozenset[str]] = {
    # The public route of the same name calls get_state_history_page directly.
    _VERSION_LIST: frozenset(),
    "web/composer/service.py:ComposerServiceImpl.compose": frozenset({_TURN_RUNNER}),
    "web/coordination/composer_operation_authority.py:ComposerAsyncOperationAuthority._settle_recovery": frozenset(
        {
            "web/coordination/composer_operation_authority.py:ComposerAsyncOperationAuthority.settle_lost",
            "web/coordination/composer_operation_authority.py:ComposerAsyncOperationAuthority.settle_own_lapsed",
            "web/coordination/composer_operation_authority.py:ComposerAsyncOperationAuthority.settle_lost_inactive_session",
        }
    ),
    "web/execution/service.py:ExecutionServiceImpl.execute": frozenset(
        {"web/execution/routes.py:create_execution_router.execute_pipeline", "web/composer/tutorial_service.py:_run_live_tutorial"}
    ),
    "web/execution/service.py:ExecutionServiceImpl.validate": frozenset(
        {"web/execution/routes.py:create_execution_router.validate_session_pipeline"}
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker.start": frozenset({"web/app.py:_service_lifespan"}),
    "web/sessions/service.py:SessionServiceImpl.accept_composition_proposal": frozenset(
        {"web/sessions/routes/composer/proposals.py:accept_composition_proposal"}
    ),
    "web/shareable_reviews/service.py:ShareableReviewService.mark_ready_for_review": frozenset(
        {"web/shareable_reviews/routes.py:create_shareable_reviews_router.mark_ready_for_review"}
    ),
}

# Broad except arms on the walk whose ``try`` body covers a refusal (or a call
# toward one) and that the gate cannot prove re-raise it unchanged: per
# function, one reason per such arm, in source order.
_IN_TURN = (
    "unreachable for this refusal in a turn: the turn admission refused the head and its pending decision events, "
    "and the working state holds only this release's writes since"
)
_IN_SETTLEMENT = "unreachable for this refusal: the pipeline settlement refused the head before preparing the commit"
_WORKER_TASK = "process lifecycle: encloses starting the composer worker task; a turn's refusal settles inside the worker's job"
_ARM_REASONS: dict[str, tuple[str, ...]] = {
    "web/app.py:_service_lifespan": (_WORKER_TASK,),
    "web/app.py:create_app": (_WORKER_TASK,),
    "web/app.py:lifespan": (_WORKER_TASK,),
    "web/composer/pipeline_planner.py:_plan_pipeline_inner": (_IN_TURN,),
    "web/composer/pipeline_planner.py:plan_pipeline": (_IN_TURN,),
    "web/composer/planning_application.py:PlanningApplication._plan_and_stage_empty_pipeline": (_IN_TURN,),
    "web/composer/tool_batch.py:run_tool_batch": (_IN_TURN, _IN_TURN, _IN_TURN),
    "web/composer/turn_audit.py:persist_turn_audit": (_IN_TURN,),
    _TURN_RUNNER: ("plugin crash recovery re-raises the recovery failure or retains it alongside the original crash group",),
    "web/sessions/composer_turn.py:_run_composer_turn.settle_post_provider": (_IN_TURN,),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._job": (
        "settles an unstarted operation through project_composer_operation_error, which answers the refusal's 409; otherwise re-raises",
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._run_started": (
        "settles the operation failure through project_composer_operation_error (the refusal's 409), or re-raises",
        "raises the settlement failure together with the original operation failure",
        "re-raises the failure, combined only with deferred cancellations",
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._run_started_under_lease": (
        "keeps the refusal as the failure (only an owned budget expiry is reclassified) and settles it through "
        "project_composer_operation_error, the refusal's 409",
        "raises the settlement failure together with the original operation failure",
        "records the primary failure and re-raises it",
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._settle_failure": (
        "re-raises unless readback proves the operation already has a committed terminal",
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._recover_failed_adoption": (
        "retains cancellations and re-raises the recovery failure",
    ),
    "web/sessions/composer_async_worker.py:ComposerAsyncWorker._reconcile_failed_adoption": (
        "re-raises the recovery failure, grouped with any distinct lease close failure",
    ),
    "web/sessions/service.py:SessionServiceImpl.fail_composer_async_operation": (
        "raises ComposerTerminalSQLCompletionUnknown with the failed settlement as its cause",
    ),
    "web/sessions/routes/composer/pipeline_settlement.py:_settle_pipeline_proposal_under_compose_lock": (
        "completes the validation ticket with the error and re-raises it",
        "persists the captured tool-invocation audit and re-raises (grouped only with a pending cancellation)",
        _IN_SETTLEMENT,
    ),
    "web/sessions/routes/composer/pipeline_settlement.py:settle_pipeline_proposal_under_compose_lock": (
        "re-raises the original; groups it only with child failure roots, which a refusal raised before child work lacks",
    ),
    "web/sessions/routes/composer/proposals.py:accept_composition_proposal": (
        "closes the required lease and re-raises the original (grouped only with lease-close failures)",
        "closes the proposal lease and re-raises",
    ),
    "web/sessions/routes/composer/state.py:open_cards_of_a_copied_session": (
        "the fork is committed and its response is owed; a refusal wrote no card, and the copied session's own turn refuses it again",
    ),
    "web/sessions/routes/composer/state.py:revert_state": (
        "captures the reservation failure and raises reduce_for_http(error) at once, with no intervening work; a single error "
        "is raised unchanged, and a group is raised as it is unless one of its leaves can be presented on its own",
    ),
    "web/sessions/routes/sessions.py:register_session_routes.fork_from_message": (
        "unreachable for this refusal: the route refused the same immutable checkpoint before reserving",
    ),
    "web/sessions/service.py:SessionServiceImpl._settle_pipeline_composition_proposal": (_IN_SETTLEMENT,),
    "web/sessions/service.py:SessionServiceImpl.settle_pipeline_composition_proposal_finish_once": (_IN_SETTLEMENT,),
}


def _facts() -> dict[str, FunctionFacts]:
    return scan(SRC)


@pytest.fixture(scope="module")
def functions() -> dict[str, FunctionFacts]:
    return _facts()


@pytest.fixture(scope="module")
def refusing(functions: dict[str, FunctionFacts]) -> frozenset[str]:
    return refusers(functions)


def _load_sites(functions: dict[str, FunctionFacts]) -> dict[str, frozenset[str]]:
    return {key: frozenset(facts.targets) for key, facts in functions.items() if facts.targets}


def test_raw_reader_guard_detects_aliases_and_additional_reads() -> None:
    safe = "from elspeth.web.sessions.converters import state_from_committed_record as _state_from_record"
    assert _raw_reader_uses(ast.parse(safe)) == []
    assert _raw_reader_uses(ast.parse(safe.replace("state_from_committed_record", "state_from_record"))) == [1]
    assert _raw_reader_uses(ast.parse("reader = converters.state_from_record")) == [1]
    reader = "from elspeth.web.sessions.converters import state_from_record\ndef checked(row):\n    state_from_record(row)\n"
    assert _raw_reader_uses(ast.parse(reader)) == [1, 3]
    assert _raw_reader_uses(ast.parse(reader + "    state_from_record(row)\n")) == [1, 3, 4]


def test_the_scan_finds_load_sites_of_every_kind(functions: dict[str, FunctionFacts]) -> None:
    sites = _load_sites(functions)
    found = frozenset().union(*sites.values()) if sites else frozenset()
    assert sites, f"no stored-head or review-event load site found under {SRC}"
    assert found & _HYDRATE_TARGETS and found & _RECORD_TARGETS and _EVENT_TARGET in found, sorted(found)


class _DispositionViolations(NamedTuple):
    unpinned: dict[str, list[str]]
    stale: list[str]
    drifted: dict[str, tuple[list[str], list[str]]]


def _disposition_violations(functions: dict[str, FunctionFacts]) -> _DispositionViolations:
    sites = _load_sites(functions)
    unpinned = {key: sorted(targets) for key, targets in sites.items() if key not in _LOAD_SITES}
    stale = sorted(key for key in _LOAD_SITES if key not in sites)
    drifted = {
        key: (sorted(_LOAD_SITES[key][0]), sorted(targets))
        for key, targets in sites.items()
        if key in _LOAD_SITES and _LOAD_SITES[key][0] != targets
    }
    return _DispositionViolations(unpinned, stale, drifted)


def test_every_load_site_has_its_pinned_disposition(functions: dict[str, FunctionFacts]) -> None:
    assert _disposition_violations(functions) == _DispositionViolations({}, [], {})


def test_every_fixed_site_is_found_and_refuses(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    missing = sorted(key for key in _KNOWN_REFUSING_SITES if key not in functions)
    silent = sorted(key for key in _KNOWN_REFUSING_SITES if key in functions and not _calls_a_refusal(functions[key], refusing))
    assert (missing, silent) == ([], [])


def _silent_refusal_sites(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> list[str]:
    return sorted(
        key
        for key, (_targets, disposition) in _LOAD_SITES.items()
        if isinstance(disposition, Refuses) and key in functions and not _calls_a_refusal(functions[key], refusing)
    )


def test_refusing_sites_call_a_refusal(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    assert _silent_refusal_sites(functions, refusing) == []
    assert _CHECKPOINT_GUARD_CHAIN.keys() <= refusing
    # Graph and pending-event checks protect separate records. Neither
    # discharges the other's duty just because they share the same caller.
    assert "require_editable_stored_graph" in functions[_TURN].call_names()
    for caller in (_TURN, _PENDING_PRECHECK):
        assert "refuse_unregistered_stored_decision_review_refs" in functions[caller].call_names()


@pytest.mark.parametrize(
    "key",
    ["web/sessions/converters.py:require_readable_stored_state", "web/sessions/graph_recovery.py:require_editable_stored_graph"],
)
def test_control_detects_missing_inner_checkpoint_review(functions: dict[str, FunctionFacts], key: str) -> None:
    reader = functions[key]
    remaining = [call for call in reader.calls if call[0] != "require_readable_reviews"]
    assert len(remaining) == len(reader.calls) - 1
    changed = {**functions, key: replace(reader, calls=remaining)}
    refusing = refusers(changed)
    assert "require_copyable_state" in refusing
    silent = set(_silent_refusal_sites(changed, refusing))
    if reader.name == _CHECKPOINT_REFUSAL:
        assert _CHECKPOINT_REFUSAL not in refusing
        assert {_FORK_ROUTE, _ATTEST_ROUTE} <= silent
    else:
        assert "require_editable_stored_graph" not in refusing
        assert "_read_revert_target_on_connection" not in refusing
        assert "web/sessions/service.py:SessionServiceImpl._read_revert_target_on_connection" in silent
        assert "web/sessions/service.py:SessionServiceImpl.get_state_history_page._sync" in silent


def test_sites_refusing_through_a_choke_call_it_and_it_refuses(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    problems: dict[str, object] = {}
    for key, (_targets, disposition) in _LOAD_SITES.items():
        if not isinstance(disposition, RefusesThrough) or key not in functions:
            continue
        choke = functions.get(disposition.choke)
        if choke is None or choke.name not in functions[key].call_names():
            problems[key] = {"choke": disposition.choke, "found": choke is not None, "called": False}
        elif not any(call.startswith(_REFUSAL_PREFIX) for call in choke.call_names()):
            problems[key] = {"choke": disposition.choke, "choke_refuses": False}
    assert problems == {}


def test_caller_refused_sites_have_only_refusing_callers(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    problems: dict[str, object] = {}
    index = _reference_index(functions)
    for key, (_targets, disposition) in _LOAD_SITES.items():
        if not isinstance(disposition, RefusedByCaller) or key not in functions:
            continue
        callers = frozenset(_referrers(functions, index, key))
        silent = sorted(caller for caller in callers if not _calls_a_refusal(functions[caller], refusing))
        if callers != disposition.callers or silent:
            problems[key] = {"callers": sorted(callers), "pinned": sorted(disposition.callers), "silent": silent}
    assert problems == {}


def test_choke_points_exist_and_refuse(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    chokes = {choke for _targets, disposition in _LOAD_SITES.values() if isinstance(disposition, Behind) for choke in disposition.chokes}
    missing = sorted(choke for choke in chokes if choke not in functions)
    silent = sorted(choke for choke in chokes if choke in functions and not _calls_a_refusal(functions[choke], refusing))
    assert (missing, silent) == ([], [])


def test_producers_are_record_producing_helpers(functions: dict[str, FunctionFacts]) -> None:
    producer_names = (
        _HYDRATE_TARGETS
        | _RECORD_TARGETS
        | {"admitted", "_admit_stored_composition", "read_current_composition_graph", "_graph_review_on_connection"}
    )
    wrong = sorted(
        key
        for key, (_targets, disposition) in _LOAD_SITES.items()
        if isinstance(disposition, Producer) and not set(key.split(":", 1)[1].split(".")) & producer_names
    )
    assert wrong == []


class _LateRefusal(TypedDict):
    first_refusal: int | None
    reserving_calls: list[int]


class _ReceiptViolations(NamedTuple):
    unpinned: frozenset[str]
    missing: frozenset[str]
    late: dict[str, dict[str, _LateRefusal]]


_RECEIPT_LOOKUP_ONLY_FLAGS = frozenset({"reserve_if_absent", "takeover_expired"})


def _is_lookup_only(call: ast.Call) -> bool:
    """A receipt call reserves nothing only when it turns off BOTH reserving an absent request and taking over an expired one.

    Either flag left at its default (True) lets the call reach a reservation:
    an expired receipt is taken over even when an absent one is not reserved.
    """
    disabled = {keyword.arg for keyword in call.keywords if isinstance(keyword.value, ast.Constant) and keyword.value.value is False}
    return _RECEIPT_LOOKUP_ONLY_FLAGS.issubset(disabled)


def _receipt_violations(functions: dict[str, FunctionFacts]) -> _ReceiptViolations:
    reserving = frozenset(key for key, facts in functions.items() if _RECEIPT_RESERVE in facts.call_names())
    pinned = frozenset(_RECEIPT_OBLIGATIONS)
    late: dict[str, dict[str, _LateRefusal]] = {}
    for key in sorted(reserving & pinned):
        facts = functions[key]
        reserve_lines = [line for name, line, node in facts.calls if name == _RECEIPT_RESERVE and not _is_lookup_only(node)]
        for obligation in _RECEIPT_OBLIGATIONS[key]:
            # An exception-only check on an already refused target cannot
            # discharge the normal pre-reservation obligation.
            refusal = min(
                (line for name, line, _node in facts.calls if name == obligation and line not in facts.exceptional_prechecks),
                default=None,
            )
            if refusal is None or not reserve_lines or refusal >= min(reserve_lines):
                late.setdefault(key, {})[obligation] = {"first_refusal": refusal, "reserving_calls": reserve_lines}
    return _ReceiptViolations(reserving - pinned, pinned - reserving, late)


def _revert_receipt_calls(functions: dict[str, FunctionFacts]) -> list[tuple[int, bool]]:
    return [(line, _is_lookup_only(node)) for name, line, node in functions[_REVERT_ROUTE].calls if name == _RECEIPT_RESERVE]


def test_receipt_routes_refuse_before_they_reserve(functions: dict[str, FunctionFacts]) -> None:
    assert _receipt_violations(functions) == _ReceiptViolations(frozenset(), frozenset(), {})
    assert len(functions[_REVERT_ROUTE].exceptional_prechecks) == 1
    # Both the initial replay and the stale-head retry must leave absent
    # and expired receipts untouched. Only the admitted branch may reserve.
    assert [lookup_only for _, lookup_only in _revert_receipt_calls(functions)] == [True, True, False]


def _refusal_origins(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> dict[str, list[int]]:
    """Each refusing site or choke, with the lines of its refusal calls."""
    origins: dict[str, list[int]] = {}

    def add(key: str, names: frozenset[str]) -> None:
        if key in functions:
            origins[key] = sorted({*origins.get(key, []), *(line for name, line, _node in functions[key].calls if name in names)})

    for key, (_targets, disposition) in _LOAD_SITES.items():
        if isinstance(disposition, Refuses):
            add(key, refusing)
        elif isinstance(disposition, RefusesThrough) and disposition.choke in functions:
            add(key, frozenset({functions[disposition.choke].name}))
            add(disposition.choke, refusing)
        elif isinstance(disposition, Behind):
            for choke in disposition.chokes:
                add(choke, refusing)
        elif isinstance(disposition, RefusedByCaller):
            for caller in disposition.callers:
                add(caller, refusing)
    return origins


def _walk_to_routes(
    functions: dict[str, FunctionFacts], refusing: frozenset[str]
) -> tuple[dict[str, list[BroadArm]], frozenset[str], frozenset[str]]:
    """Walk from every refusal up its callers to the routes.

    Returns the broad arms whose ``try`` body covers a refusal or a call toward
    one, the functions where the walk stopped on an ambiguous name, and the
    routes reached. A caller is any function that references the name (a
    callback passed by name is a caller); a nested function's callers are its
    enclosing function and that function's other nested functions.
    """
    definitions: dict[str, int] = defaultdict(int)
    for facts in functions.values():
        if not facts.stub:
            definitions[facts.name] += 1
    arms: dict[str, list[BroadArm]] = defaultdict(list)
    index = _reference_index(functions)
    stopped: set[str] = set()
    routes: set[str] = set()

    def note(key: str, lines: list[int]) -> None:
        for arm in functions[key].arms_enclosing(lines):
            if arm not in arms[key]:
                arms[key].append(arm)

    for origin, lines in _refusal_origins(functions, refusing).items():
        note(origin, lines)
        queue, seen = [origin], {origin}
        while queue:
            key = queue.pop()
            facts = functions[key]
            if facts.route_method is not None:
                routes.add(key)
                continue
            callers = _referrers(functions, index, key)
            if not _is_nested(functions, key) and definitions[facts.name] != 1:
                if key not in _PINNED_CALLERS:
                    stopped.add(key)
                    continue
                callers = {caller: lines for caller, lines in callers.items() if caller in _PINNED_CALLERS[key]}
            for caller, caller_lines in callers.items():
                note(caller, caller_lines)
                if caller not in seen:
                    seen.add(caller)
                    queue.append(caller)
    return {key: sorted(found, key=lambda arm: arm.line) for key, found in arms.items()}, frozenset(stopped), frozenset(routes)


def test_the_walk_reaches_the_fixed_routes(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    _arms, _stopped, routes = _walk_to_routes(functions, refusing)
    expected = {key for key in _KNOWN_REFUSING_SITES if key in functions and functions[key].route_method is not None}
    assert expected and expected <= routes, sorted(expected - routes)


def test_the_walk_never_stops_on_an_unpinned_ambiguous_name(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    _arms, stopped, _routes = _walk_to_routes(functions, refusing)
    assert sorted(stopped) == []


def test_pinned_callers_reference_their_hop(functions: dict[str, FunctionFacts]) -> None:
    index = _reference_index(functions)
    assert _referrers(functions, index, _VERSION_LIST) == {}
    unreferenced = {
        key: sorted(callers - set(_referrers(functions, index, key))) if key in functions else ["<hop not found>"]
        for key, callers in _PINNED_CALLERS.items()
    }
    assert {key: missing for key, missing in unreferenced.items() if missing} == {}


def _broad_arm_violations(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> dict[str, tuple[int | None, int | None]]:
    """Mismatched (pinned, observed) counts of unproven arms, by function."""
    arms, _stopped, _routes = _walk_to_routes(functions, refusing)
    unproven = {key: len([arm for arm in found if arm.proven is None]) for key, found in arms.items()}
    observed = {key: count for key, count in unproven.items() if count}
    pinned = {key: len(reasons) for key, reasons in _ARM_REASONS.items()}
    return {key: (pinned.get(key), observed.get(key)) for key in pinned.keys() | observed.keys() if pinned.get(key) != observed.get(key)}


def test_broad_except_arms_between_a_refusal_and_its_routes_are_dispositioned(
    functions: dict[str, FunctionFacts], refusing: frozenset[str]
) -> None:
    assert _broad_arm_violations(functions, refusing) == {}


def test_turn_recovery_arm_covers_only_post_admission_crash_handling(functions: dict[str, FunctionFacts]) -> None:
    turn = functions[_TURN_RUNNER]
    (crash_line,) = [line for name, line, _ in turn.calls if name == "_handle_plugin_crash"]
    (arm,) = turn.arms_enclosing([crash_line])
    assert arm.proven is None
    (compose_line,) = [line for name, line, _ in turn.calls if name == "compose"]
    assert compose_line < arm.body_start
    assert not turn.arms_enclosing([line for name, line, _ in turn.calls if name == _TURN_ADMISSION])


def _provider_sites(functions: dict[str, FunctionFacts]) -> dict[str, list[int]]:
    return {
        key: [line for name, line, _node in facts.calls if name in _PROVIDER_CALLS]
        for key, facts in functions.items()
        if facts.call_names() & _PROVIDER_CALLS
    }


_AFTER_TURN_ADMISSION = "after_turn_admission"
# Every call that reaches a model provider. The composer service's provider
# entries are called only after the turn admission (proved by line order in
# the same function); the gateway calls inside the composer package run only
# beneath those entries; the rest send no stored composition state.
_PROVIDER_SITES: dict[str, str] = {
    _TURN_RUNNER: _AFTER_TURN_ADMISSION,
    "web/composer/provider_gateway.py:_litellm_acompletion": "the gateway's single provider call; reached through the calls below",
    "web/composer/provider_gateway.py:ProviderGateway._call_llm": "composer gateway beneath compose",
    "web/composer/provider_gateway.py:ProviderGateway._call_text_llm": "composer gateway; runs beneath a composer service entry",
    "web/composer/pipeline_planner.py:_complete_planner_provider": "planner call beneath compose",
    "web/composer/pipeline_planner.py:_plan_pipeline_inner.call_model_body": "planner call beneath compose",
    "web/composer/advisor_checkpoint.py:AdvisorCheckpointOwner._call_advisor_with_audit_body": "advisor call beneath compose",
    "web/sessions/_auto_title.py:_maybe_auto_title_session_required": "sends only the user's first message and a fixed prompt",
    "web/execution/routes.py:create_execution_router.evaluate_run_diagnostics": (
        "sends a run's diagnostics snapshot; the run was admitted at run start"
    ),
    "plugins/transforms/llm/providers/bedrock.py:_LiteLLMSDKAdapter.create": "a pipeline row's model call inside an admitted run",
    "web/_aws_ecs_acceptance/bedrock.py:verify_bedrock": "an operator acceptance probe; no session state",
}


def test_provider_calls_run_after_the_turn_admission(functions: dict[str, FunctionFacts]) -> None:
    # A reintroduced call to the retired entry must fail even inside a pinned caller.
    assert [key for key, facts in functions.items() if "compose_recovery" in facts.references] == []
    sites = _provider_sites(functions)
    assert sorted(sites) == sorted(_PROVIDER_SITES)
    early: dict[str, object] = {}
    for key, lines in sites.items():
        if _PROVIDER_SITES[key] != _AFTER_TURN_ADMISSION:
            continue
        admission = [line for name, line, _node in functions[key].calls if name == _TURN_ADMISSION]
        if len(admission) != 1 or admission[0] >= min(lines):
            early[key] = {"admission": admission, "provider_calls": lines}
    assert early == {}


def test_the_composer_service_exposes_only_the_admitted_provider_entries() -> None:
    protocol = next(
        node
        for parsed in iter_gate_sources(SRC / "web" / "composer")
        if parsed.path.name == "protocol.py"
        for node in ast.walk(parsed.tree)
        if isinstance(node, ast.ClassDef) and node.name == "ComposerService"
    )
    entries = {node.name for node in protocol.body if isinstance(node, ast.AsyncFunctionDef)}
    assert entries == {"compose", "explain_run_diagnostics"}


_ATTEST_ROUTE = "web/sessions/routes/workflow/reviews.py:create_reviews_router.attest_review"


class _ChangeRouteRefusal(ast.NodeTransformer):
    def __init__(self, qualname: str, *, target: str = _CHECKPOINT_REFUSAL, wrap: bool = False) -> None:
        self.factory, _, self.route = qualname.rpartition(".")
        self.target = target
        self.wrap = wrap
        self.matches = 0

    def visit_Module(self, node: ast.Module) -> ast.Module:
        body = node.body
        if self.factory:
            (factory,) = (stmt for stmt in body if isinstance(stmt, ast.FunctionDef) and stmt.name == self.factory)
            body = factory.body
        (route,) = (stmt for stmt in body if isinstance(stmt, ast.AsyncFunctionDef) and stmt.name == self.route)
        self.generic_visit(route)
        assert self.matches == 1, f"expected one {self.target} call in {self.route}, found {self.matches}"
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.ExceptHandler:
        # Leave the inconsistent-record handler intact when removing the live check.
        if self.target != _PENDING_EVENT_REFUSAL:
            self.generic_visit(node)
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.stmt | None:
        # Both the fork and the turn consume the result of their admission check.
        return self._change_call(node)

    def visit_Expr(self, node: ast.Expr) -> ast.stmt | None:
        return self._change_call(node)

    def _change_call(self, node: ast.Expr | ast.Assign) -> ast.stmt | None:
        call = node.value.value if isinstance(node.value, ast.Await) else node.value
        if not isinstance(call, ast.Call) or _callee(call.func) != self.target:
            return node
        self.matches += 1
        if not self.wrap:
            return None
        wrapped = ast.Try(
            body=[node],
            handlers=[ast.ExceptHandler(type=ast.Name(id="Exception", ctx=ast.Load()), name=None, body=[ast.Pass()])],
            orelse=[],
            finalbody=[],
        )
        return ast.fix_missing_locations(ast.copy_location(wrapped, node))


class _DropCallKeyword(ast.NodeTransformer):
    """Remove one keyword from a particular lookup, leaving the other intact."""

    def __init__(self, qualname: str, *, callee: str, keyword: str, line: int) -> None:
        self.factory, _, self.route = qualname.rpartition(".")
        self.callee = callee
        self.keyword = keyword
        self.line = line
        self.matches = 0

    def visit_Module(self, node: ast.Module) -> ast.Module:
        body = node.body
        if self.factory:
            (factory,) = (stmt for stmt in body if isinstance(stmt, ast.FunctionDef) and stmt.name == self.factory)
            body = factory.body
        (route,) = (stmt for stmt in body if isinstance(stmt, ast.AsyncFunctionDef) and stmt.name == self.route)
        self.generic_visit(route)
        assert self.matches == 1, f"expected one {self.callee} call passing {self.keyword} in {self.route}, found {self.matches}"
        return node

    def visit_Call(self, node: ast.Call) -> ast.Call:
        self.generic_visit(node)
        if node.lineno != self.line or _callee(node.func) != self.callee or not _is_lookup_only(node):
            return node
        self.matches += 1
        node.keywords = [keyword for keyword in node.keywords if keyword.arg != self.keyword]
        return node


class _AddHydrationSite(ast.NodeTransformer):
    def visit_Module(self, node: ast.Module) -> ast.Module:
        node.body.extend(ast.parse("def gate_control_load(record):\n    return state_from_record(record)\n").body)
        return node


def _mutated_modules(mutations: dict[str, ast.NodeTransformer]) -> Iterator[tuple[str, ast.Module]]:
    for module, tree in _parsed_modules(SRC):
        if module in mutations:
            changed = mutations[module].visit(tree)
            assert isinstance(changed, ast.Module)
            tree = changed
        yield module, tree


def test_control_detects_deleted_refusals(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    attest_module, attest_route = _ATTEST_ROUTE.split(":")
    fork_module, fork_route = _FORK_ROUTE.split(":")
    changed = _scan_modules(
        _mutated_modules({attest_module: _ChangeRouteRefusal(attest_route), fork_module: _ChangeRouteRefusal(fork_route)})
    )
    changed_refusing = refusers(changed)
    assert _silent_refusal_sites(changed, changed_refusing) == sorted([_ATTEST_ROUTE, _FORK_ROUTE])
    violations = _receipt_violations(changed)
    assert not violations.unpinned and not violations.missing
    assert violations.late.keys() == {_FORK_ROUTE}
    assert violations.late[_FORK_ROUTE].keys() == {_CHECKPOINT_REFUSAL}
    assert violations.late[_FORK_ROUTE][_CHECKPOINT_REFUSAL]["first_refusal"] is None
    assert violations.late[_FORK_ROUTE][_CHECKPOINT_REFUSAL]["reserving_calls"]

    assert _silent_refusal_sites(functions, refusing) == []
    assert _receipt_violations(functions) == _ReceiptViolations(frozenset(), frozenset(), {})


def test_control_detects_deleted_revert_pending_event_precheck(functions: dict[str, FunctionFacts]) -> None:
    module, route = _REVERT_ROUTE.split(":")
    changed = _scan_modules(_mutated_modules({module: _ChangeRouteRefusal(route, target=_PENDING_EVENT_REFUSAL)}))
    assert changed[_REVERT_ROUTE].exceptional_prechecks == functions[_REVERT_ROUTE].exceptional_prechecks
    (reserve_line,) = [line for line, lookup_only in _revert_receipt_calls(functions) if not lookup_only]
    assert _receipt_violations(changed) == _ReceiptViolations(
        frozenset(),
        frozenset(),
        {_REVERT_ROUTE: {_PENDING_EVENT_REFUSAL: {"first_refusal": None, "reserving_calls": [reserve_line]}}},
    )
    assert _receipt_violations(functions) == _ReceiptViolations(frozenset(), frozenset(), {})


def test_control_detects_a_lookup_that_can_take_over_an_expired_receipt(functions: dict[str, FunctionFacts]) -> None:
    """Without ``takeover_expired=False`` the revert's first lookup can reserve, ahead of both refusals."""
    module, route = _REVERT_ROUTE.split(":")
    (lookup_line, _), (retry_line, _), (reserve_line, _) = _revert_receipt_calls(functions)
    mutation = _DropCallKeyword(route, callee=_RECEIPT_RESERVE, keyword="takeover_expired", line=lookup_line)
    changed = _scan_modules(_mutated_modules({module: mutation}))
    assert _revert_receipt_calls(changed) == [(lookup_line, False), (retry_line, True), (reserve_line, False)]
    violations = _receipt_violations(changed)
    assert not violations.unpinned and not violations.missing
    assert violations.late.keys() == {_REVERT_ROUTE}
    assert violations.late[_REVERT_ROUTE].keys() == set(_RECEIPT_OBLIGATIONS[_REVERT_ROUTE])
    for late in violations.late[_REVERT_ROUTE].values():
        assert late["reserving_calls"] == [lookup_line, reserve_line]

    assert _receipt_violations(functions) == _ReceiptViolations(frozenset(), frozenset(), {})


def test_control_detects_new_load_site(functions: dict[str, FunctionFacts]) -> None:
    module, _route = _ATTEST_ROUTE.split(":")
    changed = _scan_modules(_mutated_modules({module: _AddHydrationSite()}))
    assert _disposition_violations(changed) == _DispositionViolations({f"{module}:gate_control_load": ["state_from_record"]}, [], {})

    assert _disposition_violations(functions) == _DispositionViolations({}, [], {})


def test_control_detects_new_broad_except_arm(functions: dict[str, FunctionFacts], refusing: frozenset[str]) -> None:
    module, route = _FORK_ROUTE.split(":")
    turn_module, turn = _TURN_RUNNER.split(":")
    changed = _scan_modules(
        _mutated_modules(
            {
                module: _ChangeRouteRefusal(route, wrap=True),
                turn_module: _ChangeRouteRefusal(turn, target=_TURN_ADMISSION, wrap=True),
            }
        )
    )
    assert _broad_arm_violations(changed, refusers(changed)) == {
        _FORK_ROUTE: (1, 2),
        _TURN_RUNNER: (1, 2),
    }

    assert _broad_arm_violations(functions, refusing) == {}
