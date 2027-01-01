"""Closed routes for use, refusal, grant and import writes.

Provisioning belongs to the Landscape gate. Check each connection transfer,
including imports, private settlement callbacks and prior-image readers.
"""

from __future__ import annotations

import ast
import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from functools import lru_cache

from tests.unit.architecture import test_web_landscape_mutation_fencing as fence

type _Key = tuple[str, str]
type _Function = ast.FunctionDef | ast.AsyncFunctionDef

_PREFIX = "elspeth.core.payload_ledger."
_BUSINESS = "elspeth.core.landscape."
_USE = "uses.write_uses_on"
_SITE = "row_references.settle_on"
_SINK_RETRY = "execution.result_payloads.SinkPayloads.acquire"
_PRIOR_MEMBERS = "cls(writer, frozenset(rows), ()).publish_on"
_CALL_RESPONSE = "publication._replace(request_ref=call.request_ref).publish_on"
_HEADER = "admission._check_header"
_INHERIT = "inheritance.inherit_on"
_ADMIT = "admission.admit_run_on"
_CHILD = "_settle_children_on"
_TRANSITION = "self._transition_on"

# There is no auxiliary writer for a staged file. All site and admission
# evidence follows the business connection, including inherited uses.
_OPERATIONS: dict[str, tuple[str, ...]] = {
    _USE: (),
    _INHERIT: (),
    _SITE: (_USE,),
    _HEADER: (_USE,),
    _ADMIT: (_HEADER, _HEADER, _INHERIT),
    "admission.matches_admission_on": (_HEADER, _INHERIT),
    "admission.load_admission_on": (_HEADER,),
}
_INDEPENDENT = {
    "store.LedgerStore.register.save": (_USE,),
    "store.LedgerStore.record_file_failure.save": (),
    "rejections._save_refusals.save": (),
    "grants.ShareGrants.create": (_USE,),
    "grants.ShareGrants.close": (),
    "grants.ShareGrants._decide_import": (_USE,),
}
# Both store callbacks forward the fenced connection to the table's existing writer.
_WRITERS = {_USE, _INHERIT, *_INDEPENDENT} - {"store.LedgerStore.register.save", "store.LedgerStore.record_file_failure.save"}
_CALLBACKS = {
    "store.LedgerStore.register": "self.settle(save, confirmed, members=len(facts))",
    "store.LedgerStore.record_file_failure": "self.settle(save, confirmed)",
    "rejections._save_refusals": "ledger.settle(save, saved)",
}
_READERS = {
    "runtime.RunPayloadStore.resume": (_INHERIT,),
    "member.member_payload_store": (_INHERIT,),
}
# Bind the connection owners, callbacks and both fresh and prior-image decisions.
_SHAPES = {
    _ADMIT: "132f347db875cb959fd45f24",
    "grants.ShareGrants.create": "8f1a6d2072ca76440f532f2a",
    "grants.ShareGrants.close": "ef194e0e0281e4188ead1b2c",
    "grants.ShareGrants._decision": "354c3e3641b4093f4db1501e",
    "grants.ShareGrants._transaction": "84dd16fbf759856543927aa1",
    "store.LedgerStore._authorize": "9ce048d93362c3938563ef4b",
    "store.LedgerStore._locked_worker_run": "b7ed084887d232026b14c2e9",
    "store.LedgerStore._current_query": "c325091b8483e2ceedc692bc",
    "store.LedgerStore.register": "bebd4b34eafaf9cb603cf911",
    "store.LedgerStore.record_file_failure": "83624e19dce4d3a795991999",
    "rejections._save_refusals": "bf8d2599fc1b038ae86f62e2",
    "store.LedgerStore.settle": "7e7924a1ba48f2a2c64511cf",
    "grants.ShareGrants._decide_import": "9207dc5149102f6440f33c41",
    _USE: "ee0717d84c20ddaddaeedcdb",
    _SITE: "c16efcaf31c3aed1016f1ef6",
    _HEADER: "5ecf009def602693294fdc11",
    "inheritance._source_on": "aaae1666acf207cadf664327",
    _INHERIT: "9798ff8024338e5239a8f732",
    "admission.matches_admission_on": "5c2649277a7dfec465473a32",
    "admission.load_admission_on": "c5277525958f2112be66d105",
}

