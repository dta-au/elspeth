"""Run-bound payload ports, from staging through fenced publication."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import NodeType, RunMode, RunStatus
from elspeth.contracts.payload_admission import PayloadAdmissionError, SealedAttempt
from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyManifest, DependencyRejection
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError, PayloadLedgerError, PinMember
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import (
    DestructivePayloadStore,
    EphemeralPayloadStore,
    IntegrityError,
    PayloadNotFoundError,
    PayloadStore,
)
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.held_locks import RunLockWaits
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import (
    PayloadAttemptState,
    payload_attempts_table,
    payload_audit_events_table,
    payload_holders_table,
    runs_table,
)
from elspeth.core.payload_ledger import files, inline, runtime
from elspeth.core.payload_ledger.admission import admit_run_on, run_header_publication_keys
from elspeth.core.payload_ledger.admission_check import check_admission
from elspeth.core.payload_ledger.arbitration import PayloadDeadlineError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.liveness import NestedAcquisitionError
from elspeth.core.payload_ledger.permit import stage_for_permit
from elspeth.core.payload_ledger.pins import release_pin_on, require_source_pin_page_on
from elspeth.core.payload_ledger.publication import prepare_staging, publish_staging_on
from elspeth.core.payload_ledger.rejections import record_refused_references, record_rejection
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadRequest, RunPayloadStore
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_token_for, make_factory, register_test_node
from tests.helpers.payload_pins import header_rows_on, issue_source_pin_on
from tests.unit.core.payload_ledger.test_admission import _PERMIT, _RUN, _header, _seat
from tests.unit.core.payload_ledger.test_phase_retry import hold_database

_DATA = b"runtime payload"
_KEY = sha256(_DATA).hexdigest()
_ABSENT = sha256(b"absent").hexdigest()


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def staged(db: LandscapeDB, tmp_path: Path, *, run_id: str = _RUN, permit: RunStartPermitBinding | None = None) -> RunPayloadContext:
    if permit is not None:
        assert run_id == permit.run_id
        return stage_for_permit(db, root=tmp_path / "payload", permit=permit)
    return RunPayloadContext.stage(db, root=tmp_path / "payload", run_id=run_id)


def promoted(context: RunPayloadContext, *, permit: RunStartPermitBinding | None = None) -> CoordinationToken:
    db, admission, associations = context.db, context.admission, context.associations
    source = admission.source_pin
    checked = check_admission(db, admission, permit=permit)
    publication_id, operation_id = run_header_publication_keys(admission.staging.reservation_id)
    publication = prepare_staging(
        admission.binding,
        admission.staging,
        publication_id=publication_id,
        operation_id=operation_id,
        owner_table="runs",
        owner_key=context.run_id,
        seals=admission.sealed,
        associations=associations,
    )
    with (
        db.write_connection() as conn,
        header_rows_on(conn, admission, publication),
        admit_run_on(conn, run_id=context.run_id, admission=admission, permit=permit, checked=checked) as created,
    ):
        _header(conn, created, permit=permit, run_id=context.run_id, replay_from_run_id=None if source is None else source.holder.holder_id)
        token = _seat(conn, RunCoordinationRepository(db.engine), run_id=context.run_id)
        publish_staging_on(conn, admission.binding, admission.staging, admission=created, publication=publication)
    return token


def test_destruction_is_a_separate_port(tmp_path: Path) -> None:
    assert "delete" not in vars(PayloadStore)
    assert "delete" in vars(DestructivePayloadStore)
    assert not isinstance(FilesystemPayloadStore(tmp_path / "payload"), EphemeralPayloadStore)


class RuntimeCases:
    def test_storage_policy_preserves_uncertain_shared_misses(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        assert RunPayloadPolicy.for_storage(shared=False) == RunPayloadPolicy()
        policy = RunPayloadPolicy.for_storage(shared=True)
        store = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, policy=policy).store
        assert store.store(_DATA) == _KEY
        (store.binding.root / _KEY[:2] / _KEY).unlink()
        with patch.object(files, "sleep") as wait, pytest.raises(files.PayloadUnavailableError):
            store.exists(_KEY)
        assert 0 < wait.call_count <= policy.reopen_policy.max_reopens

    def test_missing_header_publication_refuses_activation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        admission = context.admission
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=admission, permit=None) as created:
            _header(conn, created, permit=None)
            token = _seat(conn, RunCoordinationRepository(ledger_db.engine))
        with pytest.raises(PayloadAdmissionError):
            context.activate(token=token)

    def test_exact_reservation_retries_and_supplied_handoff(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = RunPayloadRequest.create(ledger_db, run_id=_RUN)
        stage = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, request=request)
        retry = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, request=request)
        assert retry.admission == stage.admission
        with pytest.raises(PayloadAuthorityError):
            staged(ledger_db, tmp_path)
        with pytest.raises(PayloadAuthorityError):
            RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id="other", request=request)
        store = stage.store
        assert store is stage.store and store.run_id == stage.run_id == _RUN and store.db is ledger_db
        assert store.authority == stage.admission.staging
        assert store.binding == stage.admission.binding
        mismatched = replace(store._ledger, binding=replace(store.binding, root_id="f" * 32))
        with ledger_db.read_only_connection() as conn:
            assert request.matches_on(conn, store._ledger)
            assert not request.matches_on(conn, mismatched)
        assert "delete" not in dir(store)
        assert store.store_as(_DATA, field_name="input", critical=True) == _KEY
        assert store.store_as(_DATA, field_name="copy", critical=False) == _KEY
        assert store.store_as(_DATA, field_name="input", critical=True) == _KEY
        assert stage.associations == (PayloadAssociation("copy", _KEY, False), PayloadAssociation("input", _KEY, True))
        assert len(stage.admission.sealed) == 1
        with ledger_db.connection() as conn:
            assert conn.execute(select(payload_attempts_table.c.state)).scalars().all() == [PayloadAttemptState.SEALED]
        restored = RunPayloadContext.from_admission(ledger_db, admission=stage.admission, associations=stage.associations)
        assert restored.store.retrieve(_KEY) == _DATA
        assert restored.admission == stage.admission and restored.associations == stage.associations
        with pytest.raises(PayloadLedgerError):
            RunPayloadContext.from_admission(ledger_db, admission=stage.admission, associations=())

    def test_held_reads_enforce_cap_and_absence(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = staged(ledger_db, tmp_path).store
        assert not store.exists(_ABSENT)
        with pytest.raises(PayloadNotFoundError):
            store.retrieve_bounded(_ABSENT, max_bytes=1)
        assert store.store(_DATA) == _KEY
        assert store.exists(_KEY) and store.retrieve(_KEY) == _DATA
        assert store.retrieve_bounded(_KEY, max_bytes=len(_DATA)) == _DATA
        with patch.object(files, "verify_member", side_effect=AssertionError("bounded retrieval must never adopt")):
            assert store.retrieve_bounded(_KEY, max_bytes=1) is None
        with pytest.raises(ValueError):
            store.retrieve_bounded(_KEY, max_bytes=-1)
        path = store.binding.root / _KEY[:2] / _KEY
        path.write_bytes(b"bad")
        with pytest.raises(IntegrityError):
            store.exists(_KEY)
        with pytest.raises(IntegrityError):
            store.retrieve(_KEY)
        path.unlink()
        with pytest.raises(files.MissingPayloadError):
            store.exists(_KEY)

    def test_prepared_and_executing_mint_distinct_capabilities(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path, permit=_PERMIT)
        assert stage.store.store(_DATA) == _KEY
        assert stage.associations == (PayloadAssociation("preflight", _KEY, True),)
        token = promoted(stage, permit=_PERMIT)
        with pytest.raises(PayloadAdmissionError):
            stage.activate(token=token)
        prepared = stage.activate(token=token, prepared_permit=_PERMIT)
        assert prepared is not stage.store
        assert prepared.authority.token == token
        assert prepared.authority.holder == stage.store.authority.holder
        assert prepared.authority.reservation_id == stage.store.authority.reservation_id
        assert prepared.retrieve(_KEY) == _DATA
        with pytest.raises(FrozenInstanceError):
            prepared.__setattr__("_ledger", stage.store._ledger)
        with pytest.raises(PayloadLedgerError):
            stage.store.store(_DATA)
        with pytest.raises(PayloadLedgerError):
            stage.store.retrieve(_KEY)
        RunStartAdmissionRepository(ledger_db).mark_executing(_PERMIT, coordination_token=token)
        with pytest.raises(PayloadLedgerError):
            prepared.store(b"no longer prepared")
        with pytest.raises(PayloadLedgerError):
            prepared.retrieve(_KEY)
        with pytest.raises(PayloadAdmissionError):
            stage.activate(token=token, prepared_permit=_PERMIT)
        current = stage.activate(token=token)
        assert current is not prepared
        assert current.retrieve(_KEY) == _DATA
        resumed = RunPayloadStore.resume(ledger_db, binding=stage.admission.binding, token=token)
        assert resumed.authority == current.authority
        assert resumed.store(b"resumed") == sha256(b"resumed").hexdigest()

    def test_same_engine_gate_before_cache_or_checkout(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        stage.store.store(_DATA)
        with ledger_db.connection(), patch.object(files, "read_held") as read, patch.object(files, "verify_member") as verify:
            with pytest.raises(NestedAcquisitionError):
                stage.store.store(_DATA)
            with pytest.raises(NestedAcquisitionError):
                stage.store.exists(_KEY)
            with pytest.raises(NestedAcquisitionError):
                stage.store.retrieve(_KEY)
            with pytest.raises(NestedAcquisitionError):
                stage.store.retrieve_bounded(_KEY, max_bytes=1)
            with pytest.raises(NestedAcquisitionError):
                staged(ledger_db, tmp_path, run_id="second")
            read.assert_not_called()
            verify.assert_not_called()

    def test_prepared_receipt_rechecks_permit_and_exact_seals(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        token = promoted(context, permit=_PERMIT)
        active = context.activate(token=token, prepared_permit=_PERMIT)
        assert active.store(_DATA) == _KEY
        publication = active.prepare(
            (PayloadAssociation("input", _KEY, True),),
            operation_id="op",
            publication_id="commit",
            owner_table="operations",
            owner_key="one",
        )
        with ledger_db.connection() as conn:
            assert not publication.matches_on(conn)
            with pytest.raises(NestedAcquisitionError):
                active.adopt(_KEY)
            with pytest.raises(NestedAcquisitionError):
                active.prepare((), operation_id="other", publication_id="other", owner_table="operations", owner_key="two")
        RunStartAdmissionRepository(ledger_db).mark_executing(_PERMIT, coordination_token=token)
        with pytest.raises(PayloadLedgerError), ledger_db.write_connection() as conn:
            publication.publish_on(conn)
        current = context.activate(token=token)
        current.adopt(_KEY)
        exact = current.prepare(
            (PayloadAssociation("input", _KEY, True),),
            operation_id="op",
            publication_id="commit",
            owner_table="operations",
            owner_key="one",
        )
        with ledger_db.write_connection() as conn:
            assert exact.publish_on(conn) == exact.receipt
        with ledger_db.connection() as conn:
            assert exact.matches_on(conn)
            assert not publication.matches_on(conn)
        with ledger_db.write_connection() as conn:
            assert exact.publish_on(conn) == exact.receipt

    def test_statement_local_mixed_hold_and_adoption(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        active = context.activate(token=promoted(context))
        assert active.store(_DATA) == _KEY
        reply = b"reply"
        reply_ref = sha256(reply).hexdigest()
        exact = active.journal_hold(refs=(_KEY,))
        mixed = active.journal_hold(refs=(_KEY, _KEY), supplied=(reply,))
        assert mixed.store.read_held(mixed.sealed, _KEY) == _DATA
        assert mixed.store.read_held(mixed.sealed, reply_ref) == reply
        assert mixed.sealed.attempt_id != exact.sealed.attempt_id
        fields = (PayloadAssociation("request_ref", _KEY, True), PayloadAssociation("response_ref", reply_ref, False))
        receipt = active.prepare(fields, operation_id="call", publication_id="pair", owner_table="calls", owner_key="two", hold=mixed)
        assert {m.attempt_id for m in receipt.receipt.obligations} == {mixed.sealed.attempt_id}
        with ledger_db.write_connection() as conn:
            receipt.publish_on(conn)
        with ledger_db.connection() as conn:
            assert receipt.matches_on(conn)
            assert len(conn.execute(select(payload_attempts_table.c.attempt_id)).all()) == 2
        with pytest.raises(PayloadLedgerError):
            active.prepare(fields, operation_id="call", publication_id="pair", owner_table="calls", owner_key="two", hold=exact)
        with pytest.raises(PayloadLedgerError):
            context.store.journal_hold(refs=(_KEY,))
        other = staged(ledger_db, tmp_path, run_id="other")
        independent = other.activate(token=promoted(other))
        with pytest.raises(PayloadLedgerError):
            independent.prepare(fields, operation_id="call", publication_id="pair", owner_table="calls", owner_key="two", hold=mixed)
        with pytest.raises(PayloadAuthorityError), patch.object(files, "verify_member", side_effect=AssertionError("cannot adopt on read")):
            independent.retrieve_bounded(_KEY, max_bytes=1)
        independent.adopt(_KEY)
        assert independent.retrieve_bounded(_KEY, max_bytes=1) is None
        assert independent.retrieve(_KEY) == _DATA

    def test_committed_context_requires_exact_header_and_remains_staged(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        context.store.store(_DATA)
        token = promoted(context, permit=_PERMIT)
        for permit in (None, replace(_PERMIT, permit_id="wrong")):
            with pytest.raises(PayloadLedgerError):
                RunPayloadContext.from_admission(ledger_db, admission=context.admission, associations=context.associations, permit=permit)
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(
                ledger_db, admission=context.admission, associations=(PayloadAssociation("other", _KEY, True),), permit=_PERMIT
            )
        restored = RunPayloadContext.from_admission(
            ledger_db, admission=context.admission, associations=context.associations, permit=_PERMIT
        )
        with pytest.raises(PayloadLedgerError):
            restored.store.retrieve(_KEY)
        assert restored.activate(token=token, prepared_permit=_PERMIT).retrieve(_KEY) == _DATA
        with pytest.raises(PayloadLedgerError):
            RunPayloadContext.from_admission(
                ledger_db, admission=replace(context.admission, request_id="other"), associations=context.associations, permit=_PERMIT
            )

    def test_pin_inheritance_preserves_roles_and_rechecks_release(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        source = staged(ledger_db, tmp_path)
        source.store.store_as(_DATA, field_name="input_ref", critical=True)
        source.store.store_as(_DATA, field_name="output_ref", critical=False)
        promoted(source)
        target = staged(ledger_db, tmp_path, run_id="target")
        (seal,) = source.admission.sealed
        (member,) = seal.members
        with ledger_db.write_connection() as conn:
            pin = issue_source_pin_on(
                conn,
                source.store.binding,
                source=source.store.authority.holder,
                members=(PinMember(_KEY, member.incarnation, seal.attempt_id),),
                pin_id="source-pin",
                owner_id=target.store.authority.reservation_id,
                duration=timedelta(minutes=1),
            )
        with patch.object(runtime, "require_source_pin_page_on", wraps=require_source_pin_page_on) as checks:
            copy = target.inherit(pin)
            # The pages of the pin are complete: here one page with its one member.
            assert [check.kwargs["page"] for check in checks.call_args_list] == [pin.members]
            assert copy.store.retrieve(_KEY) == _DATA
        assert copy is not target
        assert copy.store.retrieve(_KEY) == _DATA
        assert copy.admission.source_pin == pin
        assert copy.associations == source.associations
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(
                ledger_db, admission=copy.admission, associations=(PayloadAssociation("input_ref", _KEY, False),)
            )
        assert copy.inherit(pin).admission == copy.admission
        assert copy.admission.sealed[0].attempt_id != seal.attempt_id
        with pytest.raises(PayloadAuthorityError):
            target.store.retrieve(_KEY)
        local = copy.store.store(b"supplied")
        with ledger_db.write_connection() as conn:
            release_pin_on(conn, source.store.binding, pin)
        assert copy.store.retrieve(local) == b"supplied"
        with pytest.raises(PayloadLedgerError):
            copy.store.retrieve(_KEY)
        with pytest.raises(PayloadLedgerError):
            copy.inherit(pin)
        with pytest.raises(PayloadLedgerError):
            promoted(copy)

    def test_a_run_of_many_inputs_has_a_budget_for_each_page(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        contents = [f"input {number}".encode() for number in range(10)]
        budget, pause = 2.0, 0.9
        source = staged(ledger_db, tmp_path)
        for content in contents:
            source.store.store_as(content, field_name="input_ref", critical=True)
        promoted(source)
        target = staged(ledger_db, tmp_path, run_id="target")
        members = sorted(
            (PinMember(member.sha256, member.incarnation, seal.attempt_id) for seal in source.admission.sealed for member in seal.members),
            key=lambda member: member.sha256,
        )
        with ledger_db.write_connection() as conn:
            pin = issue_source_pin_on(
                conn,
                source.store.binding,
                source=source.store.authority.holder,
                members=tuple(members),
                pin_id="source-pin",
                owner_id=target.store.authority.reservation_id,
                duration=timedelta(minutes=5),
            )
        target = replace(target, store=replace(target.store, _policy=replace(target.store.policy, operation_seconds=budget)))
        acquire = LedgerStore.acquire_many
        pages: list[int] = []

        def slow(self: LedgerStore, *, adopt: tuple[str, ...], **request: Any) -> SealedAttempt:
            sleep(pause)
            pages.append(len(adopt))
            return acquire(self, adopt=adopt, **request)

        with patch.object(LedgerStore, "acquire_many", slow):
            copy = target.inherit(pin)
            # Each page here is slow for its budget, so the next one is half as large.
            assert pages == [4, 2, 1, 1, 1, 1]
            assert pause * len(pages) > budget
            assert [copy.store.retrieve(member.sha256) for member in members] == sorted(contents, key=lambda c: sha256(c).hexdigest())
            # The leader takes each of them again, and so does a publication of all of them by a new leader.
            active = copy.activate(token=promoted(copy))
            # In the order of the seals, which have random names.
            assert sorted(pages[6:]) == [1, 1, 1, 1, 2, 4]
            fresh = replace(active, _receipts=type(active._receipts)())
            assert len(fresh._prepare_seals({member.sha256 for member in members})) == 3
            assert pages[12:] == [4, 4, 2]

    def test_lost_ack_and_deadline_never_confer_permission(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = RunPayloadRequest.create(ledger_db, run_id=_RUN)
        with patch.object(RunPayloadRequest, "matches_on", return_value=False), pytest.raises(PayloadCommitUnknown):
            RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, request=request)
        stage = RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, request=request)
        with patch.object(RunPayloadPolicy, "deadline", return_value=0), patch.object(files, "verify_member") as verified:
            with pytest.raises(PayloadDeadlineError):
                stage.store.store(_DATA)
            verified.assert_not_called()
        assert stage.admission.sealed == () and stage.associations == ()
        assert stage.store.store(_DATA) == _KEY
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.stage(ledger_db, root=tmp_path / "payload", run_id=_RUN, request=request)
        # The stored payload was progress and moved the end past the one requested. The end alone stops nothing.
        with ledger_db.read_only_connection() as conn:
            end = conn.execute(select(payload_holders_table.c.expires_at)).scalar_one().replace(tzinfo=UTC)
        assert end > request.expires_at
        with patch("elspeth.core.payload_ledger.authority.read_landscape_decision_time", return_value=end):
            assert stage.store.retrieve(_KEY) == _DATA
            assert stage.store.store(_DATA) == _KEY
        stage.retire_staging()
        for use in (partial(stage.store.retrieve, _KEY), partial(stage.store.store, _DATA), partial(stage.store.store, b"more")):
            with pytest.raises(PayloadLedgerError, match="a purge gave up the stored content"):
                use()

    def test_caller_connection_and_hold_boundaries(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        store = context.activate(token=promoted(context))
        hold = store.journal_hold(refs=(), supplied=(_DATA,))
        with ledger_db.write_connection(), patch.object(files, "verify_member") as verify:
            held = store.prepare(
                (PayloadAssociation("response_ref", _KEY, True),),
                operation_id="pending",
                publication_id="held",
                owner_table="calls",
                owner_key="one",
                hold=hold,
            )
            verify.assert_not_called()
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'unrelated.db'}") as other, other.write_connection() as conn:
            with pytest.raises(PayloadAuthorityError):
                held.publish_on(conn)
            assert not held.matches_on(conn)
        with pytest.raises(LookupError, match="owner"), ledger_db.write_connection() as conn:
            held.publish_on(conn)
            raise LookupError("owner rolled back")
        with ledger_db.connection() as conn:
            assert not held.matches_on(conn)

    def test_failed_stage_retires_only_its_exact_generation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        failed = staged(ledger_db, tmp_path)
        failed.store.store(_DATA)
        with ledger_db.connection(), pytest.raises(NestedAcquisitionError):
            failed.retire_staging()
        failed.retire_staging()
        failed.retire_staging()
        with pytest.raises(PayloadLedgerError):
            failed.store.retrieve(_KEY)
        with pytest.raises(PayloadLedgerError):
            promoted(failed)
        successor = staged(ledger_db, tmp_path)
        assert successor.store.authority.holder.generation == failed.store.authority.holder.generation + 1
        assert successor.store.store(_DATA) == _KEY
        failed.retire_staging()
        active = successor.activate(token=promoted(successor))
        with pytest.raises(PayloadAuthorityError):
            successor.retire_staging()
        assert active.retrieve(_KEY) == _DATA

    def test_output_attempt_requires_own_open_operation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        with pytest.raises(PayloadAuthorityError):
            context.store.for_operation("operation")
        token = promoted(context)
        store = context.activate(token=token)
        owner = make_factory(ledger_db, payload_store=store)
        register_test_node(owner.data_flow, context.run_id, "source", node_type=NodeType.SOURCE, plugin_name="source")
        operation = owner.execution.begin_operation("source", "source_load", coordination_token=token)
        scoped = store.for_operation(operation.operation_id)
        foreign = staged(ledger_db, tmp_path, run_id="foreign")
        outsider = foreign.activate(token=promoted(foreign)).for_operation(operation.operation_id)
        with pytest.raises(PayloadAuthorityError), patch.object(files, "verify_member", side_effect=AssertionError("foreign operation")):
            outsider.store(_DATA)
        assert scoped.store(_DATA) == _KEY
        assert store.retrieve(_KEY) == _DATA
        owner.execution.complete_operation(operation.operation_id, "failed", coordination_token=token, duration_ms=0, error="abandoned")
        with ledger_db.connection() as conn:
            before = conn.execute(select(payload_attempts_table.c.attempt_id)).scalars().all()
        with patch.object(files, "verify_member", side_effect=AssertionError("closed operation")):
            with pytest.raises(PayloadAuthorityError):
                scoped.store(b"late output")
            with pytest.raises(PayloadAuthorityError):
                scoped.adopt(_KEY)
            with pytest.raises(PayloadAuthorityError):
                store.for_operation("missing").store(b"unknown operation")
        with ledger_db.connection() as conn:
            assert conn.execute(select(payload_attempts_table.c.attempt_id)).scalars().all() == before

    @pytest.mark.parametrize("record", ["refused reference", "refused manifest", "lost payload"])
    def test_a_run_at_work_waits_to_record_a_refusal_or_a_loss(self, ledger_db: LandscapeDB, tmp_path: Path, record: str) -> None:
        """The three steps of the ledger that record a finding wait for a held lock like the steps that store a payload."""
        context = staged(ledger_db, tmp_path)
        limits = replace(runtime._policy(ledger_db, None).limits, lock_timeout_ms=80, statement_timeout_ms=300)
        ledger = replace(context.activate(token=promoted(context))._ledger, limits=limits)
        sealed = ledger.acquire(_DATA, deadline=monotonic() + 20)
        rejection = DependencyRejection("reader", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
        owner = {"owner_table": "tokens", "owner_key": "token", "envelope_sha256": _ABSENT}
        read_held = files.read_held
        kinds = payload_audit_events_table.c.event_kind
        with ledger_db.connection() as conn:
            before = conn.scalars(select(kinds)).all()
        with ExitStack() as stack, ThreadPoolExecutor(1) as pool, RunLockWaits(ledger_db.engine, run_id="a-run", stop=None).at_work():
            release = Event()

            def hold() -> None:
                stack.enter_context(hold_database(ledger_db, release))
                pool.submit(lambda: (sleep(1.5), release.set()))

            def lose(*args: Any, **kwargs: Any) -> Any:
                (ledger.binding.root / _KEY[:2] / _KEY).unlink()
                hold()
                return read_held(*args, **kwargs)

            if record == "lost payload":
                with patch.object(files, "read_held", side_effect=lose), pytest.raises(files.MissingPayloadError):
                    ledger.read_held(sealed, _KEY)
            elif record == "refused manifest":
                hold()
                record_rejection(ledger, DependencyManifest(rejections=(rejection,)), **owner)
            else:
                hold()
                record_refused_references(ledger, row_id="row", unreadable={_ABSENT: (rejection,)}, **owner)
            assert release.is_set()
        with ledger_db.connection() as conn:
            assert len(conn.scalars(select(kinds)).all()) == len(before) + 1

    def test_graph_plan_bound_to_activated_and_resumed_stores(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        token = promoted(context)
        plan = PayloadDependencyPlan.from_graph(ExecutionGraph())
        active = context.activate(token=token, dependencies=plan)
        assert context.store.dependencies is None
        assert active.dependencies is plan
        assert active.for_operation("example").dependencies is plan
        resumed = RunPayloadStore.resume(ledger_db, binding=active.binding, token=token, dependencies=plan)
        assert resumed.dependencies is plan

    def test_inherited_role_proof_survives_source_release_and_mark(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        lifecycle = make_factory(ledger_db).run_lifecycle
        source = staged(ledger_db, tmp_path, run_id="origin")
        source.store.store_as(_DATA, field_name="source-input", critical=True)
        lifecycle.begin_run(
            {},
            "v1",
            run_id=source.run_id,
            payload_admission=source.admission,
            payload_associations=source.associations,
            openrouter_catalog_sha256="e" * 64,
            openrouter_catalog_source="bundled",
        )
        lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=leader_token_for(ledger_db, source.run_id))
        target = staged(ledger_db, tmp_path, run_id="copy")
        pin = prepare_source_pin(ledger_db, admission=target.admission, source_run_id=source.run_id, mode=RunMode.REPLAY)
        assert pin is not None
        inherited = target.inherit(pin)
        inherited.store.store_as(_DATA, field_name="local-only", critical=True)
        inherited.store.require_inherited(_KEY, source_run_id="origin", field_name="source-input")
        with pytest.raises(PayloadAuthorityError):
            inherited.store.require_inherited(_KEY, source_run_id="origin", field_name="local-only")
        with pytest.raises(PayloadAuthorityError):
            inherited.store.require_inherited(_KEY, source_run_id="foreign", field_name="source-input")
        lifecycle.begin_run(
            {},
            "v1",
            run_id=target.run_id,
            run_mode=RunMode.REPLAY,
            replay_from_run_id="origin",
            payload_admission=inherited.admission,
            payload_associations=inherited.associations,
            openrouter_catalog_sha256="e" * 64,
            openrouter_catalog_source="bundled",
        )
        token = leader_token_for(ledger_db, target.run_id)
        active = inherited.activate(token=token)
        release_source_pin(ledger_db, admission=inherited.admission, pin=pin)
        with ledger_db.write_connection() as conn:
            conn.execute(
                runs_table.update().where(runs_table.c.run_id == "origin").values(payloads_purged_at=read_landscape_decision_time(conn))
            )
        resumed = RunPayloadStore.resume(ledger_db, binding=active.binding, token=token)
        for store in (active, resumed):
            with pytest.raises(PayloadAuthorityError):
                store.require_inherited(_KEY, source_run_id="origin", field_name="local-only")
            with pytest.raises(PayloadAuthorityError):
                store.require_inherited(_KEY, source_run_id="foreign", field_name="source-input")
            with pytest.raises(PayloadAuthorityError):
                store.require_inherited(_ABSENT, source_run_id="origin", field_name="source-input")
            store.require_inherited(_KEY, source_run_id="origin", field_name="source-input")
            assert store.retrieve(_KEY) == _DATA

    def test_current_member_hold_reuses_exact_attempt_across_reads(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        token = promoted(context)
        original = context.activate(token=token)
        writer = original.journal_hold(refs=(), supplied=(_DATA, b"reply"))
        member = next(m for m in writer.sealed.members if m.sha256 == _KEY)
        active = RunPayloadStore.resume(ledger_db, binding=original.binding, token=token)
        with ledger_db.connection(), pytest.raises(NestedAcquisitionError):
            active.require_current(_KEY, incarnation=member.incarnation)
        with pytest.raises(PayloadAuthorityError):
            context.store.require_current(_KEY, incarnation=member.incarnation)
        # Each member's bytes are verified once, by whichever acquisition path takes it, and never on the second pass.
        with (
            patch.object(files, "verify_member", wraps=files.verify_member) as verify,
            patch.object(inline, "_existing", wraps=inline._existing) as existing,
        ):
            for _ in range(2):
                for item in writer.sealed.members:
                    active.require_current(item.sha256, incarnation=item.incarnation)
            assert verify.call_count + existing.call_count == 2
            with pytest.raises(PayloadAuthorityError):
                active.require_current(_KEY, incarnation=member.incarnation + 1)
        assert active.retrieve(_KEY) == _DATA


class TestSQLiteRuntime(RuntimeCases):
    pass
