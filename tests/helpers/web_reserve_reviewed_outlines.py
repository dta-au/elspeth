"""Reviewed outlines of the methods whose bodies the reserve helpers pin by digest.

See :mod:`tests.helpers.web_reserve_reviewed_order` for the notation. An
outline holds what must survive any accepted rewrite of the body: nominal and
authority guards, the calls that write or that hand over required work, the
condition each of those runs under, and how each refusal leaves the method.
"""

from tests.helpers.web_reserve_reviewed_order import reviewed_order_failure

_OWNED_COORDINATOR_OR_NONE = """
if coordinator is not None and type(coordinator) is not RequiredWorkCoordinator:
    raise AuditIntegrityError(...)
"""

_DURABLE_SCOPE_GUARD = """
        scope = required_work.authority
        if (
            scope.context != running.session_operation_context
            or scope.durable_operation_id != running.claim.operation_id
            or scope.claim_attempt != running.claim.attempt
            or scope.proposal_id is not None
        ):
            raise AuditIntegrityError(...)
"""

_TURN_COORDINATOR = """
if observation.required_work is None:
    required_work = lease.required_work
    observation.required_work = (
        RequiredWorkCoordinator(
            RequiredWorkAuthority(
                RequiredAuthorityKind.DURABLE_COMPOSE, lease.context, running.claim.operation_id, running.claim.attempt
            )
        )
        if required_work is None
        else required_work
    )
required_work = observation.required_work
if type(required_work) is not RequiredWorkCoordinator:
    raise AuditIntegrityError(...)
lease.bind_required_work(required_work)
"""


def _recovery_handler(*, provenance, state_id, tools, save_otherwise=""):
    return f"""
...
if required_work is not None and type(required_work) is not RequiredWorkCoordinator:
    raise AuditIntegrityError(...)
...
required_state_failure: SQLAlchemyError | None = None
...
if exc.partial_state is not None and qualify_editable_checkpoint(exc.partial_state).eligible:
    try:
        state_data, _validation = ...
        if required_work is None:
            partial_record = await service.save_composition_state(
                session_id, state_data, provenance={provenance!r}, session_operation_context=session_operation_context
            )
        else:
            partial_sql = required_work.reserve(RequiredWorkSource.RECOVERY_PARTIAL_STATE_SQL)
            partial_record = await service.save_composition_state(
                session_id,
                state_data,
                provenance={provenance!r},
                session_operation_context=session_operation_context,
                required_work=partial_sql,
            )
        {state_id} = partial_record.id
        ...
    except SQLAlchemyError as save_err:
        if required_audit:
            required_state_failure = save_err
        ...
{save_otherwise}
...
try:
    await _persist_turn_audit_cohort(
        service,
        session_id,
        {tools},
        exc.llm_calls,
        tool_composition_state_id={state_id},
        llm_composition_state_id=llm_composition_state_id,
        plugin_crash_pending=True,
        required_audit=required_audit,
        required_work=required_work,
        session_operation_context=session_operation_context,
    )
except BaseException as audit_failure:
    if required_state_failure is not None:
        raise BaseExceptionGroup(..., [required_state_failure, audit_failure]) from None
    raise
if required_state_failure is not None:
    raise ComposerRequiredRecoveryFailure(required_state_failure)
return response_body
"""


_RECOVERY_EFFECTS = ("required_work.reserve", "service.save_composition_state", "_persist_turn_audit_cohort")
_UNFAILED_TOOLS = "exc.tool_invocations if exc.failed_turn is None else ()"