# The business repositories forward prepared facts or compare prior sites.
_FORWARD = {
    "data_flow.tokens._settle_children_on": (_SITE,),
    "data_flow.tokens.RowTokenRepository._reconcile_expansion_replay": (_CHILD,),
    "data_flow.tokens.RowTokenRepository.insert_row_with_token_on": (_SITE,),
    "execution.calls._CallPublication.publish_on": (_SITE, _SITE),
    "execution.calls.CallAuditRepository._insert_allocated_call": ("publication.publish_on",),
    "execution.calls.CallAuditRepository._settle_on": (_CALL_RESPONSE,),
    "execution.calls.CallAuditRepository._update_call_refs_on": ("materialized.publication.publish_on",),
    "execution.node_payloads.RoutingPayload.publish_on": (_SITE,),
    "execution.node_payloads.publish_fetch_on": (_SITE,),
    "execution.node_states.NodeStateRepository._completion_readback": ("publish_fetch_on",),
    "execution.node_states.NodeStateRepository._insert_or_load_routing_decision": ("payload.publish_on",) * 2,
    "execution.operation_payloads.OperationPayload.publish_on": (_SITE, _SITE),
    "execution.operation_payloads.OperationPayload.matches_on": (_SITE,),
    "execution.result_payloads.SinkPayloads.publish_on": (_SITE,),
    "execution_repository.ExecutionRepository.complete_aggregation_result.existing_receipt_is_exact": (_SITE,),
    "run_coordination_repository._check_run_payloads": (_INHERIT,),
    "scheduler.dispositions.SchedulerDispositionRepository._transition_on": ("self._payloads.publish_on",),
    "execution.sink_effect_reservation.SinkEffectReservation._reserve_pipeline_locked": ("payloads.publish_on",) * 3,
    "scheduler.leases.SchedulerLeaseRepository._rotate_expired_leases": ("self._payloads.publish_rotations_on",),
    "scheduler.payloads.SchedulerPayloads.publish_batch_on": (_SITE,),
    "scheduler.payloads.SchedulerPayloads.publish_rotations_on": ("self.publish_on", "self.publish_batch_on"),
    "scheduler.payloads.SchedulerPayloads.publish_on": (_SITE,),
    "scheduler.queue.SchedulerQueueRepository.enqueue_ready_claimed_on": ("self._payloads.publish_on",),
}
_FENCED = {
    "data_flow.tokens.RowTokenRepository.coalesce_tokens": (_CHILD, _CHILD),
    "data_flow.tokens.RowTokenRepository.fork_token": (_CHILD, _CHILD),
    "data_flow.tokens.RowTokenRepository.expand_token": ("self._reconcile_expansion_replay", "self._reconcile_expansion_replay", _CHILD),
    "data_flow.tokens.RowTokenRepository.collect_tokens": (_CHILD, _CHILD),
    "execution.operations.OperationRepository.begin_operation": ("prepared.publish_on",),
    "execution.operations.OperationRepository.complete_operation": ("prepared.publish_on",),
    "execution_repository.ExecutionRepository.complete_aggregation_result": (_SITE,),
    "scheduler.barrier.BarrierJournalRepository.complete_barrier": ("self._payloads.publish_batch_on",),
    "scheduler.barrier.BarrierJournalRepository.adopt_blocked_barrier_item": ("self._payloads.publish_on",),
    "scheduler.dispositions.SchedulerDispositionRepository._transition": (_TRANSITION,),
    "scheduler.dispositions.SchedulerDispositionRepository._transition_with_ready_children": ("scoped.publish_on", _TRANSITION),
    "scheduler.leases.SchedulerLeaseRepository.claim_pending_sink": ("self._payloads.publish_on",),
    "scheduler.leases.SchedulerLeaseRepository.claim_ready": ("scoped.publish_on",),
    "scheduler.leases.SchedulerLeaseRepository.requeue_undecided_failed_work": ("self._payloads.publish_rotations_on",),
    "scheduler.queue.SchedulerQueueRepository.enqueue_ready": ("self._payloads.publish_on",),
    "scheduler.queue.SchedulerQueueRepository.ingest_quarantine_row_with_pending_sink": ("self._payloads.publish_on",),
}
_ESTABLISHMENT = {
    _SINK_RETRY: (_PRIOR_MEMBERS,),
    "run_lifecycle_repository.RunLifecycleRepository.begin_run": (_ADMIT,),
    "execution.node_payloads.hold_routing_reason": (_SITE,),
    "execution.operation_payloads.prepare_operation_payload": (_SITE,),
}
_BRIDGE_METHODS = {
    "publish_on",
    "publish_batch_on",
    "publish_rotations_on",
    "publish_fetch_on",
    "_reconcile_expansion_replay",
    "_transition_on",
    _CHILD,
}
_RELAYS = {
    "publish_fetch_on": (_BUSINESS + "execution.node_payloads.publish_fetch_on", "<unresolved fetch publication>"),
    _CHILD: (_BUSINESS + "data_flow.tokens._settle_children_on", "<unresolved children>"),
}
_EXTERNAL = _FORWARD | _FENCED | _ESTABLISHMENT
_ROUTES = _OPERATIONS | _INDEPENDENT | _READERS | _EXTERNAL
_REVIEWED = _OPERATIONS.keys() | _INDEPENDENT.keys() | _READERS.keys() | _SHAPES.keys()
_REFERENCES = {_PREFIX + symbol: symbol for symbol in (_USE, _SITE, _ADMIT, _INHERIT, _HEADER)}
_TERMINALS = {name.rsplit(".", 1)[-1] for name in _REFERENCES} | _BRIDGE_METHODS
_FACTORIES = {
    "nullcontext": "contextlib.nullcontext",
    "partial": "functools.partial",
    "defer_journal_delivery": _BUSINESS + "journal.defer_journal_delivery",
    "lock_run_admission_on": _PREFIX + "admission.lock_run_admission_on",
    "recorded_on": _PREFIX + "uses.recorded_on",
    "fenced_member_transaction": _BUSINESS + "run_coordination_repository.fenced_member_transaction",
    "read_landscape_decision_time": _BUSINESS + "database_clock.read_landscape_decision_time",
    "record_coordination_event": _BUSINESS + "run_coordination_repository.record_coordination_event",
    "payload_event_id": _BUSINESS + "run_coordination_repository.payload_event_id",
    "verify_membership_fence": _BUSINESS + "run_coordination_repository.verify_membership_fence",
    "verify_and_extend_leader_fence": _BUSINESS + "run_coordination_repository.verify_and_extend_leader_fence",
    "require_no_active_transaction": _BUSINESS + "transaction_ownership.require_no_active_transaction",
    "recheck_payload_binding": _PREFIX + "binding.recheck_payload_binding",
    "durable_transaction": _PREFIX + "durability.durable_transaction",
    "start_transaction": _PREFIX + "arbitration.start_transaction",
    "durable_phase": _PREFIX + "durability.durable_phase",
    "durable_engine_transaction": _PREFIX + "durability.durable_engine_transaction",
    "_transaction": _PREFIX + "arbitration._transaction",
    "fenced_leader_transaction": _BUSINESS + "run_coordination_repository.fenced_leader_transaction",
}
_ENDS_TRANSACTION = {
    "connect",
    "begin",
    "begin_write",
    "commit",
    "close",
    "dispose",
    "invalidate",
    "rollback",
    "transaction",
    "_transaction",
    "durable_transaction",
    "durable_phase",
    "start_transaction",
    "write_connection",
    "read_only_connection",
}


