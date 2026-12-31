"""Replay copies each parent digest once in the child header transaction."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import inheritance
from elspeth.core.payload_ledger.admission import matches_admission_on
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from tests.fixtures.landscape import leader_token_for, make_factory
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import WEB_POLICY, completed_source, finish_run, promoted, staged
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_writes import owner_uses


def _assert_child(context: RunPayloadContext, keys: set[str]) -> None:
    admission = context.admission
    db = context.db
    assert owner_uses(db, "RUN", context.run_id) == {(admission.binding.namespace, "RUN", context.run_id, "CONTENT", "", k) for k in keys}
    with db.read_only_connection() as conn:
        assert matches_admission_on(conn, run_id=context.run_id, admission=admission, permit=None)
        assert (
            conn.execute(select(runs.c.replay_from_run_id).where(runs.c.run_id == context.run_id)).scalar_one() == admission.source_run_id
        )


class InheritanceCases:
    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    def test_inherits_distinct_content_including_ancestor_without_supply(
        self, ledger_db: LandscapeDB, tmp_path: Path, mode: RunMode
    ) -> None:
        origin = staged(ledger_db, tmp_path, run_id="origin", policy=WEB_POLICY)
        bodies = [f"input-{i}".encode() for i in range(5)]
        keys = {sha256(body).hexdigest() for body in bodies}
        for i, body in enumerate(bodies):
            origin.store.store_as(body, field_name="source_only", critical=i == 0)
        origin.store.store_as(bodies[-1], field_name="auxiliary", critical=True)
        active = origin.activate(token=promoted(origin))
        active.store(bodies[1])
        finish_run(active)
        assert owner_uses(ledger_db, "RUN", "origin") == {
            (active.binding.namespace, "RUN", "origin", purpose, "", key) for key in keys for purpose in ("CONTENT", "SUPPLIED")
        }
        middle = staged(ledger_db, tmp_path, run_id="middle", source_run_id="origin")
        token = promoted(middle, mode=mode)
        _assert_child(middle, keys)
        store = middle.activate(token=token)
        store.store(b"additional")
        finish_run(store)
        keys.add(sha256(b"additional").hexdigest())
        child = staged(ledger_db, tmp_path, run_id="copy", source_run_id="middle")
        assert child.admission.inputs == ()
        token = promoted(child, mode=mode)
        _assert_child(child, keys)
        reader = child.activate(token=token)
        assert {reader.retrieve(k) for k in keys} == {*bodies, b"additional"}

    def test_advisory_check_is_read_only_and_rechecked(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        completed_source(ledger_db, tmp_path, payloads=1)
        target = staged(ledger_db, tmp_path, source_run_id="origin")
        binding = target.store.binding
        inheritance.check_source_payloads(ledger_db, binding=binding, source_run_id="origin")
        with pytest.raises(PayloadLedgerError):
            inheritance.check_source_payloads(ledger_db, binding=replace(binding, root_id="f" * 32), source_run_id="origin")
        with ledger_db.write_connection() as conn:
            assert conn.execute(select(runs.c.run_id)).scalars().all() == ["origin"]
            assert conn.execute(runs.update().where(runs.c.run_id == "origin").values(status=RunStatus.FAILED)).rowcount == 1
        with pytest.raises(PayloadAdmissionError):
            promoted(target, mode=RunMode.VERIFY)
        assert not owner_uses(ledger_db, "RUN", target.run_id)

    def test_empty_source_still_requires_exact_header(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        source = staged(ledger_db, tmp_path, run_id="origin")
        finish_run(source.activate(token=promoted(source)), status=RunStatus.EMPTY)
        child = staged(ledger_db, tmp_path, source_run_id="origin")
        token = promoted(child, mode=RunMode.REPLAY)
        _assert_child(child, set())
        assert child.activate(token=token).source_run_id == "origin"
        changed = replace(child.admission, request_id="other")
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(ledger_db, admission=changed)

    @pytest.mark.parametrize("state", ["missing", "audit", "moving", "failed", "self", "live"])
    def test_ineligible_source_rolls_back_child(self, ledger_db: LandscapeDB, tmp_path: Path, state: str) -> None:
        if state == "audit":
            factory = make_factory(ledger_db)
            factory.run_lifecycle.begin_run(
                {},
                "v1",
                run_id="origin",
                payload_admission=AuditOnlyAdmission(),
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            factory.run_lifecycle.finalize_run(RunStatus.EMPTY, coordination_token=leader_token_for(ledger_db, "origin"))
        elif state != "missing":
            origin = staged(ledger_db, tmp_path, run_id="origin")
            writer = origin.activate(token=promoted(origin))
            if state != "moving":
                finish_run(writer, status=RunStatus.FAILED if state == "failed" else RunStatus.COMPLETED)
        target = staged(ledger_db, tmp_path, run_id="copy", source_run_id="origin")
        if state == "self":
            with pytest.raises(PayloadAdmissionError, match="itself"):
                replace(target.admission, source_run_id="copy")
        else:
            with pytest.raises(AuditIntegrityError if state == "live" else PayloadAdmissionError):
                promoted(target, mode=RunMode.LIVE if state == "live" else RunMode.REPLAY)
        assert not owner_uses(ledger_db, "RUN", "copy")
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(runs.c.run_id).where(runs.c.run_id == "copy")) is None

    def test_lost_reply_requires_exact_retry(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        completed_source(ledger_db, tmp_path, payloads=2)
        completed_source(ledger_db, tmp_path, payloads=2, run_id="equal")
        target = staged(ledger_db, tmp_path, source_run_id="origin")
        lost = []

        def lose_reply() -> None:
            lost.append(True)
            raise DBAPIError(None, None, ConnectionResetError(), connection_invalidated=True)

        with at_owner_commit(ledger_db, lose_reply, after=True):
            first = promoted(target, mode=RunMode.VERIFY)
        assert lost == [True]
        assert promoted(target, mode=RunMode.VERIFY) == first
        with pytest.raises(PayloadAdmissionError):
            RunPayloadContext.from_admission(ledger_db, admission=replace(target.admission, source_run_id="equal"))
        with pytest.raises(AuditIntegrityError):
            promoted(target, mode=RunMode.REPLAY)
        _assert_child(target, {sha256(f"source payload {i}".encode()).hexdigest() for i in range(2)})

    def test_ephemeral_source_requires_completed_audit_only_header(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        completed_source(ledger_db, tmp_path, payloads=0, run_id="durable")
        factory = make_factory(ledger_db)
        factory.run_lifecycle.begin_run(
            {},
            "v1",
            run_id="origin",
            payload_admission=AuditOnlyAdmission(),
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        for source in ("origin", "durable", "absent"):
            with pytest.raises(PayloadLedgerError):
                inheritance.check_ephemeral_source(ledger_db, source_run_id=source)
        factory.run_lifecycle.finalize_run(RunStatus.EMPTY, coordination_token=leader_token_for(ledger_db, "origin"))
        inheritance.check_ephemeral_source(ledger_db, source_run_id="origin")


class TestSourceInheritance(InheritanceCases):
    """File-backed SQLite."""
