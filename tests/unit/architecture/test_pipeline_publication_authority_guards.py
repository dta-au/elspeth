"""Exact reviewed publication guard order; this test grants no authority.

The recipe records the order, the branch and the condition of the named guards
and writes, and the content of each ``if`` arm. It does not track the values
that guard operands are given earlier in a body, and it names the writes it
knows: ``test_session_db_mutation_authority`` owns the inventory of writers.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[3] / "src/elspeth/web/sessions/service.py"

# The settlement transaction, then the two bodies that record a revocation.
_REVIEWED_BODIES = (
    ("_settle_pipeline_composition_proposal", "_sync"),
    ("_record_composer_revocation_on_connection",),
    ("_record_required_composer_revocation_sync",),
)
_GUARD_CALLS = frozenset(
    {
        "_verify_pipeline_lifecycle_authority",
        "enter_context",
        "prove_revocation_composer_binding_on_connection",
        "require_composer_settlement_actor_on_connection",
    }
)
_WRITE_CALLS = frozenset(
    {
        "_insert_composition_state",
        "_insert_transition_assistant",
        "_record_auto_commit_revocation_on_connection",
        "_record_composer_revocation_on_connection",
        "create_pipeline_candidate_pending",
    }
)
_DML = frozenset({"delete", "insert", "update"})


def _called_name(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    if isinstance(node.func, ast.Name):
        return node.func.id
    return node.func.attr if isinstance(node.func, ast.Attribute) else None


def _function(tree: ast.Module, path: tuple[str, ...]) -> ast.FunctionDef | ast.AsyncFunctionDef:
    scope: ast.AST = tree
    for name in path:
        matches = [node for node in ast.walk(scope) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
        assert len(matches) == 1, (name, len(matches))
        scope = matches[0]
    assert isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
    return scope


# Statements and expressions that evaluate everything they hold, once and in
# place. Any other construct may skip, repeat or defer its content.
_STRAIGHT_LINE = (
    *(ast.AnnAssign, ast.Assign, ast.AugAssign, ast.Expr, ast.With),
    *(ast.Attribute, ast.BinOp, ast.Call, ast.Constant, ast.Dict, ast.FormattedValue, ast.JoinedStr, ast.List, ast.Name),
    *(ast.NamedExpr, ast.Set, ast.Slice, ast.Starred, ast.Subscript, ast.Tuple, ast.UnaryOp, ast.keyword, ast.withitem),
)
_BRANCH_STATEMENTS = (ast.AnnAssign, ast.Assign, ast.AugAssign, ast.Delete, ast.Expr)


def _straight_line(node: ast.AST) -> bool:
    return isinstance(node, _STRAIGHT_LINE) or (isinstance(node, ast.Compare) and len(node.ops) == 1)


def _effects(node: ast.AST, arm: str) -> Iterator[str]:
    """Yield guards, writes and exits in evaluation order, each under its branch arm.

    ``+`` and ``-`` mark the arms of an ``if``, whose plain statements are
    recorded in full, and ``~`` marks content that may not run exactly once.
    """
    if isinstance(node, ast.If):
        yield f"{arm}if {ast.unparse(node.test)}"
        yield from _effects(node.test, arm)
        for statement in node.body:
            yield from _effects(statement, arm + "+")
        for statement in node.orelse:
            yield from _effects(statement, arm + "-")
        return
    if isinstance(node, ast.With):
        for item in node.items:
            yield f"{arm}with {ast.unparse(item.context_expr)}"
    if isinstance(node, ast.Return):
        if node.value is not None:
            yield from _effects(node.value, arm)
        yield f"{arm}return" if node.value is None else f"{arm}return {ast.unparse(node.value)}"
        return
    if isinstance(node, ast.Raise):
        yield f"{arm}raise {'' if node.exc is None else _called_name(node.exc)}"
        return
    if {"+", "-"} & set(arm) and isinstance(node, _BRANCH_STATEMENTS):
        yield f"{arm}do {ast.unparse(node)}"
    inner = arm if _straight_line(node) else arm + "~"
    for child in ast.iter_child_nodes(node):
        yield from _effects(child, inner)
    name = _called_name(node)
    if name in _GUARD_CALLS:
        yield f"{arm}guard {ast.unparse(node)}"
    elif name in _WRITE_CALLS:
        yield f"{arm}write {name}"
    elif name == "execute" and any(isinstance(call, ast.Call) and _called_name(call) in _DML for call in ast.walk(node)):
        yield f"{arm}write {ast.unparse(node)}"


def _guard_recipe(tree: ast.Module) -> tuple[str, ...]:
    recipe: list[str] = []
    for path in _REVIEWED_BODIES:
        recipe.append(f"# {path[-1]}")
        for statement in _function(tree, path).body:
            recipe.extend(_effects(statement, ""))
    return tuple(recipe)


_EXPECTED_GUARD_RECIPE = (
    "# _sync",
    "with self._session_process_locked_begin(sid)",
    "with self._session_write_lock(conn, sid)",
    "with contextlib.ExitStack()",
    "if row is None",
    "+raise KeyError",
    "if len(creation_rows) != 1",
    "+raise AuditIntegrityError",
    "guard _verify_pipeline_lifecycle_authority(conn, service=self, authority=authority)",
    "if authority.proposal.draft_hash != draft_hash",
    "+raise StaleComposeStateError",
    "if dispatch.tool_call_id != authority.row.tool_call_id",
    "+raise AuditIntegrityError",
    "if dispatch.arguments_hash != semantic_redacted_pipeline_arguments_hash(authority.row.arguments_redacted_json)",
    "+raise AuditIntegrityError",
    "if _persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=dispatch) != (state_content_hash,)",
    "+raise AuditIntegrityError",
    "if authority.row.status == 'committed'",
    "+if len(terminal_rows) != 1 or terminal_rows[0].event_type != 'proposal.accepted'",
    "++raise AuditIntegrityError",
    "+if authority.row.audit_event_id != UUID(terminal_rows[0].id)",
    "++raise AuditIntegrityError",
    "+if authority.row.committed_state_id is None",
    "++raise AuditIntegrityError",
    "+do committed_row = conn.execute(select(composition_states_table).where(composition_states_table.c.session_id == sid).where(composition_states_table.c.id == str(authority.row.committed_state_id))).one_or_none()",
    "+if committed_row is None",
    "++raise AuditIntegrityError",
    "+do committed_record = self._row_to_state_record(committed_row)",
    "+do committed_hash = composition_content_hash(state_from_committed_record(committed_record))",
    "+if committed_hash != state_content_hash",
    "++raise AuditIntegrityError",
    "+if deep_thaw(committed_record.composer_meta) != deep_thaw(final_composer_metadata)",
    "++raise AuditIntegrityError",
    "+return (self._read_pipeline_settlement_replay(conn, authority=authority, accepted_payload=terminal_rows[0].payload, candidate=committed_record, prepared_interpretations=prepared_interpretations, transition_assistant=transition_assistant), False)",
    "if authority.row.status != 'pending'",
    "+raise ProposalStateConflictError",
    "if terminal_rows",
    "+raise AuditIntegrityError",
    "if required_trust_mode is not None",
    "+do current_trust_mode = conn.execute(select(sessions_table.c.trust_mode).where(sessions_table.c.id == sid)).scalar_one()",
    "+if current_trust_mode != required_trust_mode",
    "++if finish_once_work is not None",
    "+++if running is None or current_trust_mode != 'explicit_approve' or required_trust_mode != 'auto_commit'",
    "++++raise AuditIntegrityError",
    "+++do binding = prove_revocation_composer_binding_on_connection(conn, running, user_message_id=authority.row.user_message_id, actor=authority.creation_actor if authority.creation_actor is not None else '')",
    "+++guard prove_revocation_composer_binding_on_connection(conn, running, user_message_id=authority.row.user_message_id, actor=authority.creation_actor if authority.creation_actor is not None else '')",
    "+++do require_composer_settlement_actor_on_connection(conn, running, actor=actor)",
    "+++guard require_composer_settlement_actor_on_connection(conn, running, actor=actor)",
    "+++if authority.creation_schema != 'pipeline_proposal_created.v3' or authority.composer_operation != binding",
    "++++raise AuditIntegrityError",
    "+++return (_ComposerRevocationRequired(running, authority, dispatch, actor, state_content_hash), False)",
    "++if running is not None",
    "+++do self._record_composer_revocation_on_connection(conn, running=running, authority=authority, dispatch=dispatch, actor=actor, current_trust_mode=current_trust_mode, expected_content_hash=state_content_hash)",
    "+++write _record_composer_revocation_on_connection",
    "++-do publication_scope.enter_context(self._session_composer_mutation_transaction(conn, session_id=sid, session_operation_context=session_operation_context, expected_kind=operation_kind))",
    "++-guard publication_scope.enter_context(self._session_composer_mutation_transaction(conn, session_id=sid, session_operation_context=session_operation_context, expected_kind=operation_kind))",
    "++-do _record_auto_commit_revocation_on_connection(conn, session_id=sid, proposal_id=pid, required_trust_mode=required_trust_mode, current_trust_mode=current_trust_mode, actor=actor, created_at=now)",
    "++-write _record_auto_commit_revocation_on_connection",
    "++return (TrustModeAutoCommitRevokedError(sid, required=required_trust_mode, current=current_trust_mode), False)",
    "guard publication_scope.enter_context(self._session_composer_mutation_transaction(conn, session_id=sid, session_operation_context=session_operation_context, expected_kind=operation_kind))",
    "if settlement_binding is not None",
    "+if running is None or authority.creation_schema != 'pipeline_proposal_created.v3' or authority.composer_operation != settlement_binding",
    "++raise AuditIntegrityError",
    "+do require_composer_settlement_actor_on_connection(conn, running, actor=actor)",
    "+guard require_composer_settlement_actor_on_connection(conn, running, actor=actor)",
    "if type(authority.proposal.base) is AbsentBase",
    "+if current_row is not None",
    "++raise StaleComposeStateError",
    "+do derived_from_state_id = None",
    "-if type(authority.proposal.base) is PresentBase",
    "-+if current_row is None or current_row.id != str(authority.proposal.base.state_id)",
    "-++raise StaleComposeStateError",
    "-+do current_record = self._row_to_state_record(current_row)",
    "-+do current_hash = composition_content_hash(state_from_committed_record(current_record))",
    "-+if current_hash != authority.proposal.base.composition_content_hash",
    "-++raise StaleComposeStateError",
    "-+do derived_from_state_id = str(authority.proposal.base.state_id)",
    "--raise AuditIntegrityError",
    "write _insert_composition_state",
    "~~write create_pipeline_candidate_pending",
    "~~if inserted.event.id != draft.event_id or inserted.event.composition_state_id != UUID(state_id)",
    "~~+raise AuditIntegrityError",
    "~~if inserted.produced_state is not None",
    "~~+do final_state = inserted.produced_state",
    "if transition_assistant is not None",
    "+do transition_message = self._insert_transition_assistant(conn, session_id=sid, state_id=str(final_state.id), content=transition_assistant.content, raw_content=transition_assistant.raw_content, created_at=now, session_operation_context=session_operation_context)",
    "+write _insert_transition_assistant",
    "+do assistant_binding = TransitionAssistantBinding(message_id=str(transition_message.id), final_state_id=str(final_state.id), content_hash=hashlib.sha256(transition_message.content.encode('utf-8')).hexdigest(), raw_content_hash=hashlib.sha256(transition_message.raw_content.encode('utf-8')).hexdigest() if transition_message.raw_content is not None else None)",
    "write conn.execute(insert(proposal_events_table).values(id=event_id, session_id=sid, proposal_id=pid, event_type='proposal.accepted', actor=actor, payload=terminal_payload, created_at=now))",
    "write conn.execute(update(composition_proposals_table).where(composition_proposals_table.c.session_id == sid).where(composition_proposals_table.c.id == pid).where(composition_proposals_table.c.status == 'pending').values(status='committed', committed_state_id=state_id, audit_event_id=event_id, updated_at=now))",
    "if settled.rowcount != 1",
    "+raise AuditIntegrityError",
    "return (PipelineProposalSettlementResult(proposal=replace(_proposal_record_from_row(settled_row), pipeline_metadata=_pipeline_public_metadata(authority)), state=final_state, accepted_state=accepted_state, interpretation_events=tuple(interpretation_events), transition_message=transition_message), True)",
    "# _record_composer_revocation_on_connection",
    "guard prove_revocation_composer_binding_on_connection(conn, running, user_message_id=authority.row.user_message_id, actor=authority.creation_actor if authority.creation_actor is not None else '')",
    "guard require_composer_settlement_actor_on_connection(conn, running, actor=actor)",
    "if authority.creation_schema != 'pipeline_proposal_created.v3' or authority.composer_operation != binding or authority.row.session_id != running.claim.session_id or (authority.row.status != 'pending') or (authority.row.user_message_id is None) or (current_trust_mode != 'explicit_approve')",
    "+raise AuditIntegrityError",
    "if terminals is not None or current != current_trust_mode",
    "+raise AuditIntegrityError",
    "if dispatch.tool_call_id != authority.row.tool_call_id or dispatch.arguments_hash != semantic_redacted_pipeline_arguments_hash(authority.row.arguments_redacted_json) or _persisted_pipeline_dispatch_content_hashes(conn, session_id=sid, dispatch=dispatch) != (expected_content_hash,)",
    "+raise AuditIntegrityError",
    "if len(existing) > 1",
    "+raise AuditIntegrityError",
    "if existing",
    "+do record = _proposal_event_record_from_row(existing[0])",
    "+if record.actor != actor or deep_thaw(record.payload) != payload",
    "++raise AuditIntegrityError",
    "+return record",
    "write conn.execute(insert(proposal_events_table).values(id=event_id, session_id=sid, proposal_id=pid, event_type='auto_commit.revoked', actor=actor, payload=payload, created_at=self._now()))",
    "return _proposal_event_record_from_row(conn.execute(select(proposal_events_table).where(proposal_events_table.c.id == event_id)).one())",
    "# _record_required_composer_revocation_sync",
    "if type(eligibility) is not _ComposerRevocationRequired",
    "+raise AuditIntegrityError",
    "with self._session_process_locked_begin(sid)",
    "with self._session_write_lock(conn, sid)",
    "if len(creations) != 1",
    "+raise AuditIntegrityError",
    "guard _verify_pipeline_lifecycle_authority(conn, service=self, authority=current)",
    "if current != eligibility.authority",
    "+raise AuditIntegrityError",
    "write _record_composer_revocation_on_connection",
    "if current.composer_operation is None or current.row.user_message_id is None",
    "+raise AuditIntegrityError",
    "return ComposerRevocationSQLResult(record, ComposerRevocationExpected(sid, pid, eligibility.actor, expected))",
)


def _service_tree() -> ast.Module:
    return ast.parse(SERVICE.read_text(encoding="utf-8"))


def _statement_lists(function: ast.AST) -> Iterator[list[ast.stmt]]:
    for node in ast.walk(function):
        for _, value in ast.iter_fields(node):
            if isinstance(value, list) and value and all(isinstance(item, ast.stmt) for item in value):
                yield value


def _own_guard(statement: ast.stmt) -> bool:
    """Whether the statement itself, not one nested in it, is a refusal or a guard call."""
    if isinstance(statement, ast.If):
        return isinstance(statement.body[-1], ast.Raise)
    return isinstance(statement, (ast.Assign, ast.Expr)) and any(_called_name(node) in _GUARD_CALLS for node in ast.walk(statement))


def test_approved_pipeline_publication_guards_match_reviewed_source() -> None:
    assert _guard_recipe(_service_tree()) == _EXPECTED_GUARD_RECIPE


@pytest.mark.parametrize("path", _REVIEWED_BODIES, ids=lambda path: path[-1])
def test_removing_any_one_publication_guard_is_refused(path: tuple[str, ...]) -> None:
    tree = _service_tree()
    removed = 0
    for statements in list(_statement_lists(_function(tree, path))):
        for index, statement in enumerate(statements):
            if not _own_guard(statement):
                continue
            statements[index] = ast.Pass()
            assert _guard_recipe(tree) != _EXPECTED_GUARD_RECIPE, ast.unparse(statement)
            statements[index] = statement
            removed += 1
    # Each refusal is one ``raise``; the rest are the guard calls.
    section = "\n".join(_EXPECTED_GUARD_RECIPE).split(f"# {path[-1]}\n")[1].split("\n# ")[0].splitlines()
    unconditional_raises = 1 if path[-1] == "_sync" else 0  # the malformed-base ``else`` arm has no test of its own
    assert removed == sum(line.lstrip("+-~").startswith(("raise", "guard")) for line in section) - unconditional_raises


@pytest.mark.parametrize(
    ("path", "write", "guard"),
    [
        (_REVIEWED_BODIES[0], "_insert_composition_state", "enter_context"),
        (_REVIEWED_BODIES[0], "_insert_composition_state", "derive_proposal_composer_binding_on_connection"),
        (_REVIEWED_BODIES[1], "execute", "require_composer_settlement_actor_on_connection"),
        (_REVIEWED_BODIES[2], "_record_composer_revocation_on_connection", "_verify_pipeline_lifecycle_authority"),
    ],
)
def test_moving_a_write_before_its_guard_is_refused(path: tuple[str, ...], write: str, guard: str) -> None:
    tree = _service_tree()
    function = _function(tree, path)
    body = next((node.body for node in function.body if isinstance(node, ast.With)), function.body)
    calls = [{_called_name(node) for node in ast.walk(statement)} for statement in body]
    source = max(index for index, names in enumerate(calls) if write in names and (write != "execute" or "insert" in names))
    target = next(index for index, names in enumerate(calls) if guard in names and not isinstance(body[index], ast.If))
    assert target < source
    body.insert(target, body.pop(source))
    assert _guard_recipe(tree) != _EXPECTED_GUARD_RECIPE


_HOLDERS = {
    "and": "False and HELD",
    "conditional-expression": "HELD if False else None",
    "lambda": "lambda: HELD",
    "list-comprehension": "[HELD for _ in ()]",
    "generator": "(HELD for _ in (1,))",
    "chained-comparison": "1 < 0 < HELD",
    "if": "if False:\n    HELD",
    "match": "match 0:\n    case 1:\n        HELD",
    "handler": "try:\n    pass\nexcept ZeroDivisionError:\n    HELD",
    "group-handler": "try:\n    pass\nexcept* ZeroDivisionError:\n    HELD",
    "loop": "for _ in ():\n    HELD",
    "nested-function": "def later():\n    HELD",
    "nested-coroutine": "async def later():\n    HELD",
    "nested-class": "class Later:\n    HELD",
    "suppression": "with contextlib.suppress(Exception):\n    HELD",
}


class _Hold(ast.NodeTransformer):
    def __init__(self, held: ast.expr) -> None:
        self.held = held

    def visit_Name(self, node: ast.Name) -> ast.expr:
        return self.held if node.id == "HELD" else node


@pytest.mark.parametrize("holder", _HOLDERS.values(), ids=_HOLDERS)
@pytest.mark.parametrize(
    ("path", "guard"),
    [
        (_REVIEWED_BODIES[0], "_verify_pipeline_lifecycle_authority"),
        (_REVIEWED_BODIES[1], "prove_revocation_composer_binding_on_connection"),
        (_REVIEWED_BODIES[1], "require_composer_settlement_actor_on_connection"),
        (_REVIEWED_BODIES[2], "_verify_pipeline_lifecycle_authority"),
    ],
)
def test_making_a_publication_guard_conditional_is_refused(path: tuple[str, ...], guard: str, holder: str) -> None:
    tree = _service_tree()
    statements, index = next(
        (statements, index)
        for statements in _statement_lists(_function(tree, path))
        for index, statement in enumerate(statements)
        if isinstance(statement, (ast.Assign, ast.Expr)) and _called_name(statement.value) == guard
    )
    statement = statements[index]
    assert isinstance(statement, (ast.Assign, ast.Expr))
    statements[index] = _Hold(statement.value).visit(ast.parse(holder).body[0])
    compile(ast.fix_missing_locations(tree), "service.py", "exec")
    assert _guard_recipe(tree) != _EXPECTED_GUARD_RECIPE


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("record = _proposal_event_record_from_row(existing[0])\n", "record = _proposal_event_record_from_row(existing[-1])\n"),
        ('immutable replay mismatch")\n            return record\n', 'immutable replay mismatch")\n            return None\n'),
    ],
    ids=("replayed-row", "replayed-result"),
)
def test_changing_a_replay_arm_or_its_result_is_refused(before: str, after: str) -> None:
    source = SERVICE.read_text(encoding="utf-8")
    assert source.count(before) == 1
    assert _guard_recipe(ast.parse(source.replace(before, after))) != _EXPECTED_GUARD_RECIPE