def _ledger_key(symbol: str) -> _Key:
    module, _, name = symbol.partition(".")
    return (f"{fence._PAYLOAD_LEDGER_PREFIX}{module}.py", name)


def _canonical(path: str, symbol: str) -> str:
    module = path.removeprefix(fence._PAYLOAD_LEDGER_PREFIX).removeprefix(fence._LANDSCAPE_PREFIX)
    return f"{module.removesuffix('.py').replace('/', '.')}.{symbol}"


def _fingerprint(node: ast.AST) -> str:
    return hashlib.sha256(fence.stable_ast_dump(node).encode()).hexdigest()[:24]


def _is_connection(value: ast.AST) -> bool:
    return isinstance(value, ast.Name) and value.id == "conn"


def _forwards(call: ast.Call) -> bool:
    return (
        bool(call.args)
        and _is_connection(call.args[0])
        and not any(isinstance(arg, ast.Starred) for arg in call.args)
        and all(kw.arg not in (None, "conn") for kw in call.keywords)
    )


def _connection_parameter(function: _Function, resolver: fence._Resolver) -> bool:
    params = [arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs) if arg.arg == "conn"]
    return (
        len(params) == 1
        and params[0].annotation is not None
        and resolver.qualified_name(params[0].annotation, use=params[0]) in {"sqlalchemy.Connection", "sqlalchemy.engine.Connection"}
        and not fence._parameter_rebound(function, "conn")
    )


