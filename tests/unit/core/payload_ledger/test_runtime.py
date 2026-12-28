"""Run-bound payload ports, from staging through fenced publication."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import sleep
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from elspeth.contracts.enums import NodeType, RunMode
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadAuthorityError, PayloadLedgerError, PayloadUnregisteredError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import (
    EphemeralPayloadStore,
    IntegrityError,
    PayloadNotFoundError,
    PayloadStore,
)
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.held_locks import RunLockWaits
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import payload_refusals_table as refusals
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError, PayloadDeadlineError
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.payload_ledger.rejections import record_refused_references
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadRequest, RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import make_factory, register_test_node
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _PERMIT, _RUN, WEB_POLICY, active_run_payload, finish_run, promoted, staged
from tests.helpers.payload_waits import hold_database

_DATA = b"runtime payload"
_KEY = sha256(_DATA).hexdigest()
_ABSENT = sha256(b"absent").hexdigest()


def test_filesystem_store_has_no_deletion_port(tmp_path: Path) -> None:
    assert "delete" not in vars(PayloadStore)
    assert "delete" not in dir(FilesystemPayloadStore)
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

    def test_explicit_empty_admission_and_identity(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path)
        assert context.admission.inputs == ()
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(ledger_db, admission=context.admission)
        token = promoted(context)
        active = context.activate(token=token)
        assert active.binding == context.store.binding
        with pytest.raises(PayloadAdmissionError):
            RunPayloadStore.resume(ledger_db, binding=active.binding, token=token, expected=replace(context.admission, request_id="wrong"))
        with pytest.raises(PayloadLedgerError):
            RunPayloadStore.resume(ledger_db, binding=replace(active.binding, root_id="f" * 32), token=token)

    def test_exact_request_and_supplied_handoff(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        request = RunPayloadRequest(_RUN, "worker", "request")
        root = tmp_path / "payload"
        stage = RunPayloadContext.stage(ledger_db, root=root, run_id=_RUN, request=request)
        retry = RunPayloadContext.stage(ledger_db, root=root, run_id=_RUN, request=request)
        assert retry.admission == stage.admission
        with pytest.raises(PayloadAuthorityError):
            RunPayloadContext.stage(ledger_db, root=root, run_id="other", request=request)
        store = stage.store
        assert store.db is ledger_db and store.run_id == _RUN and store.authority == stage.admission.staging
        assert store.binding == stage.admission.binding and "delete" not in dir(store)
        assert store.store_as(_DATA, field_name="input", critical=True) == _KEY
        assert store.store_as(_DATA, field_name="copy", critical=False) == _KEY
        assert store.store_as(_DATA, field_name="input", critical=True) == _KEY
        assert stage.admission.inputs == (PayloadAssociation("copy", _KEY, False), PayloadAssociation("input", _KEY, True))
        assert not retry.store.exists(_KEY)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(uses.c.digest)) is None
        token = promoted(stage)
        with pytest.raises(PayloadAdmissionError):
            retry.activate(token=token)
        restored = RunPayloadContext.from_admission(ledger_db, admission=stage.admission)
        assert restored.admission == stage.admission
        assert restored.activate(token=token).retrieve(_KEY) == _DATA

    def test_verified_reads_enforce_cap_and_absence(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store = staged(ledger_db, tmp_path).store
        assert not store.exists(_ABSENT)
        with pytest.raises(PayloadNotFoundError):
            store.retrieve_bounded(_ABSENT, max_bytes=1)
        assert store.store(_DATA) == _KEY
        assert store.exists(_KEY) and store.retrieve(_KEY) == _DATA
        assert store.retrieve_bounded(_KEY, max_bytes=len(_DATA)) == _DATA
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
        assert prepared.run_id == stage.run_id and prepared.binding == stage.store.binding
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
        resumed = RunPayloadStore.resume(ledger_db, binding=stage.admission.binding, token=token, policy=stage.store.policy)
        assert resumed.authority == current.authority
        assert resumed.store(b"resumed") == sha256(b"resumed").hexdigest()

    def test_same_engine_gate_before_cache_or_checkout(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        stage.store.store(_DATA)
        with ledger_db.read_only_connection(), patch.object(files, "read") as read, patch.object(files, "install") as verify:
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

    def test_web_supply_and_borrow_are_independent(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        owner = active_run_payload(ledger_db, root, "owner", policy=WEB_POLICY)
        assert owner.store(_DATA) == _KEY
        other = replace(WEB_POLICY, read_user_id="other")
        borrower = active_run_payload(ledger_db, root, "borrower", policy=replace(other, read_content_hashes=frozenset({_KEY})))
        assert PluginPayloadStore(borrower).retrieve(_KEY) == _DATA
        token = borrower.authority.token
        assert token is not None
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(uses).where(uses.c.owner_id == "borrower")).one() == (
                "parent",
                "RUN",
                "borrower",
                "CONTENT",
                "",
                _KEY,
            )
        cold = RunPayloadStore.resume(ledger_db, binding=borrower.binding, token=token, policy=other)
        with patch.object(files, "read", side_effect=AssertionError("denied before I/O")), pytest.raises(PayloadNotFoundError):
            PluginPayloadStore(cold).retrieve(_KEY)
        assert cold.store(_DATA) == _KEY
        assert PluginPayloadStore(borrower).retrieve(_KEY) == _DATA
        assert RunPayloadStore.resume(ledger_db, binding=borrower.binding, token=token, policy=other).retrieve(_KEY) == _DATA
        for policy in (WEB_POLICY, replace(other, read_auth_provider_type="oidc"), RunPayloadPolicy()):
            with pytest.raises(PayloadAdmissionError):
                RunPayloadStore.resume(ledger_db, binding=borrower.binding, token=token, policy=policy)
        with ledger_db.read_only_connection() as conn:
            assert set(conn.execute(select(uses.c.owner_id, uses.c.purpose, uses.c.site, uses.c.digest))) == {
                (run, role, "", _KEY) for run in ("owner", "borrower") for role in ("SUPPLIED", "CONTENT")
            }

    def test_batched_cold_lookup_and_scoped_cache(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        root = tmp_path / "payload"
        supplier = active_run_payload(ledger_db, root, "supplier", policy=WEB_POLICY)
        keys = {supplier.store(bytes([i])) for i in range(5)}
        reader = active_run_payload(ledger_db, root, "reader", policy=WEB_POLICY)
        observed = []

        def count(conn, cursor, sql, params, context, many):
            if "payload_uses" in sql and "run_attributions" in sql:
                observed.append(sql)

        event.listen(ledger_db.engine, "before_cursor_execute", count)
        try:
            for _ in range(5):
                assert reader.disallowed_user_digests(keys) == frozenset()
            assert len(observed) == 1
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", count)
        for run, policy in (
            ("other", replace(WEB_POLICY, read_user_id="other")),
            ("provider", replace(WEB_POLICY, read_auth_provider_type="oidc")),
        ):
            assert active_run_payload(ledger_db, root, run, policy=policy).disallowed_user_digests(keys) == keys

    def test_verified_supply_is_private_until_orderly_settlement(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, policy=WEB_POLICY)
        token = promoted(context)
        store = context.activate(token=token)
        facts = store.verify({_KEY}, content={_KEY: _DATA})
        assert tuple(facts) == (("parent", "RUN", _RUN, "SUPPLIED", "", _KEY),)
        cold = context.activate(token=token)
        for worker in (store, cold):
            with pytest.raises(PayloadNotFoundError):
                PluginPayloadStore(worker).retrieve(_KEY)
            with pytest.raises(PayloadUnregisteredError):
                worker.verify({_KEY})
        assert store.settle_staged() == (1, 0)
        assert store.settle_staged() == (0, 0)
        assert PluginPayloadStore(cold).retrieve(_KEY) == _DATA
        with ledger_db.read_only_connection() as conn:
            assert set(conn.execute(select(uses))) == {("parent", "RUN", _RUN, purpose, "", _KEY) for purpose in ("CONTENT", "SUPPLIED")}

    def test_inherited_content_does_not_transfer_supply(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        source = staged(ledger_db, tmp_path, policy=WEB_POLICY)
        source.store.store(_DATA)
        active = source.activate(token=promoted(source))
        assert active.store(_DATA) == _KEY
        finish_run(active)
        child = staged(ledger_db, tmp_path, run_id="child", source_run_id=_RUN, policy=WEB_POLICY)
        token = promoted(child, mode=RunMode.REPLAY)
        assert child.activate(token=token).retrieve(_KEY) == _DATA
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(uses).where(uses.c.owner_id == "child")).one() == ("parent", "RUN", "child", "CONTENT", "", _KEY)

    def test_deadline_never_confers_permission(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        stage = staged(ledger_db, tmp_path)
        with patch.object(RunPayloadPolicy, "deadline", return_value=0), patch.object(files, "install") as install:
            with pytest.raises(PayloadDeadlineError):
                stage.store.store(_DATA)
            install.assert_not_called()
        assert stage.admission.inputs == ()
        assert stage.store.store(_DATA) == _KEY

    def test_committed_context_requires_exact_header_and_remains_staged(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        context = staged(ledger_db, tmp_path, permit=_PERMIT)
        context.store.store(_DATA)
        token = promoted(context, permit=_PERMIT)
        for permit in (None, replace(_PERMIT, permit_id="wrong")):
            with pytest.raises(PayloadLedgerError):
                RunPayloadContext.from_admission(ledger_db, admission=context.admission, policy=context.store.policy, permit=permit)
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(
                ledger_db,
                admission=replace(context.admission, inputs=(PayloadAssociation("other", _KEY, True),)),
                policy=context.store.policy,
                permit=_PERMIT,
            )
        restored = RunPayloadContext.from_admission(ledger_db, admission=context.admission, policy=context.store.policy, permit=_PERMIT)
        with pytest.raises(PayloadLedgerError):
            restored.store.retrieve(_KEY)
        assert restored.activate(token=token, prepared_permit=_PERMIT).retrieve(_KEY) == _DATA
        with pytest.raises(PayloadLedgerError):
            RunPayloadContext.from_admission(
                ledger_db, admission=replace(context.admission, request_id="other"), policy=context.store.policy, permit=_PERMIT
            )

    def test_output_registration_requires_own_open_operation(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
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
        with pytest.raises(PayloadAuthorityError), patch.object(files, "install", side_effect=AssertionError("foreign operation")):
            outsider.store(_DATA)
        assert scoped.store(_DATA) == _KEY
        assert store.retrieve(_KEY) == _DATA
        owner.execution.complete_operation(operation.operation_id, "failed", coordination_token=token, duration_ms=0, error="abandoned")
        with ledger_db.connection() as conn:
            before = conn.execute(select(uses.c.digest)).scalars().all()
        with patch.object(files, "install", side_effect=AssertionError("closed operation")):
            with pytest.raises(PayloadAuthorityError):
                scoped.store(b"late output")
            with pytest.raises(PayloadAuthorityError):
                scoped.retrieve(_KEY)
            with pytest.raises(PayloadAuthorityError):
                store.for_operation("missing").store(b"unknown operation")
        with ledger_db.connection() as conn:
            assert conn.execute(select(uses.c.digest)).scalars().all() == before

    def test_active_worker_waits_to_record_a_refusal(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        limits = replace(RunPayloadPolicy().limits, lock_timeout_ms=80, statement_timeout_ms=300)
        store = active_run_payload(ledger_db, tmp_path / "payload", _RUN, policy=RunPayloadPolicy(limits=limits))
        rejection = DependencyRejection("reader", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
        release = Event()
        with (
            hold_database(ledger_db, release),
            ThreadPoolExecutor(1) as pool,
            RunLockWaits(ledger_db.engine, run_id=_RUN, stop=None).at_work(),
        ):

            def release_later() -> None:
                sleep(1.5)
                release.set()

            pool.submit(release_later)
            record_refused_references(
                store._ledger,
                row_id="row",
                unreadable={_ABSENT: (rejection,)},
                owner_table="tokens",
                owner_key="token",
                envelope_sha256=_ABSENT,
            )
            assert release.is_set()
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(refusals.c.row_id, refusals.c.digest)).one() == ("row", _ABSENT)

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


class TestSQLiteRuntime(RuntimeCases):
    pass