# method -> (outline, calls allowed only where the outline shows them)
OUTLINES = {
    # -- terminal SQL ----------------------------------------------------
    "_run_composer_terminal_sql": (
        """
        authority = ComposerAsyncOperationAuthority(...)
        if required_work is not None:
            if type(required_work) is not RequiredWorkCoordinator:
                raise TypeError(...)
        """
        + _DURABLE_SCOPE_GUARD.replace("\n    ", "\n        ")
        + """
        first_failure: BaseException | None = None
        for attempt in range(2):
            ...
            ticket = required_work.reserve(terminal_source, sql_attempt_ordinal=attempt) if required_work is not None else None
            child = asyncio.create_task(
                run_required_sql_in_worker(ticket, witnessed_sql) if ticket is not None else self._run_composer_sql(witnessed_sql)
            )
            ...
            if child.cancelled():
                if not sql_started.is_set():
                    raise ComposerTerminalSQLCompletionUnknown(...)
                while not sql_completed.is_set():
                    ...
            try:
                ...
                return child.result()
            except BaseException as original_failure:
                if first_failure is None:
                    first_failure = original_failure
                read_ticket = (
                    required_work.reserve(RequiredWorkSource.TERMINAL_WRITER_READ_SQL, recurrence_ordinal=attempt)
                    if required_work is not None
                    else None
                )
                read_child = asyncio.create_task(
                    run_required_sql_in_worker(
                        read_ticket,
                        authority.get_with_database_now,
                        session_id=running.claim.session_id,
                        operation_id=running.claim.operation_id,
                    )
                    if read_ticket is not None
                    else run_stream_read_in_worker(
                        authority.get_with_database_now, session_id=running.claim.session_id, operation_id=running.claim.operation_id
                    )
                )
                ...
                integrity_failed = contract_errors.carries_audit_integrity_failure(original_failure)
                ...
                try:
                    current, now = read_child.result()
                except BaseException as read_failure:
                    ...
                    raise ComposerTerminalSQLCompletionUnknown(...) from cause
                if integrity_failed:
                    if len(failures) > 1:
                        raise BaseExceptionGroup(..., failures) from None
                    raise
                if current is not None and current.status in ("completed", "failed"):
                    return current
                if (
                    attempt == 0
                    and cancelled is None
                    and current is not None
                    and current.status == "running"
                    and can_retry is not None
                    and can_retry(current, now)
                ):
                    continue
                if cancelled is not None:
                    raise cancelled from original_failure
                if attempt > 0 and (
                    isinstance(original_failure, _ComposerTerminalRetryStateChanged)
                    or (current is not None and (current.cancel_requested_at is not None or current.deadline_at <= now))
                ):
                    raise first_failure from original_failure
                if attempt > 0 and original_failure is not first_failure:
                    raise BaseExceptionGroup(..., [first_failure, original_failure]) from None
                raise
        raise AuditIntegrityError(...)
        """,
        ("required_work.reserve", "run_required_sql_in_worker", "self._run_composer_sql", "run_stream_read_in_worker"),
    ),
    "fail_composer_async_operation": (
        """
        ...
        if operation_failure_facts is not None and type(operation_failure_facts) is not ComposerOperationFailureFacts:
            raise AuditIntegrityError(...)
        if required_work is None:
            if failure_projection_work is not None:
                raise AuditIntegrityError(...)
        else:
            if type(required_work) is not RequiredWorkCoordinator or type(failure_projection_work) is not RequiredWorkTicket:
                raise AuditIntegrityError(...)
        """
        + _DURABLE_SCOPE_GUARD.replace("\n    ", "\n        ")
        + """
            required_work.validate_terminal_failure_work(projection_ticket=failure_projection_work)
        ...
        def _can_retry(current, now):
            return (
                attempted_failure is not None
                and current.cancel_requested_at == attempted_cancel
                and (current.deadline_at <= now) == attempted_deadline_expired
                and current.session_operation_id == running.session_operation_context.fence.operation_id
                and current.session_operation_epoch == running.session_operation_context.fence.operation_epoch
            )
        def _sync():
            ...
            with self._session_process_locked_begin(sid) as conn, self._session_write_lock(conn, sid):
                now = database_now(conn)
                self._require_session_operation_context_on_connection(
                    conn,
                    running.session_operation_context,
                    session_id=sid,
                    expected_kind=SessionOperationKind.COMPOSE,
                    now=now,
                    audit_only=True,
                )
                row = _read(conn, running.claim.session_id, running.claim.operation_id)
                if row is None:
                    raise AuditIntegrityError(...)
                current = _record_from_row(row)
                if operation_failure_facts is not None:
                    operation_failure_facts.validate_for(
                        durable_operation_id=current.operation_id,
                        request_id=current.request_id,
                        context=running.session_operation_context,
                    )
                if attempted_failure is not None and not _can_retry(current, now):
                    raise _ComposerTerminalRetryStateChanged(...)
                selected = _select_failure_on_connection(row, failure, now=now, authoritative_failure=authoritative_failure)
                if attempted_failure is not None and selected != attempted_failure:
                    raise _ComposerTerminalRetryStateChanged(...)
                attempted_failure = selected
                ...
                if operation_failure_facts is not None:
                    ...
                    active_drafts = self._write_audit_cohort_on_connection(...)
                result = settle_composer_operation_on_connection(
                    conn, running, outcome=attempted_failure, authoritative_failure=True, settled_at=frozen_settled_at
                )
                self._publish_settled_turn(conn, running.session_operation_context, result, now)
            ...
            return result
        try:
            return await self._run_composer_terminal_sql(
                running,
                _sync,
                can_retry=_can_retry,
                required_work=required_work,
                terminal_source=RequiredWorkSource.TERMINAL_FAILURE_SQL,
            )
        except ComposerTerminalSQLCompletionUnknown:
            raise
        except (SessionOperationFenceLost, ComposerOperationFenceLost) as exc:
            if attempted_failure is None:
                raise
            raise ComposerTerminalSQLCompletionUnknown(...) from exc
        except BaseException as exc:
            raise ComposerTerminalSQLCompletionUnknown(...) from exc
        """,
        ("settle_composer_operation_on_connection", "self._publish_settled_turn", "self._write_audit_cohort_on_connection", "conn.execute"),
    ),
    "complete_composer_async_operation": (
        """
        if (assistant is None) == (assistant_record is None):
            raise ValueError(...)
        ...
        def _can_retry(current, now):
            return (
                attempted_response is not None
                and current.cancel_requested_at is None
                and attempted_deadline_expired is False
                and current.deadline_at > now
                and current.session_operation_id == context.fence.operation_id
                and current.session_operation_epoch == context.fence.operation_epoch
            )
        def _sync():
            ...
            with (
                self._session_process_locked_begin(sid) as conn,
                self._session_write_lock(conn, sid),
                self._session_composer_mutation_transaction(
                    conn, session_id=sid, session_operation_context=context, expected_kind=SessionOperationKind.COMPOSE
                ),
            ):
                now = database_now(conn)
                if frozen_created_at is None:
                    frozen_created_at = now
                job_row = _read(conn, running.claim.session_id, running.claim.operation_id)
                if job_row is None:
                    raise AuditIntegrityError(...)
                current_job = _record_from_row(job_row)
                if attempted_response is not None and not _can_retry(current_job, now):
                    raise _ComposerTerminalRetryStateChanged(...)
                attempted_deadline_expired = current_job.deadline_at <= now
                terminal_review = self._validate_terminal_graph_review(
                    conn, running=running, drafts=audit_cohort, audit_state_id=audit_composition_state_id
                )
                ...
                if assistant is not None:
                    ...
                    if csid is not None:
                        _assert_state_in_session(conn, state_id=csid, expected_session_id=sid, caller=...)
                    message_id = self._insert_chat_message(...)
                    ...
                else:
                    ...
                    if row is None:
                        raise AuditIntegrityError(...)
                    message = self._row_to_chat_message_record(row)
                    if message != assistant_record or message.role != "assistant":
                        raise AuditIntegrityError(...)
                if attempted_message is not None and message != attempted_message:
                    raise _ComposerTerminalRetryStateChanged(...)
                attempted_message = message
                try:
                    active_drafts = self._write_audit_cohort_on_connection(...)
                except SQLAlchemyError as exc:
                    raise ComposerRequiredAuditPersistenceError(...) from exc
                ...
                if attempted_audit_rows is not None and audit_rows != attempted_audit_rows:
                    raise _ComposerTerminalRetryStateChanged(...)
                ...
                if attempted_response is not None and (proposals != attempted_proposals or state != attempted_state):
                    raise _ComposerTerminalRetryStateChanged(...)
                ...
                result = settle_composer_operation_on_connection(conn, running, outcome=response, settled_at=frozen_created_at)
                self._publish_settled_turn(conn, context, result, now)
            ...
            return result
        settled = await self._run_composer_terminal_sql(running, _sync, can_retry=_can_retry, required_work=required_work)
        if omitted_count and settled.status == "completed":
            self._log.warning("composer_turn_proposals_unavailable", session_id=sid, count=omitted_count)
        return settled
        """,
        (
            "settle_composer_operation_on_connection",
            "self._publish_settled_turn",
            "self._write_audit_cohort_on_connection",
            "self._insert_chat_message",
            "self._run_composer_terminal_sql",
        ),
    ),
    # -- proposal child custody ----------------------------------------------
    "for_proposal": (
        """
        authority = replace(self.authority, proposal_id=proposal_id, tool_call_id=tool_call_id)
        with self._lock:
            if self._release_prepared:
                raise AuditIntegrityError(...)
            existing = self._proposal_children.get(proposal_id)
            if existing is not None:
                if existing.authority != authority:
                    raise AuditIntegrityError(...)
                return existing
            child = RequiredWorkCoordinator(authority)
            self._proposal_children[proposal_id] = child
            return child
        """,
        (),
    ),
    "begin_proposal_child": (
        """
        with self._lock:
            child = self.for_proposal(proposal_id, tool_call_id)
            if child in self._child_registrations.values():
                raise AuditIntegrityError(...)
            identity = (RequiredWorkSource.REQUIRED_CONTINUATION_PRODUCER, transition_ordinal, semantic_ordinal)
            recurrence = self._invocations.get(identity, 0)
            ticket = self.reserve(
                RequiredWorkSource.REQUIRED_CONTINUATION_PRODUCER,
                transition_ordinal=transition_ordinal,
                semantic_ordinal=semantic_ordinal,
                recurrence_ordinal=recurrence,
            )
            self._invocations[identity] = recurrence + 1
            self._child_registrations[ticket] = child
            return child, ticket
        """,
        (),
    ),
    # -- application factory -------------------------------------------------
    "_create_app": (
        """
        ...
        if external_state:
            ...
        else:
            ...
            admit_local_stores(settings)
            ...
        ...
        app.state.composer_async_worker = ComposerAsyncWorker(..., app=app, authority=composer_async_authority)
        ...
        return app
        """,
        ("admit_local_stores", "ComposerAsyncWorker"),
    ),
    # -- route recovery handlers -------------------------------------------
    "_handle_convergence_error": (
        _recovery_handler(provenance="convergence_persist", state_id="persisted_state_id", tools=_UNFAILED_TOOLS),
        _RECOVERY_EFFECTS,
    ),
    "_handle_plugin_crash": (
        _recovery_handler(provenance="plugin_crash_persist", state_id="persisted_state_id_pc", tools="exc.pending_tool_invocations"),
        _RECOVERY_EFFECTS,
    ),
    "_handle_runtime_preflight_failure": (
        _recovery_handler(
            provenance="preflight_persist",
            state_id="persisted_state_id_rpf",
            tools=_UNFAILED_TOOLS,
            save_otherwise="else:\n    _record_composer_runtime_preflight_telemetry(...)",
        ),
        _RECOVERY_EFFECTS,
    ),
    # -- composer turn -----------------------------------------------------
    "_run_composer_turn": (
        """
...
if running.claim.session_id != turn.session_id or running.claim.operation_id != turn.operation_id:
    raise AuditIntegrityError(...)
if lease.context != running.session_operation_context:
    raise AuditIntegrityError(...)
"""
        + _TURN_COORDINATOR
        + "...\n",
        ("lease.bind_required_work", "RequiredWorkCoordinator"),
    ),
    "run_composer_turn": (
        _TURN_COORDINATOR
        + """
return await _run_composer_turn(
    services,
    turn,
    lease=lease,
    running=running,
    request_lifecycle=request_lifecycle,
    observation=observation,
    budget_anchor=budget_anchor,
)
""",
        ("lease.bind_required_work", "RequiredWorkCoordinator", "_run_composer_turn"),
    ),
    # -- worker ------------------------------------------------------------
    "_run_started": (
        """
if type(lease) is not SessionOperationLease:
    raise AuditIntegrityError(...)
settlement = _StartedSettlement()
coordinator = lease.required_work
"""
        + _OWNED_COORDINATOR_OR_NONE
        + """
setup_ticket = coordinator.reserve(RequiredWorkSource.OWNED_TURN_SETUP_PRODUCER) if coordinator is not None else None
try:
    async with lease:
        try:
            terminal = await self._run_started_under_lease(services, running, lease, settlement, setup_ticket)
            await self._verify_terminal_before_release(running, lease, terminal, settlement)
        except BaseException as exc:
            if setup_ticket is not None and not setup_ticket.complete:
                setup_ticket.complete_owned(exc)
            if settlement.verified_terminal is not None:
                raise
            if _terminal_completion_unknown(exc):
                raise
            if settlement.terminal_receipt is not None:
                try:
                    await self._verify_terminal_before_release(running, lease, settlement.terminal_receipt, settlement)
                except BaseException as readback_failure:
                    ...
                    raise combined from combined.__cause__
                raise
            if _terminal_completion_unknown(exc) or settlement.failure_attempted:
                raise
            settlement.failure_attempted = True
            try:
                terminal = await self._settle_failure(
                    services, running, exc, cancellation_observations=settlement.deferred_cancellations
                )
            except BaseException as settlement_failure:
                ...
                raise combined from combined.__cause__
            settlement.terminal_receipt = terminal
            try:
                await self._verify_terminal_before_release(running, lease, terminal, settlement)
            except BaseException as readback_failure:
                ...
                raise combined from combined.__cause__
            raise
except BaseException as exc:
    ...
    raise retained from retained.__cause__
""",
        ("coordinator.reserve", "self._settle_failure", "self._run_started_under_lease", "self._verify_terminal_before_release"),
    ),
    "_run_started_under_lease": (
        """
if type(lease) is not SessionOperationLease:
    raise AuditIntegrityError(...)
coordinator = lease.required_work
"""
        + _OWNED_COORDINATOR_OR_NONE
        + """
...
if settlement.deferred_cancellations:
    ...
    raise BaseExceptionGroup(..., settlement.deferred_cancellations)
if record is None or current is None or record.request_json is None:
    raise AuditIntegrityError(...)
...
if budget <= 0:
    ...
    settlement.failure_attempted = True
    return await self._settle_failure(..., cancellation_observations=settlement.deferred_cancellations)
...
try:
    async with ... as lifecycle:
        ...
        turn_ticket = (
            coordinator.reserve(RequiredWorkSource.REQUIRED_CONTINUATION_PRODUCER, semantic_ordinal=1) if coordinator is not None else None
        )
        ...
        try:
            if self._stopping or self._instance_draining.is_set():
                raise asyncio.CancelledError(COMPOSER_SHUTDOWN)
            async with asyncio.timeout(budget) as timeout_scope:
                if coordinator is None:
                    raise AuditIntegrityError(...)
                terminal = await run_composer_turn(
                    services,
                    turn,
                    lease=lease,
                    running=running,
                    request_lifecycle=lifecycle,
                    observation=observation,
                    budget_anchor=anchor,
                )
            if turn_ticket is not None:
                turn_ticket.complete_owned()
        except BaseException as exc:
            if turn_ticket is not None:
                turn_ticket.complete_owned(exc)
            if _terminal_completion_unknown(exc):
                raise
            ...
            try:
                await _owned(
                    persist_cancelled_turn_audit(services, running, observation),
                    cancellation_observations=settlement.deferred_cancellations,
                )
            except BaseException as audit_failure:
                ...
            settlement.failure_attempted = True
            try:
                terminal = await self._settle_failure(
                    services, running, failure, cancellation_observations=settlement.deferred_cancellations
                )
            except BaseException as settlement_failure:
                ...
                raise combined from combined.__cause__
            settlement.terminal_receipt = terminal
            ...
            if terminal.status == "completed":
                raise failure from failure.__cause__
except BaseException as primary:
    unhandled_primary = primary
    raise
finally:
    ...
return terminal
""",
        ("coordinator.reserve", "self._settle_failure", "run_composer_turn", "persist_cancelled_turn_audit"),
    ),
    "_settle_failure": (
        """
coordinator = self._required_coordinators.get((running.claim.session_id, running.claim.operation_id))
try:
    ...
    if type(current) is not ComposerOperationRecord:
        raise AuditIntegrityError(...)
    if current.session_id != running.claim.session_id or current.operation_id != running.claim.operation_id:
        raise AuditIntegrityError(...)
    if current.status in ("completed", "failed"):
        return current
    failure = self._failure_for(current, now, exc, recovery_receipts=receipts)
    ...
except BaseException as selection_failure:
    if coordinator is not None:
        try:
            self._reserve_failed_terminal_projection(coordinator)
        except BaseException as barrier_failure:
            ...
            raise ComposerTerminalSQLCompletionUnknown(...) from original
        raise ComposerTerminalSQLCompletionUnknown(...) from selection_failure
    raise
failure_projection = self._reserve_failed_terminal_projection(coordinator) if coordinator is not None else None
try:
    terminal = await _owned(
        services.session_service.fail_composer_async_operation(
            running,
            failure=failure,
            authoritative_failure=_authoritative_failure(exc),
            required_work=coordinator,
            failure_projection_work=failure_projection,
            operation_failure_facts=operation_facts,
        ),
        cancellation_observations=cancellation_observations,
    )
except (ComposerOperationFenceLost, SessionOperationFenceLost) as fence_failure:
    if coordinator is not None:
        if not adoption_failed:
            raise ComposerTerminalSQLCompletionUnknown(...) from fence_failure
        if failure_projection is None:
            raise AuditIntegrityError(...) from fence_failure
        ...
        terminal = await self._recover_failed_adoption(services, running, current, coordinator, failure_projection, exc)
    else:
        try:
            terminal = await _owned(
                run_sync_in_worker(
                    self._authority.settle_own_lapsed,
                    session_id=current.session_id,
                    operation_id=current.operation_id,
                    owner_instance_id=self._owner_instance_id,
                    failure=failure,
                    authoritative_failure=_authoritative_failure(exc),
                )
            )
        except ComposerOperationFenceLost:
            recovery = await SessionOperationLease.acquire(
                services.session_service.session_operation_authority,
                session_id=current.session_id,
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=self._owner_instance_id,
                lease_seconds=services.session_service.session_operation_lease_seconds,
            )
            try:
                async with recovery:
                    terminal = await _owned(
                        run_sync_in_worker(
                            self._authority.settle_lost,
                            session_operation_context=recovery.context,
                            session_id=current.session_id,
                            operation_id=current.operation_id,
                            failure=failure,
                            authoritative_failure=_authoritative_failure(exc),
                        )
                    )
            except BaseException:
                committed = await _owned(run_sync_in_worker(self._authority.get, ...))
                if committed is None or committed.status not in ("completed", "failed"):
                    raise
                terminal = committed
except BaseExceptionGroup as grouped_failure:
    if not adoption_failed or coordinator is None:
        raise
    grouped_refusal = self._grouped_prewrite_fence_refusal(grouped_failure)
    if grouped_refusal is None or failure_projection is None:
        raise
    if cancellation_observations is None:
        raise AuditIntegrityError(...) from grouped_failure
    ...
    terminal = await self._recover_failed_adoption(services, running, current, coordinator, failure_projection, exc)
...
return terminal
""",
        (
            "services.session_service.fail_composer_async_operation",
            "self._recover_failed_adoption",
            "self._reserve_failed_terminal_projection",
            "SessionOperationLease.acquire",
        ),
    ),
    "_recover_failed_adoption": (
        """
key = (current.session_id, current.operation_id)
cancellations = self._adoption_recovery_cancellations.setdefault(key, [])
try:
    return await self._reconcile_failed_adoption(services, running, current, original_work, original_projection, original)
except BaseException as escaping:
    self._retain_recovery_cancellations(cancellations, escaping)
    raise
""",
        (),
    ),
    "_reconcile_failed_adoption": (
        """
original_work.validate_terminal_failure_work(projection_ticket=original_projection)
if (
    original_work.authority.context != running.session_operation_context
    or original_work.authority.durable_operation_id != current.operation_id
    or original_work.authority.claim_attempt != running.claim.attempt
):
    raise AuditIntegrityError(...)
key = (current.session_id, current.operation_id)
if self._required_coordinators.get(key) is not original_work:
    raise AuditIntegrityError(...)
...
for attempt in range(3):
    witness = original_work.reserve(RequiredWorkSource.TERMINAL_WRITER_READ_SQL, recurrence_ordinal=2 + attempt)
    observed = ...
    original_work.validate_joined_lifecycle_sql_outcome(
        ticket=witness, expected_source=RequiredWorkSource.TERMINAL_WRITER_READ_SQL, actual_outcome=observed
    )
    cancellations.extend(observed.deferred_cancellations)
    if type(observed) is RequiredSQLRaised:
        last_failure = observed.error
    elif type(observed) is RequiredSQLReturned:
        if type(observed.value) is not tuple or len(observed.value) != 2:
            raise AuditIntegrityError(...)
        seen, database_now = observed.value
        if type(seen) is not ComposerOperationRecord or type(database_now) is not datetime:
            raise AuditIntegrityError(...)
        if seen.session_id != current.session_id or seen.operation_id != current.operation_id:
            raise AuditIntegrityError(...)
        if seen.status in ("completed", "failed"):
            self._complete_reconciled_projection(original_projection, cancellations)
            original_work.assert_completed()
            return seen
        if seen.status != "running":
            raise AuditIntegrityError(...)
        ...
        try:
            recovery = await _owned(
                SessionOperationLease.acquire(
                    services.session_service.session_operation_authority,
                    session_id=current.session_id,
                    operation_kind=SessionOperationKind.COMPOSE,
                    owner_instance_id=self._owner_instance_id,
                    lease_seconds=services.session_service.session_operation_lease_seconds,
                ),
                cancellation_observations=cancellations,
            )
        except SessionOperationRecordDamagedError as damage:
            self._complete_reconciled_projection(original_projection, (damage, *cancellations))
            original_work.assert_completed()
            self._adoption_recovery_pending.remove(key)
            del self._adoption_recovery_cancellations[key]
            raise
        except (SessionOperationConflictError, asyncio.CancelledError) as acquisition_failure:
            last_failure = acquisition_failure
            if isinstance(acquisition_failure, asyncio.CancelledError):
                self._retain_recovery_cancellations(cancellations, acquisition_failure)
        else:
            ...
            try:
                if recovery.context.fence.operation_epoch <= running.session_operation_context.fence.operation_epoch:
                    raise AuditIntegrityError(...)
                recovered_work = RequiredWorkCoordinator(
                    RequiredWorkAuthority(
                        RequiredAuthorityKind.DURABLE_COMPOSE, recovery.context, current.operation_id, running.claim.attempt
                    )
                )
                recovery.bind_required_work(recovered_work)
                ...
                sql_ticket = recovered_work.reserve(RequiredWorkSource.TERMINAL_FAILURE_SQL)
                sql_outcome = await _owned(
                    run_required_sql_finish_once(
                        sql_ticket,
                        self._authority.settle_lost,
                        session_operation_context=recovery.context,
                        session_id=current.session_id,
                        operation_id=current.operation_id,
                        failure=selected_failure,
                        authoritative_failure=selected_authoritative,
                    ),
                    cancellation_observations=cancellations,
                )
                recovered_work.validate_recovery_terminal_sql_outcome(ticket=sql_ticket, actual_outcome=sql_outcome)
                ...
                read_ticket = recovered_work.reserve(RequiredWorkSource.TERMINAL_WRITER_READ_SQL)
                ...
                recovered_work.validate_joined_lifecycle_sql_outcome(
                    ticket=read_ticket, expected_source=RequiredWorkSource.TERMINAL_WRITER_READ_SQL, actual_outcome=read_outcome
                )
                ...
                if type(terminal) is not ComposerOperationRecord:
                    raise AuditIntegrityError(...)
                if terminal.session_id != current.session_id or terminal.operation_id != current.operation_id:
                    raise AuditIntegrityError(...)
                if type(sql_outcome) is RequiredSQLReturned and sql_outcome.value != terminal:
                    raise AuditIntegrityError(...)
                if terminal.status in ("completed", "failed"):
                    ...
                    original_work.assert_completed()
                    return terminal
                if terminal.status != "running" or type(sql_outcome) is not RequiredSQLRaised:
                    raise ComposerTerminalSQLCompletionUnknown(...)
                raise ComposerTerminalSQLCompletionUnknown(...) from sql_outcome.error
            except BaseException as failure_during_recovery:
                body_failure = failure_during_recovery
                raise
            finally:
                try:
                    await _owned(recovery.close(), cancellation_observations=cancellations)
                except BaseException as close_failure:
                    ...
                    raise
    else:
        raise AuditIntegrityError(...)
    ...
raise ComposerTerminalSQLCompletionUnknown(...) from last_failure
""",
        ("SessionOperationLease.acquire", "original_work.reserve", "recovered_work.reserve", "recovery.bind_required_work"),
    ),
    "_reserve_failed_terminal_projection": (
        """
if type(coordinator) is not RequiredWorkCoordinator:
    raise AuditIntegrityError(...)
existing = [ticket for ticket in coordinator.tickets if ticket.key.source is RequiredWorkSource.TERMINAL_FAILURE_PROJECTION]
if len(existing) > 1:
    raise AuditIntegrityError(...)
if existing:
    projection = existing[0]
else:
    projection = coordinator.reserve(
        RequiredWorkSource.TERMINAL_FAILURE_PROJECTION, transition_ordinal=0, semantic_ordinal=0, recurrence_ordinal=0
    )
coordinator.validate_terminal_failure_work(projection_ticket=projection)
return projection
""",
        (),
    ),
    "_job": (
        """
...
if record is None:
    raise AuditIntegrityError(...)
...
running: ComposerOperationRunning | None = None
started_handoff = False
...
try:
    while not acquired:
        if await self._queued_outcome(claim, record):
            return None
        if self._stopping or self._instance_draining.is_set():
            await _owned(run_sync_in_worker(self._authority.release_claim, claim))
            return None
        ...
    context = await _owned(
        run_sync_in_worker(services.session_service.session_operation_authority.start_composer_async_operation, claim, ...)
    )
    running = ComposerOperationRunning(claim=claim, session_operation_context=context)
    coordinator = RequiredWorkCoordinator(
        RequiredWorkAuthority(RequiredAuthorityKind.DURABLE_COMPOSE, context, claim.operation_id, claim.attempt)
    )
    adoption_key = (claim.session_id, claim.operation_id)
    self._required_coordinators[adoption_key] = coordinator
    ...
    lease = await SessionOperationLease.adopt(
        services.session_service.session_operation_authority,
        context,
        lease_seconds=services.session_service.session_operation_lease_seconds,
        required_work=coordinator,
        cancellation_observations=adoption_cancellations,
    )
    started_handoff = True
    await self._run_started(services, running, lease)
except SessionOperationConflictError as conflict:
    if conflict.run_detail is None and not isinstance(conflict, SessionOperationRecordDamagedError):
        await _owned(run_sync_in_worker(self._authority.release_claim, claim))
        return None
    if running is not None:
        raise
    await _owned(
        run_sync_in_worker(
            self._authority.settle_unstarted,
            claim,
            ...,
            failure=project_composer_operation_error(conflict, request_id=record.request_id),
            authoritative_failure=conflict.run_detail is not None,
        )
    )
except ComposerOperationPreconditionRefused as exc:
    await _owned(run_sync_in_worker(self._authority.settle_unstarted, claim, ..., failure=exc.error))
except ComposerOperationCancelledBeforeStart:
    await _owned(
        run_sync_in_worker(
            self._authority.settle_unstarted, claim, ..., failure=request_cancelled_error(request_id=record.request_id)
        )
    )
except asyncio.CancelledError as exc:
    if running is None:
        await _owned(run_sync_in_worker(self._authority.release_claim, claim))
    elif not started_handoff:
        observations = self._begin_adoption_failure_custody(running, exc)
        terminal = await self._settle_failure(services, running, exc, adoption_failed=True, cancellation_observations=observations)
        return _AdoptionSettlementHandoff(terminal, tuple(observations))
    raise
except BaseException as exc:
    if running is None:
        await _owned(
            run_sync_in_worker(
                self._authority.settle_unstarted,
                claim,
                session_id=claim.session_id,
                operation_id=claim.operation_id,
                failure=project_composer_operation_error(exc, request_id=record.request_id),
                authoritative_failure=_authoritative_failure(exc),
            )
        )
    elif not started_handoff:
        observations = self._begin_adoption_failure_custody(running, exc)
        terminal = await self._settle_failure(services, running, exc, adoption_failed=True, cancellation_observations=observations)
        return _AdoptionSettlementHandoff(terminal, tuple(observations))
    else:
        raise
finally:
    if acquired:
        lock.release()
return None
""",
        ("SessionOperationLease.adopt", "RequiredWorkCoordinator", "self._settle_failure", "self._run_started"),
    ),
    # -- proposal acceptance and settlement ----------------------------------
    "accept_composition_proposal": (
        """
...
async with ...:
    ...
    if pipeline_authority is not None:
        ...
        if body is None or body.draft_hash is None:
            ...
        try:
            route_settlement = await settle_pipeline_proposal_under_compose_lock(
                ...,
                authority=pipeline_authority,
                draft_hash=body.draft_hash,
                session_operation_context=lease.context,
                required_work=required_work,
                required_binding=RequiredWorkBinding(required_work, 0, 0, RequiredWorkRole.TURN),
            )
        except ComposerRuntimePreflightError as preflight_error:
            ...
        except BaseException as primary:
            ...
            raise_required_proposal_failure(required_work, primary, lease=lease, method=method, route=route)
        else:
            cleanup = await close_required_proposal_lease(lease, coordinator=required_work)
            ...
            return _composition_proposal_response(route_settlement.settlement.proposal)
        ...
    durable_transition = False
    cancellation_deferred = False
    try:
        blob_effect_applied = False
        if is_approval_required_blob_store_only_mutation_tool(proposal.tool_name):
            blob_effect_applied = await service.has_applied_blob_proposal_effect(
                session_id=session.id, proposal_id=proposal.id, session_operation_context=lease.context
            )
        if proposal.status == "committed" and blob_effect_applied:
            durable_transition = True
            ...
            return response
        if proposal.status != "pending":
            raise HTTPException(status_code=409, detail=...)
        if not is_proposal_eligible_tool(proposal.tool_name):
            refusal_cancellations = _DeferredCancellationState()
            try:
                await _await_with_deferred_cancellation(
                    service.reject_composition_proposal(
                        session_id=session.id,
                        proposal_id=proposal.id,
                        actor=f"system:proposal-ineligible:user:{user.user_id}",
                        session_operation_context=lease.context,
                        refusal=ProposalAcceptanceRefusal.TOOL_NOT_ELIGIBLE,
                    ),
                    state=refusal_cancellations,
                )
            except ProposalStateConflictError as conflict:
                refusal_cancellations.raise_if_requested()
                raise HTTPException(status_code=409, detail=...) from conflict
            durable_transition = True
            refusal_cancellations.raise_if_requested()
            raise HTTPException(
                status_code=422, detail={"detail": ..., "error_type": "proposal_tool_not_eligible", "tool_name": proposal.tool_name}
            )
        current_record = await service.get_current_state(session.id)
        current_state_id = current_record.id if current_record is not None else None
        graph_change_without_base = (
            proposal.base_state_id is None and current_state_id is not None and not is_blob_store_only_mutation_tool(proposal.tool_name)
        )
        changed_base = proposal.base_state_id is not None and proposal.base_state_id != current_state_id
        if (graph_change_without_base or changed_base) and not (blob_effect_applied and current_record is not None):
            raise HTTPException(status_code=409, detail={"error_type": "proposal_base_state_changed", "detail": ...})
        ...
        if blob_effect_applied:
            ...
            committed, was_cancelled = await _await_with_deferred_cancellation(
                service.accept_composition_proposal(
                    session_id=session.id,
                    proposal_id=proposal.id,
                    expected_current_state_id=current_record.id if current_record is not None else None,
                    state=accepted_state,
                    actor=f"user:{user.user_id}",
                    admission=None,
                    session_operation_context=lease.context,
                )
            )
            cancellation_deferred = cancellation_deferred or was_cancelled
            durable_transition = True
            ...
            return response
        legacy_cancellations = _DeferredCancellationState()
        acceptance = AdmissionCapture.for_call(
            proposal.tool_name,
            current_state,
            session_scope=f"session:{session.id}",
            plugin_snapshot=plugin_snapshot,
            expected=proposal_authority.admission,
        )
        try:
            result, was_cancelled = await _await_with_deferred_cancellation(
                run_sync_in_worker(
                    execute_tool,
                    proposal.tool_name,
                    ReceivedToolArguments(arguments),
                    current_state,
                    policy_catalog,
                    ...,
                    plugin_snapshot=plugin_snapshot,
                    session_operation_context=lease.context,
                    session_operation_authority=service.session_operation_authority,
                    effect_origin=ProposalAcceptance(proposal.id),
                    admission=acceptance,
                    validate_arguments=True,
                    require_data_dir_for_paths=True,
                    require_explicit_file_sink_policy=True,
                ),
                state=legacy_cancellations,
            )
        except ToolArgumentError as argument_error:
            durable_transition = await _reject_legacy_proposal_refusal(
                service,
                session_id=session.id,
                proposal_id=proposal.id,
                actor=f"system:argument-invalid:user:{user.user_id}",
                admission=acceptance.operation,
                lease=lease,
                cancellations=legacy_cancellations,
            )
            legacy_cancellations.raise_if_requested()
            raise HTTPException(
                status_code=422, detail={"detail": ..., "error_type": "proposal_argument_invalid", "tool_name": proposal.tool_name}
            ) from argument_error
        ...
        control_refusal: RequiredControlRefusal | None = None
        if result.success and result.updated_state.version > current_state.version:
            control_refusal, was_cancelled = await _await_with_deferred_cancellation(
                run_sync_in_worker(required_control_refusal, current_state, result.updated_state, plugin_snapshot, policy_catalog),
                state=legacy_cancellations,
            )
            ...
        if control_refusal is not None:
            durable_transition = await _reject_legacy_proposal_refusal(
                service,
                session_id=session.id,
                proposal_id=proposal.id,
                actor=f"system:required-controls-changed:user:{user.user_id}",
                admission=acceptance.operation,
                lease=lease,
                cancellations=legacy_cancellations,
            )
            ...
            raise HTTPException(
                status_code=422,
                detail={
                    "detail": ...,
                    "error_type": "proposal_required_controls_changed",
                    "tool_name": proposal.tool_name,
                    "missing_controls": ...,
                },
            )
        if (
            result.success
            and not is_blob_store_only_mutation_tool(proposal.tool_name)
            and composition_content_hash(result.updated_state) == composition_content_hash(current_state)
        ):
            durable_transition = await _reject_legacy_proposal_refusal(
                service,
                session_id=session.id,
                proposal_id=proposal.id,
                actor=f"system:no-change:user:{user.user_id}",
                admission=acceptance.operation,
                lease=lease,
                cancellations=legacy_cancellations,
            )
            ...
            raise HTTPException(
                status_code=422, detail={"detail": ..., "error_type": "proposal_no_change", "tool_name": proposal.tool_name}
            )
        if result.success and result.updated_state.version > current_state.version:
            qualification, was_cancelled = await _await_with_deferred_cancellation(
                run_sync_in_worker(qualify_editable_checkpoint, result.updated_state), state=legacy_cancellations
            )
            cancellation_deferred = cancellation_deferred or was_cancelled
            if not qualification.eligible:
                result = _candidate_rejection_result(...)
        accepted_state = None
        if result.updated_state.version == current_state.version:
            if not result.success:
                ...
                try:
                    _rejected, was_cancelled = await _await_with_deferred_cancellation(
                        service.reject_composition_proposal(
                            session_id=session.id,
                            proposal_id=proposal.id,
                            actor=f"system:auto_reject_validation_failed:user:{user.user_id}",
                            admission=acceptance.operation,
                            session_operation_context=lease.context,
                        )
                    )
                    cancellation_deferred = cancellation_deferred or was_cancelled
                    durable_transition = True
                except ProposalStateConflictError:
                    pass
                if cancellation_deferred:
                    raise asyncio.CancelledError
                raise HTTPException(
                    status_code=422,
                    detail={
                        "detail": ...,
                        "error_type": "proposal_validation_failed",
                        "tool_name": proposal.tool_name,
                        "validation_errors": ...,
                    },
                )
            if not is_approval_required_blob_store_only_mutation_tool(proposal.tool_name):
                raise AuditIntegrityError(...)
            ...
        else:
            ...
        ...
        try:
            committed, was_cancelled = await _await_with_deferred_cancellation(
                service.accept_composition_proposal(
                    session_id=session.id,
                    proposal_id=proposal.id,
                    expected_current_state_id=current_record.id if current_record is not None else None,
                    state=accepted_state,
                    actor=f"user:{user.user_id}",
                    admission=acceptance.operation,
                    session_operation_context=lease.context,
                    prepared_interpretations=prepared_interpretations,
                )
            )
            cancellation_deferred = cancellation_deferred or was_cancelled
        except KeyError:
            raise HTTPException(status_code=404, detail=...) from None
        except (StaleComposeStateError, ProposalStateConflictError, InterpretationResolveError, PromptFileReviewStale) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        durable_transition = True
        response = _composition_proposal_response(committed)
    except BaseException as primary:
        if durable_transition:
            ...
        else:
            await _close_proposal_lease_before_commit(lease, primary=primary)
        raise
    ...
    return response
""",
        (
            "service.accept_composition_proposal",
            "service.reject_composition_proposal",
            "service.has_applied_blob_proposal_effect",
            "settle_pipeline_proposal_under_compose_lock",
            "_reject_legacy_proposal_refusal",
        ),
    ),
    "_settle_pipeline_proposal_under_compose_lock": (
        """
if required_work is not None:
    if type(required_work) is not RequiredWorkCoordinator:
        raise AuditIntegrityError(...)
    if required_work.authority.context != session_operation_context:
        raise AuditIntegrityError(...)
service: SessionServiceProtocol = services.session_service
proposal = authority.row
if required_work is not None:
    if required_work.authority.proposal_id != str(proposal.id) or required_work.authority.tool_call_id != proposal.tool_call_id:
        raise RuntimeError(...)
    proposal_work = required_work
else:
    ...
if required_binding is not None and type(required_binding) is not RequiredWorkBinding:
    raise AuditIntegrityError(...)
rejection_binding = (
    RequiredWorkBinding(proposal_work, 0, 0, RequiredWorkRole.TURN, running) if required_binding is None else required_binding
)
if rejection_binding.coordinator is not proposal_work:
    raise AuditIntegrityError(...)
rejection_binding.validate_context(session_operation_context)
cancellation_state = _DeferredCancellationState()
if draft_hash != authority.proposal.draft_hash:
    raise HTTPException(status_code=409, detail=...)
checked_proposal_display(proposal)
if proposal.status == "committed":
    ...
    replay_cancellation = cancellation_state
    try:
        replayed, _ = await _await_with_deferred_cancellation(
            service.replay_pipeline_composition_proposal(
                authority=authority, prepared_interpretations=prepared_interpretations, required_work=read_ticket
            ),
            state=replay_cancellation,
        )
    except BaseException:
        ...
        raise
    ...
    return outcome
if proposal.status != "pending":
    raise HTTPException(status_code=409, detail=...)
...
try:
    prepared, _ = await _await_with_deferred_cancellation(
        prepare_pipeline_proposal_commit(
            ..., authority=authority, current_state=current_state, actor=f"user:{user_id}", config=PipelineCommitConfig(
                ...,
                session_operation_context=session_operation_context,
                session_operation_authority=service.session_operation_authority,
            )
        ),
        state=cancellation_state,
    )
except PipelineCommitError as exc:
    try:
        persisted_dispatch = recovery.binding if recovery is not None else exc.dispatch if exc.invocation is None else None
        captured = (exc.invocation,) if exc.invocation is not None else tuple(recorder.invocations)
        if captured:
            bindings, _ = await _await_with_deferred_cancellation(
                _persist_tool_invocations(
                    service,
                    proposal.session_id,
                    captured,
                    None,
                    plugin_crash_pending=True,
                    required_audit=True,
                    required_work=proposal_work,
                    session_operation_context=session_operation_context,
                    session_operation_kind=session_operation_context.operation_kind,
                ),
                state=cancellation_state,
            )
            if exc.invocation is not None and exc.invocation.status is ComposerToolStatus.SUCCESS:
                if exc.dispatch is None or len(bindings) != 1:
                    raise RuntimeError(...) from exc
                persisted_dispatch = bindings[0]
            elif exc.invocation is not None and (exc.dispatch is not None or bindings):
                raise AuditIntegrityError(...) from exc
        reason_by_code: dict[str, PipelineProposalRejectionReason] = {
            "CANDIDATE_EXECUTOR_MISMATCH": "candidate_executor_mismatch",
            "VALIDATION_FAILED": "validation_failed",
            "ARGUMENT_ERROR": "validation_failed",
            "NO_CHANGE": "no_change",
            "BASE_CONFLICT": "base_conflict",
            "REQUIRED_CONTROLS_CHANGED": "policy_changed",
        }
        if exc.code in reason_by_code:
            reason = reason_by_code[exc.code]
            await reject_pipeline_with_required_custody(
                service,
                expected=PipelineRejectionExpected(
                    authority,
                    reason,
                    persisted_dispatch,
                    f"system:pipeline_commit:user:{user_id}",
                    user_id,
                    session_operation_context,
                    running,
                ),
                binding=rejection_binding,
            )
    except BaseException as cleanup_exc:
        raise original_outcome_group(..., exc, cleanup_exc, *cancellation_state.cancellations) from None
    if cancellation_state.requested:
        raise BaseExceptionGroup(..., [exc, *cancellation_state.cancellations]) from None
    if exc.code == "TIMEOUT":
        public_error = HTTPException(status_code=504, detail=...)
    elif exc.code == "REQUIRED_CONTROLS_CHANGED":
        public_error = HTTPException(
            status_code=422,
            detail={
                "detail": ...,
                "error_type": "proposal_required_controls_changed",
                "tool_name": "set_pipeline",
                "missing_controls": ...,
            },
        )
    elif exc.code in {"NO_CHANGE", "ARGUMENT_ERROR"}:
        diagnosis = ...
        public_error = HTTPException(
            status_code=422,
            detail={
                "detail": ...,
                "error_type": "proposal_no_change" if exc.code == "NO_CHANGE" else "proposal_argument_invalid",
                "tool_name": "set_pipeline",
            },
        )
    else:
        status_code = 409 if exc.code in {"BASE_CONFLICT", "NOT_PENDING"} else 422
        public_error = HTTPException(status_code=status_code, detail=str(exc))
    raise original_outcome_group(..., exc, public_error) from None
except BaseException as exc:
    captured = tuple(recorder.invocations)
    if captured:
        await _await_with_deferred_cancellation(
            _persist_tool_invocations(
                service,
                proposal.session_id,
                captured,
                None,
                plugin_crash_pending=True,
                required_audit=True,
                required_work=proposal_work,
                session_operation_context=session_operation_context,
                session_operation_kind=session_operation_context.operation_kind,
            ),
            state=cancellation_state,
        )
    ...
    raise
publication_projection = None
try:
    if isinstance(prepared, RecoveredPipelineCommit):
        bindings = (prepared.dispatch,)
    else:
        bindings, _ = await _await_with_deferred_cancellation(
            _persist_tool_invocations(
                service,
                proposal.session_id,
                (prepared.invocation,),
                None,
                plugin_crash_pending=False,
                required_audit=True,
                required_work=proposal_work,
                session_operation_context=session_operation_context,
                session_operation_kind=session_operation_context.operation_kind,
            ),
            state=cancellation_state,
        )
    if len(bindings) != 1:
        raise RuntimeError(...)
    ...
    handoff, _ = await _await_with_deferred_cancellation(
        service.settle_pipeline_composition_proposal_finish_once(
            ...,
            draft_hash=draft_hash,
            state=state_data,
            dispatch=bindings[0],
            actor=f"user:{user_id}",
            required_trust_mode=required_trust_mode,
            session_operation_context=session_operation_context,
            running=running,
            coordinator=proposal_work,
            required_work=publication_ticket,
            publication_projection_work=publication_projection,
            revocation_required_work=revocation_ticket,
            revocation_projection_work=revocation_projection,
        ),
        state=cancellation_state,
    )
except BaseException as exc:
    ...
    raise
if publication_projection is None:
    raise AuditIntegrityError(...)
for cancellation in handoff.deferred_cancellations:
    cancellation_state.retain(cancellation)
if isinstance(handoff, ComposerPipelineBusinessReturned):
    publication_projection.begin_projection()
    try:
        settled = handoff.result
        _validate_pipeline_publication_result(settled, proposal)
    except BaseException as exc:
        publication_projection.complete_owned(exc)
        raise
    publication_projection.complete_owned()
    cancellation_state.raise_if_requested()
    return PipelineRouteSettlement(settlement=settled, validation=validation)
if isinstance(handoff, (ComposerPipelineRevocationCompleted, ComposerPipelineRaised)):
    if handoff.publication_projection_disposition is not handoff.publication_projection_unused.disposition:
        raise AuditIntegrityError(...)
    publication_projection.complete_unused(handoff.publication_projection_unused)
    if isinstance(handoff, ComposerPipelineRaised):
        ...
        raise handoff.error
    cancellation_state.raise_if_requested()
    raise TrustModeAutoCommitRevokedError(...)
raise AuditIntegrityError(...)
""",
        (
            "service.replay_pipeline_composition_proposal",
            "service.settle_pipeline_composition_proposal_finish_once",
            "reject_pipeline_with_required_custody",
            "_persist_tool_invocations",
        ),
    ),
    "settle_pipeline_proposal_under_compose_lock": (
        """
...
try:
    result = await _settle_pipeline_proposal_under_compose_lock(
        ...,
        authority=authority,
        draft_hash=draft_hash,
        required_trust_mode=required_trust_mode,
        session_operation_context=session_operation_context,
        running=running,
        required_work=child,
        required_binding=child_binding,
    )
except BaseException as original:
    if required_work is None or child is None or producer is None:
        raise
    try:
        child.assert_completed()
    except BaseException as incomplete:
        raise BaseExceptionGroup(..., [original, incomplete]) from None
    roots = [original]
    ...
    for receipt in child.failure_receipts():
        if any(all(w is not leaf for leaf in original_leaves) for w in receipt.original_category_witnesses):
            roots.append(receipt.original_root)
    retained = original if len(roots) == 1 else BaseExceptionGroup(..., roots)
    required_work.complete_proposal_child(child, producer, retained)
    if retained is original:
        raise
    raise retained from None
if required_work is not None and child is not None and producer is not None:
    required_work.complete_proposal_child(child, producer)
return result
""",
        ("_settle_pipeline_proposal_under_compose_lock", "required_work.complete_proposal_child"),
    ),
}