def _operation_problem(symbol: str, function: _Function, resolver: fence._Resolver) -> str | None:
    if not _connection_parameter(function, resolver):
        return "missing or rebound Connection parameter"
    # Only the reviewed SQLite path may abort its owner on failure. Bind the
    # guard, savepoint, rollback and re-raise together before admitting either.
    reviewed_site = symbol == _SITE and _fingerprint(function) == _SHAPES[_SITE]
    for part in fence._walk_same_scope(function):
        if isinstance(part, (ast.With, ast.AsyncWith)):
            for item in part.items:
                if reviewed_site and ast.unparse(item) == "conn.begin_nested() if sqlite_write and (not rollback_owner) else nullcontext()":
                    continue
                if not (
                    isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute)
                    and item.context_expr.func.attr in {"begin_nested", "execute"}
                    and _is_connection(item.context_expr.func.value)
                ):
                    return "unexpected nested transaction or context"
        if not isinstance(part, ast.Call):
            continue
        if symbol == _ADMIT and fence._dotted_name(part.func) == "tx.rollback":
            continue
        if reviewed_site and ast.unparse(part) == "conn.rollback()":
            continue
        if fence._call_name(part) in _ENDS_TRANSACTION:
            return "helper takes ownership of its caller's transaction"
        if fence._call_name(part) in {"scalar", "scalars"} and not part.args and not part.keywords:
            # A zero-argument Result projection executes no statement.
            continue
        if (
            isinstance(part.func, ast.Attribute)
            and part.func.attr in {"execute", "scalar", "scalars", "begin_nested"}
            and (not _is_connection(part.func.value) or fence._is_statically_dead(part, stop=function))
        ):
            return "statement or savepoint outside the helper connection"
    return None


def _factory_problem(function: _Function, resolver: fence._Resolver) -> str | None:
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and node.id in _FACTORIES and isinstance(node.ctx, ast.Load):
            expected = _FACTORIES[node.id]
            if resolver.qualified_name(node, use=node) != expected or fence._trusted_qualified_name_is_mutated(
                expected, resolver=resolver, use=node
            ):
                return f"unexpected binding of {node.id}"
    return None


def _phase_owner(call: ast.Call, resolver: fence._Resolver) -> _Function | None:
    """Name the function whose bounded durable phase runs the local body that holds this call."""
    return fence._durable_phase_owner(fence._lexical_scope(call), resolver)


def _within_owner(symbol: str, function: _Function, call: ast.Call, resolver: fence._Resolver) -> bool:
    if symbol in _FENCED:
        contexts = fence._fenced_contexts(function)
        return (
            len(contexts) == 1
            and contexts[0].connection == "conn"
            and fence._is_descendant(call, contexts[0].owner)
            and not any(
                isinstance(node, ast.Name) and node.id == "conn" and isinstance(node.ctx, (ast.Store, ast.Del))
                for statement in contexts[0].owner.body
                for node in ast.walk(statement)
            )
            and (
                fence._function_fence_violation(function) is None
                if fence._is_expansion_owner(function, resolver)
                else contexts[0].fence in fence._FENCE_QUALIFIED_BY_SCOPE[fence._verb_authority_scope(resolver.unit.path, function.name)]
            )
        )
    if symbol in _FORWARD or symbol in _OPERATIONS or symbol.endswith(".save"):
        return True
    owners = [
        item.context_expr
        for ancestor in fence._ancestors(call)
        if isinstance(ancestor, ast.With)
        for item in ancestor.items
        if isinstance(item.context_expr, ast.Call)
        and isinstance(item.optional_vars, ast.Name)
        and item.optional_vars.id == "conn"
        and any(fence._is_descendant(call, statement) or statement is call for statement in ancestor.body)
    ]
    if len(owners) != 1:
        return False
    if symbol.startswith("grants."):
        return ast.unparse(owners[0]) == "self._decision(confirmed)"
    if symbol == _SINK_RETRY:
        return (
            ast.unparse(owners[0]) == "db.read_only_connection()"
            and ast.unparse(call) == f"{_PRIOR_MEMBERS}(conn, tuple(existing), prior=True)"
            and not fence._parameter_rebound(function, "db")
        )
    if symbol in _READERS:
        expected = "fenced_member_transaction" if symbol.startswith("member.") else "fenced_leader_transaction"
    elif symbol.startswith("execution."):
        return ast.unparse(owners[0]) == (
            "db.read_only_connection()" if "operation_payloads" in symbol else "store.db.read_only_connection()"
        )
    else:
        expected = "durable_transaction"
    return resolver.qualified_name(owners[0].func, use=owners[0]) == _FACTORIES[expected]


def _callback_issue(symbol: str, fn: _Function, resolver: fence._Resolver) -> str | None:
    if symbol in _CALLBACKS:
        expected = _CALLBACKS[symbol]
        if ast.unparse(fn.body[-1]) != expected:
            return "independent decision must confirm the saved facts"
        names = ("save", "confirmed" if symbol.startswith("store.") else "saved")
        for name in names:
            definitions = [node for node in fn.body if isinstance(node, ast.FunctionDef) and node.name == name]
            references = [node for node in ast.walk(fn) if isinstance(node, ast.Name) and node.id == name]
            if (
                len(definitions) != 1
                or definitions[0].decorator_list
                or len(references) != 1
                or not _connection_parameter(definitions[0], resolver)
            ):
                return "unexpected settlement callback binding"
    elif symbol == "store.LedgerStore.settle":
        decision = fn.body[-1]
        if (
            not isinstance(decision, ast.With)
            or len(decision.items) != 1
            or ast.unparse(decision.items[0]) != "defer_journal_delivery(self.db.engine)"
        ):
            return "settlement requires its journal scope"
        phase = "durable_phase(self.db, deadline, transaction=partial(_transaction, self.db, self.policy.limits, deadline), body=fenced, confirm=confirmed)"
        if len(decision.body) != 1 or ast.unparse(decision.body[0]) != phase:
            return "settlement must run the fenced phase with its original confirmation"
        bodies = [n for n in fn.body if isinstance(n, ast.FunctionDef) and n.name == "fenced"]
        if (
            len(bodies) != 1
            or bodies[0].decorator_list
            or not _connection_parameter(bodies[0], resolver)
            or [ast.unparse(n) for n in bodies[0].body] != ["self._authorize(conn)", "return save(conn)"]
        ):
            return "fence must precede the write on the same connection"
        for name in ("save", "fenced", "confirmed"):
            if sum(isinstance(n, ast.Name) and n.id == name for n in ast.walk(fn)) != 1:
                return "phase callback escaped"
    elif symbol in _INDEPENDENT and symbol.startswith("grants."):
        decisions = [
            n for n in fn.body if isinstance(n, ast.With) and any(ast.unparse(i) == "self._decision(confirmed) as conn" for i in n.items)
        ]
        if len(decisions) != 1 or not any(
            isinstance(n, ast.FunctionDef) and n.name == "confirmed" and _connection_parameter(n, resolver) for n in fn.body
        ):
            return "grant or import lacks an independent confirmation"
        for node in ast.walk(decisions[0]):
            if isinstance(node, ast.Call) and (
                fence._call_name(node) in _ENDS_TRANSACTION
                or (fence._call_name(node) == "execute" and fence._dotted_name(node.func) != "conn.execute")
            ):
                return "grant decision split its transaction"
    return None


def _caller_target(node: ast.Name | ast.Attribute, resolver: fence._Resolver) -> str | None:
    qualified = resolver.qualified_name(node, use=node)
    if qualified in _REFERENCES:
        return _REFERENCES[qualified]
    if isinstance(node, ast.Attribute) and node.attr in _BRIDGE_METHODS:
        if node.attr == "publish_on" and (target := ast.unparse(node)) in {_PRIOR_MEMBERS, _CALL_RESPONSE}:
            return target
        return fence._dotted_name(node) or "<unresolved publication>"
    if isinstance(node, ast.Name) and node.id in _RELAYS:
        expected, unresolved = _RELAYS[node.id]
        return node.id if qualified == expected else unresolved
    return None