# method -> tests of the refusals its outline elides, in source order
REFUSALS = {
    "_run_composer_terminal_sql": ("isinstance(outcome, BaseException)",),
    "fail_composer_async_operation": ("frozen_failure_message_id is None",),
    "complete_composer_async_operation": ("assistant_record is None",),
    "_create_app": (
        "settings is None",
        "settings.secret_key == 'change-me-in-production' and (not _allow_insecure_test_keys(settings.host))",
        "plugin_snapshot is None",
        "web_instance_membership.draining is not instance_draining",
        "multi_worker_reason is not None",
        "request.scope['type'] != 'http'",
        "exc.errno not in _RETRYABLE_STORAGE_ERRNOS",
    ),
    "_run_composer_turn": (
        "turn.budget_seconds != budget_anchor.remaining_at_running_seconds",
        "observation.compose_result is not None or observation.pending_exception_llm_calls or observation.audit_cohort_durable or (observation.compose_base_state_id is not None)",
        "request_lifecycle.durable_completed",
        "compose_base_state_id != request.state_id",
        "not isinstance(ingress_result, MessageIngressFresh)",
        "ingress_cancellation is not None",
        "latest_user is None or latest_user.id != request.expected_user_message_id",
        "any((row.role == 'assistant' and (not row.tool_calls) for row in recompose_conversation[latest_user_index + 1:]))",
        "any((p.user_message_id == latest_user.id and p.pipeline_metadata is not None and (p.status in ('pending', 'committed')) for p in proposals))",
        "not send_conversation or send_conversation[-1].id != turn_user_message_id",
        "commit_timeout_seconds <= 0",
        "composition_content_hash(result.state) != composition_content_hash(state)",
        "gate_changed and identity is None",
        "type(history_outcome) is not _RetainedOperationReadOutcome",
        "history_outcome.original_error is not None",
        "history_cancellations",
        "len(history_cancellations) == 1",
        "history_cancellations",
        "retained_operation_context is None",
        "compose_budget_seconds <= 0",
        "compose_budget_seconds <= 0",
        "post_provider_error is not None",
        "type(failure) is not ComposerToolFailure",
        "crash is None",
        "isinstance(crash_failure, BaseExceptionGroup)",
        "isinstance(crash_failure, BaseExceptionGroup)",
        "isinstance(exc, CredentialMaterialRefused)",
        "post_provider_error is not None",
        "type(post_provider_error) is ComposerTurnDeadlineExpired and continuation_cancellations",
        "secondary",
        "settled_record is None",
        "deferred_cancellation is not None",
        "observation.deferred_cancellation is not None",
        "request_lifecycle.durable_completed",
        "len(auto_title_cancellations) > 1",
        "len(auto_title_cancellations) > 1",
        "len(auto_title_cancellations) > 1",
    ),
    "_run_started_under_lease": (
        "len(settlement.deferred_cancellations) == 1",
        "owner is None",
        "watcher_failures",
        "unhandled_primary is not None",
        "len(watcher_failures) == 1",
    ),
    "_reconcile_failed_adoption": (
        "type(read_outcome) is RequiredSQLRaised",
        "body_failure is not None and close_failure is not body_failure",
    ),
    "accept_composition_proposal": (
        "body is None or body.draft_hash is None",
        "not cleanup",
        "cleanup_cancelled",
        "cancellation_deferred or cleanup_cancelled",
        "cancellation_deferred",
        "cancellation_deferred",
        "cleanup_cancelled and (not isinstance(primary, asyncio.CancelledError))",
        "cancellation_deferred or cleanup_cancelled",
    ),
    "_settle_pipeline_proposal_under_compose_lock": (
        "committed_state_id is None",
        "type(replayed) is not PipelineProposalSettlementResult or replayed.proposal.id != proposal.id or replayed.state.id != proposal.committed_state_id or (replayed.state.session_id != proposal.session_id)",
        "cancellation_state.requested",
        "cancellation_state.requested",
        "cancellation_state.requested",
    ),
    "settle_pipeline_proposal_under_compose_lock": (
        "required_binding is not None and type(required_binding) is not RequiredWorkBinding",
        "type(required_work) is not RequiredWorkCoordinator",
        "required_work.authority.context != session_operation_context",
        "parent_binding.coordinator is not required_work",
    ),
}


def reviewed_outline_failures(label, functions):
    """Compare each ``name -> definition`` with its outline; every name must have one."""
    failures = [reviewed_order_failure(function, *OUTLINES[name], refusals=REFUSALS.get(name, ())) for name, function in functions.items()]
    return [f"{label}: {failure}" for failure in failures if failure is not None]