def _shape_issue(symbol: str, fn: _Function, resolver: fence._Resolver, calls: list[tuple[ast.Call, str]]) -> str | None:
    expected = _ROUTES.get(symbol, ())
    actual = tuple(target for _, target in sorted(calls, key=lambda pair: (pair[0].lineno, pair[0].col_offset)))
    if actual != expected:
        return f"caller graph changed: {actual!r}, expected {expected!r}"
    if problem := _callback_issue(symbol, fn, resolver):
        return problem
    if symbol in _SHAPES and (problem := _factory_problem(fn, resolver)):
        return problem
    if (symbol in _OPERATIONS or symbol.endswith(".save")) and (problem := _operation_problem(symbol, fn, resolver)):
        return problem
    if symbol in _FORWARD and not _connection_parameter(fn, resolver):
        return "a relay requires a fixed Connection parameter"
    for call, target in calls:
        if (
            target == _INHERIT
            and symbol != _ADMIT
            and not any(k.arg == "existing" and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords)
        ):
            return "prior inheritance may only compare"
        if (
            target == _SITE
            and (symbol in _ESTABLISHMENT or symbol.endswith((".matches_on", ".existing_receipt_is_exact")))
            and not any(k.arg == "prior" and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords)
        ):
            return "prior receipt may only compare"
        if fence._lexical_scope(call) is not fn and _phase_owner(call, resolver) is not fn:
            return f"unproven direct connection argument at {call.lineno}"
        if not _forwards(call) or fence._is_statically_dead(call, stop=fn):
            return f"unproven direct connection argument at {call.lineno}"
        if symbol in _OPERATIONS and fence._has_repeating_ancestor(call, stop=fn):
            return f"unreviewed loop at {call.lineno}"
        if not _within_owner(symbol, fn, call, resolver):
            return f"not inside the owning transaction at {call.lineno}"
    return None


def _local_names(unit: fence.SourceUnit) -> frozenset[str]:
    if unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX):
        module = unit.path.removeprefix(fence._PAYLOAD_LEDGER_PREFIX).removesuffix(".py")
        return frozenset(name for name in _REVIEWED if name.partition(".")[0] == module)
    if unit.path.startswith(fence._LANDSCAPE_PREFIX):
        module = unit.path.removeprefix(fence._LANDSCAPE_PREFIX).removesuffix(".py").replace("/", ".")
        return frozenset(name for name in _EXTERNAL if name.startswith(module + "."))
    return frozenset()


@lru_cache(maxsize=4096)
def _unit_problems(unit: fence.SourceUnit) -> tuple[str, ...]:
    """Resolve the whole production surface, including non-owners and callable escapes."""
    required = _local_names(unit)
    ledger = unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX)
    if unit.path in {fence._PAYLOAD_ARBITRATION_PATH, fence._PAYLOAD_DURABILITY_PATH} and not fence._payload_transaction_calls(unit):
        return ("transaction factory or guarded settings changed",)
    definitions: dict[str, list[_Function]] = defaultdict(list)
    edges: dict[str, list[tuple[ast.Call, str]]] = defaultdict(list)
    problems: list[str] = []
    imports = {
        alias.asname
        for node in ast.walk(unit.tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in _TERMINALS and alias.asname is not None
    }
    names = _TERMINALS | imports
    resolver = fence._resolver_for_unit(unit)
    permitted = {target for name in required for target in _ROUTES.get(name, ())}
    for node in ast.walk(unit.tree):
        if isinstance(node, ast.ImportFrom):
            module = resolver._absolute_import_module(node)
            if module.startswith(_PREFIX):
                for alias in node.names:
                    qualified = f"{module}.{alias.name}"
                    if alias.name == "*" or (qualified in _REFERENCES and _REFERENCES[qualified] not in permitted):
                        problems.append(f"unreviewed ledger import at {node.lineno}")
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbol = _canonical(unit.path, fence._symbol(node))
            if symbol in required:
                parents = fence._ancestors(node)
                parent = next(parents, None)
                if symbol.endswith((".save", ".existing_receipt_is_exact")) and isinstance(parent, ast.FunctionDef):
                    parent = next(parents, None)
                if isinstance(parent, ast.ClassDef):
                    parent = next(parents, None)
                if not isinstance(parent, ast.Module):
                    problems.append(f"expected unconditional definition for {symbol}")
                definitions[symbol].append(node)
            continue
        if isinstance(node, ast.Name):
            if node.id not in names or not isinstance(node.ctx, ast.Load):
                continue
        elif not isinstance(node, ast.Attribute) or node.attr not in _TERMINALS:
            continue
        target = _caller_target(node, resolver)
        if target is None:
            continue
        parent = next(fence._ancestors(node), None)
        if not isinstance(parent, ast.Call) or parent.func is not node:
            problems.append(f"ledger callable escapes at {node.lineno}")
            continue
        symbol = _canonical(unit.path, fence._symbol(_phase_owner(parent, resolver) or parent))
        if symbol not in required:
            problems.append(f"unreviewed caller {symbol} of {target}")
            continue
        edges[symbol].append((parent, target))
    for symbol in sorted(required):
        owners = definitions[symbol]
        if len(owners) != 1:
            problems.append(f"expected one definition for {symbol}")
        elif issue := _shape_issue(symbol, owners[0], resolver, edges[symbol]):
            problems.append(f"{symbol} {issue}")
    if ledger and required and fence.stable_ast_dump(unit.tree) != fence.stable_ast_dump(ast.parse(unit.source)):
        problems.append("source and parsed ledger differ")
    return tuple(problems)


def _site_key(site: fence.DmlIdentity) -> tuple[str, str, str, str, str, int, str, int]:
    # scripts.fencing_inventory can load the host gate as a second module.
    # Compare its complete identity fields, independent of dataclass identity.
    return site.path, site.symbol, site.table, site.operation, site.fingerprint, site.ordinal, site.authority, site.line


@lru_cache(maxsize=128)
def _writes(unit: fence.SourceUnit) -> tuple[fence.DmlIdentity, ...]:
    return fence.scan_dml_identities((unit,))


def ledger_ownership_problems(units: Sequence[fence.SourceUnit], dml: Sequence[fence.DmlIdentity]) -> tuple[str, ...]:
    """Report the failed witnesses independently from the inventory and business gates."""
    paths = Counter(unit.path for unit in units)
    if any(count != 1 for count in paths.values()):
        return ("duplicate source unit",)
    if any(_ledger_key(name)[0] not in paths for name in _REVIEWED):
        return ("incomplete ledger sources",)
    external = {name for unit in units if unit.path.startswith(fence._LANDSCAPE_PREFIX) for name in _local_names(unit)}
    if external != _EXTERNAL.keys():
        return ("incomplete business transaction sources",)
    writes = tuple(site for unit in units if unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX) for site in _writes(unit))
    if Counter(_site_key(site) for site in writes) != Counter(
        _site_key(site) for site in dml if site.path.startswith(fence._PAYLOAD_LEDGER_PREFIX)
    ):
        return ("ledger DML does not match source",)
    actual = {(s.path, s.symbol) for s in writes if s.table in fence._PAYLOAD_LEDGER_TABLES} - fence._PAYLOAD_PROVISIONING_WRITERS
    if actual != {_ledger_key(name) for name in _WRITERS}:
        return ("unexpected or missing ledger writer",)
    issues = [f"{unit.path} {error}" for unit in units for error in _unit_problems(unit)]
    for unit in units:
        if not unit.path.startswith(fence._PAYLOAD_LEDGER_PREFIX):
            continue
        for fn in ast.walk(unit.tree):
            if isinstance(fn, ast.FunctionDef):
                name = _canonical(unit.path, fence._symbol(fn))
                if name in _SHAPES and _fingerprint(fn) != _SHAPES[name]:
                    issues.append(f"{name} reviewed transaction or callback changed")
    return tuple(issues)


def proven_ledger_writers(units: Iterable[fence.SourceUnit], dml: Sequence[fence.DmlIdentity]) -> frozenset[_Key]:
    """Return only the ledger's connection-taking writers and their exact proven relays."""
    if ledger_ownership_problems(tuple(units), dml):
        return frozenset()
    return frozenset(_ledger_key(name) for name in _OPERATIONS.keys() | _INDEPENDENT.keys())
