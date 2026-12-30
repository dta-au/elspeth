"""Fail-closed gate for Landscape database-clock authority.

Task 6 moves every lease, expiry, takeover, checkpoint, and stale-owner
decision into the Landscape database's clock domain.  This test intentionally
starts RED.  Its scanner is self-tested against common indirection tricks so a
process clock cannot be hidden behind an alias, wrapper, ``getattr``, injected
callable, or ``**kwargs`` forwarding.

Audit timestamps may remain forensic facts.  They may not be compared with an
authority deadline or forwarded as the time used by an authority decision.
Sessions and Landscape clocks are deliberately separate domains; neither
database's timestamp may cross the adapter boundary into the other.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fixtures.landscape import leader_coordination_token
from tests.helpers.database_clock_authority import (
    _CLOCK_BOUNDARY_DIGEST,
    _COORDINATION_SOURCE,
    _DEADLINE_KEY_RECIPES,
    _DECISION_CLOCK_CONTROL,
    _DECISION_CLOCK_MODULE,
    _EXPORT_STATUS_RECIPE,
    _FOLLOWER_ADMISSION_RECIPE,
    _LEADER_REGISTRATION_RECIPE,
    _LEADER_RENEWAL_RECIPE,
    _REQUIRED_AUTHORITY_PUBLIC_SURFACE,
    _REVIEWED_CLOCK_BOUNDARY_IDENTITIES,
    _ROOT,
    _WORKER_HEARTBEAT_RECIPE,
    _WORKER_INSERT_RECIPE,
    _clock_boundary_inventory,
    _clock_captured_alias_is_mutated,
    _connection_context_identities,
    _decision_clock_source_is_owned,
    _discover_authority_boundaries,
    _export_renewal_sources_are_proven,
    _first_fence_contract_violations,
    _follower_admission_contract_violations,
    _format_violations,
    _function,
    _function_records,
    _leader_deadline_sources_are_proven,
    _leader_registration_contract_violations,
    _missing_required_boundaries,
    _reviewed_call_created_at_transfers,
    _reviewed_dispatch_transfers,
    _scan_production,
    _scan_source,
    _scan_sources,
    _sessions_import_violations,
    _terminal_name,
    _worker_heartbeat_contract_violations,
    _worker_registration_contract_violations,
    _worker_registration_sources_are_proven,
)
from tests.helpers.tree_gate import iter_gate_files

_GOOD_FENCE_SOURCE = """
def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):
    result = conn.execute(
        update(run_coordination_table)
        .where(
            run_coordination_table.c.run_id == token.run_id,
            run_coordination_table.c.leader_worker_id == token.worker_id,
            run_coordination_table.c.leader_epoch == token.leader_epoch,
        )
        .values(
            leader_heartbeat_expires_at=func.current_timestamp() + window_seconds,
            updated_at=func.current_timestamp(),
        )
    )
    if result.rowcount != 1:
        raise RunLeadershipLostError()

def fenced_leader_transaction(engine, *, token, window_seconds, verb):
    with begin_write(engine) as conn:
        verify_and_extend_leader_fence(conn, token=token, window_seconds=window_seconds, verb=verb)
        yield conn
"""


def test_first_fence_shape_accepts_exact_positive_control() -> None:
    assert _first_fence_contract_violations(_GOOD_FENCE_SOURCE) == ()


def _split_fence_source() -> str:
    """A full-token admission CAS followed by separately sampled issuance."""
    source = _GOOD_FENCE_SOURCE.replace(
        "leader_heartbeat_expires_at=func.current_timestamp() + window_seconds,\n            updated_at=func.current_timestamp(),",
        "leader_epoch=run_coordination_table.c.leader_epoch,",
    ).replace(
        "        raise RunLeadershipLostError()\n",
        "        raise RunLeadershipLostError(run_id=token.run_id, worker_id=token.worker_id, leader_epoch=token.leader_epoch, verb=verb)\n"
        "    _renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)\n",
    )
    source = source.replace(
        "        yield conn\n",
        "        yield conn\n"
        "        if has_issued_deadline(conn, key=_leader_deadline_key(token)):\n"
        "            _renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)\n",
    )
    imports = """
from datetime import UTC, timedelta
from sqlalchemy import and_, case, select, update
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.core.landscape.database import begin_write
from elspeth.contracts.errors import JoinRefusedError
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import run_coordination_table, run_workers_table, runs_table
from elspeth.core.landscape.lease_deadlines import DeadlineKey, DeadlineKind, has_issued_deadline, record_issued_deadline
"""
    finalizer = "class RunCoordinationRepository:\n    @staticmethod\n" + "\n".join(
        "    " + line for line in _LEADER_REGISTRATION_RECIPE.strip().splitlines()
    )
    finalizer += "\n\n    @staticmethod\n" + "\n".join("    " + line for line in _FOLLOWER_ADMISSION_RECIPE.strip().splitlines())
    return imports + source + _EXPORT_STATUS_RECIPE + _LEADER_RENEWAL_RECIPE + _DEADLINE_KEY_RECIPES + "\n" + finalizer + "\n"


def test_split_first_fence_accepts_identity_cas_before_fresh_issuance() -> None:
    assert _first_fence_contract_violations(_split_fence_source()) == ()


def test_leader_transaction_preserves_the_first_cas_and_precommit_renewal() -> None:
    source = (_ROOT / _COORDINATION_SOURCE).read_text(encoding="utf-8")
    assert _first_fence_contract_violations(source) == ()
    for before, after in (
        ("from elspeth.core.landscape.database import (", "from foreign import ("),
        ("if not isinstance(token, CoordinationToken):", "if isinstance(token, CoordinationToken):"),
        ("with begin_write(engine) as conn:", "with begin_write(other) as conn:"),
        ("with begin_write(engine) as conn:", "with other(engine) as conn:"),
        ("            verify_and_extend_leader_fence(conn, token=token", "            verify_and_extend_leader_fence(other, token=token"),
        (
            "            verify_and_extend_leader_fence(conn,",
            "            conn.execute(stmt)\n            verify_and_extend_leader_fence(conn,",
        ),
        ("yield conn\n            if has_issued_deadline", "yield other\n            if has_issued_deadline"),
        ("                _renew_leader_deadline_on(conn, token=token", "                _renew_leader_deadline_on(other, token=token"),
        ("                _renew_leader_deadline_on(conn, token=token, window_seconds=window_seconds, verb=verb)", "                pass"),
        ("open_fenced_proofs(conn)[_leader_deadline_key(token)] = True", "open_fenced_proofs(conn)[_leader_deadline_key(other)] = True"),
        ("from elspeth.core.landscape.fenced_proofs import", "from foreign import"),
        ("if has_issued_deadline(conn, key=_leader_deadline_key(token)):", "if True:"),
        ('event_type="fence_refusal",\n            worker_id=token.worker_id', 'event_type="fence_refusal",\n            worker_id=other'),
        ('context={"verb": verb},\n        )\n        raise', "context={},\n        )\n        raise"),
    ):
        assert source.count(before) == 1, before
        assert _first_fence_contract_violations(source.replace(before, after)), before


def test_clock_captured_alias_distinguishes_an_unrelated_local_from_a_mutation() -> None:
    source = "def select_member():\n    seat, worker = seats.c, workers.c\n"
    same_spelling = "def acquire():\n    seat = read()\n"
    assert not _clock_captured_alias_is_mutated(ast.parse(source + same_spelling), {"workers"})
    for changed in (
        "    seat = read()",
        "    def mutate():\n        nonlocal seat\n        seat = read()",
        "    def mutate():\n        seat.expiry = other",
        "    def mutate():\n        setattr(seat, 'expiry', other)",
    ):
        assert _clock_captured_alias_is_mutated(ast.parse(source + changed), {"workers"}), changed
    assert _clock_captured_alias_is_mutated(ast.parse("seat = workers.c\n" + same_spelling), {"workers"})


def test_export_clock_requires_locked_deadline_pair_and_fresh_confirmation() -> None:
    sources = {path: (_ROOT / path).read_text(encoding="utf-8") for path in (_DECISION_CLOCK_MODULE, _COORDINATION_SOURCE)}
    assert _export_renewal_sources_are_proven(sources)
    assert not _scan_sources(sources)
    source = sources[_COORDINATION_SOURCE]
    for before, after in (
        ("_live_export(token, now),", "_live_export(token, expires),"),
        ("_live_export(token, read_landscape_decision_time(conn))", "_live_export(token, expires)"),
        ("_export_worker(token)).with_for_update()", "_export_worker(token))"),
        ("leader_heartbeat_expires_at == expires,", "leader_heartbeat_expires_at > expires,"),
        # Acquisition also confirms the export seat. Mutate renewal alone.
        (
            "_confirmed_seat(conn, token, expires, export=True)\n\n        seat, worker =",
            "_confirmed_seat(conn, token, expires, export=False)\n\n        seat, worker =",
        ),
        ("confirm=confirm, reserved=reserved", "confirm=confirm, reserved=other"),
        ("from elspeth.core.payload_ledger.durability import", "from foreign import"),
    ):
        assert source.count(before) == 1, before
        assert not _export_renewal_sources_are_proven(sources | {_COORDINATION_SOURCE: source.replace(before, after)}), before
    extra = "from elspeth.core.landscape.run_coordination_repository import _live_export as live\n"
    assert not _export_renewal_sources_are_proven(sources | {"src/elspeth/other.py": extra})


def test_split_first_fence_preserves_the_export_deadline_and_registers_the_returned_value() -> None:
    source = (_ROOT / "src/elspeth/core/landscape/run_coordination_repository.py").read_text(encoding="utf-8")
    assert not _first_fence_contract_violations(source)
    control = _split_fence_source()
    for before, after in (
        ('worker.entry_point == "export"', "True"),
        ("worker.run_id == token.run_id", "worker.run_id == other.run_id"),
        ("worker.worker_id == token.worker_id", "worker.worker_id == other.worker_id"),
        ("leader_heartbeat_expires_at > now", "leader_heartbeat_expires_at >= now"),
        ("worker.heartbeat_expires_at == run_coordination_table.c.leader_heartbeat_expires_at", "True"),
        ('worker.status == "active"', 'worker.status == "departed"'),
        ('worker.role == "leader"', 'worker.role == "follower"'),
        ("run.run_id == worker.run_id", "run.run_id == token.worker_id"),
        ("run.status.in_(_EXPORT_SEAT_RUN_STATUSES)", "True"),
        ("RunStatus.FAILED.value", "RunStatus.RUNNING.value"),
        ("ordinary | _live_export(token, database_now)", "ordinary | True"),
        ("ordinary | _live_export(token, database_now)", "~export | _live_export(token, database_now)"),
        ('member.where(worker.entry_point != "export")', 'member.where(worker.entry_point == "export")'),
        ("~member.where(worker.entry_point.is_not(None)).exists()", "~member.exists()"),
        ("if conn.scalar(inconsistent) is not None:", "if False:"),
        ("case((export, seat.leader_heartbeat_expires_at), else_=expires)", "expires"),
        ("case((export, seat.updated_at), else_=database_now)", "database_now"),
        (".returning(seat.leader_heartbeat_expires_at)", ".returning(seat.updated_at)"),
        (".scalar_one_or_none()", ".scalar()"),
        ("if renewed is None:", "if False:"),
        ("expires_at=_utc(renewed)", "expires_at=expires"),
        ("return value.replace(tzinfo=UTC)", "return datetime.now(UTC)"),
        ("from sqlalchemy import and_, case,", "from foreign import and_, case,"),
    ):
        assert before in control, before
        assert _first_fence_contract_violations(control.replace(before, after, 1)), before


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("leader_epoch=run_coordination_table.c.leader_epoch,", "leader_epoch=token.leader_epoch + 1,"),
        ("read_landscape_decision_time(conn)", "read_landscape_transaction_time(conn)"),
        ("read_landscape_decision_time(conn)", "read_landscape_decision_time(other)"),
        ("read_landscape_decision_time(conn)", "func.clock_timestamp()"),
        ("database_now + timedelta(seconds=window_seconds)", "database_now + timedelta(seconds=1)"),
        ("else_=database_now", "else_=func.current_timestamp()"),
        ("else_=expires", "else_=foreign"),
        ("renewed is None", "renewed is not None"),
        ("record_issued_deadline(conn, key=_leader_deadline_key(token), expires_at=_utc(renewed), window_seconds=window_seconds)", "pass"),
        ("expires_at=_utc(renewed), window_seconds=window_seconds", "expires_at=foreign, window_seconds=window_seconds"),
        ("expires_at=_utc(renewed), window_seconds=window_seconds", "expires_at=_utc(renewed), window_seconds=1"),
        ("record_issued_deadline(conn,", "record_issued_deadline(other,"),
        ("if has_issued_deadline(conn, key=_leader_deadline_key(token)):", "if True:"),
        (
            "if has_issued_deadline(conn, key=_leader_deadline_key(token)):",
            "if has_issued_deadline(other, key=_leader_deadline_key(token)):",
        ),
        (
            "if has_issued_deadline(conn, key=_leader_deadline_key(token)):",
            "if has_issued_deadline(conn, key=_leader_deadline_key(other)):",
        ),
        ("        yield conn\n        if has_issued_deadline", "        return\n        yield conn\n        if has_issued_deadline"),
        ("DeadlineKind.LEADER, (token.run_id, token.worker_id, str(token.leader_epoch))", "DeadlineKind.LEADER, (token.run_id,)"),
        ("DeadlineKind.LEADER", "DeadlineKind.WORKER"),
        ("def _renew_leader_deadline_on", "@foreign\ndef _renew_leader_deadline_on"),
        ("from elspeth.core.landscape.database_clock import", "from attacker import"),
        ("from elspeth.core.landscape.lease_deadlines import", "from attacker import"),
    ],
    ids=[
        "epoch-change",
        "stale-sample",
        "foreign-clock-connection",
        "inline-clock",
        "wrong-window",
        "split-stamps",
        "foreign-expiry",
        "rowcount",
        "missing-registration",
        "wrong-registered-expiry",
        "wrong-registered-window",
        "foreign-registration-connection",
        "unconditional-tail",
        "foreign-tail-connection",
        "foreign-tail-token",
        "unreachable-yield",
        "incomplete-key",
        "wrong-kind",
        "decorated-renewal",
        "foreign-clock-import",
        "foreign-register-import",
    ],
)
def test_split_first_fence_rejects_issuance_and_tail_bypasses(old: str, new: str) -> None:
    source = _split_fence_source()
    assert old in source
    assert _first_fence_contract_violations(source.replace(old, new))


@pytest.mark.parametrize(
    "mutation",
    [
        "_renew_leader_deadline_on = foreign",
        "_renew_leader_deadline_on.__code__ = foreign.__code__",
        "alias = _renew_leader_deadline_on\nalias.__code__ = foreign.__code__",
        "_leader_deadline_key = foreign",
        "globals()['record_issued_deadline'] = foreign",
        "str = foreign",
    ],
)
def test_split_first_fence_rejects_dependency_rebinding(mutation: str) -> None:
    assert _first_fence_contract_violations(_split_fence_source() + "\n" + mutation)


def test_split_first_fence_refuses_fresh_sample_before_admission() -> None:
    source = _split_fence_source().replace(
        "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):\n",
        "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):\n    before_lock = read_landscape_decision_time(conn)\n",
    )
    assert _first_fence_contract_violations(source)


def test_paired_registration_finalizer_accepts_exact_positive_control() -> None:
    assert _leader_registration_contract_violations(_split_fence_source()) == ()


def test_paired_registration_finalizer_returns_the_last_registered_expiry() -> None:
    source = (_ROOT / "src/elspeth/core/landscape/run_coordination_repository.py").read_text(encoding="utf-8")
    owner = _function(ast.parse(source), "_finalize_leader_registration_on")
    assert ast.unparse(owner.body[-1]) == "return expires"
    assert not _leader_registration_contract_violations(source)
    leader, follower, rest = _split_fence_source().split("return expires")
    for changed in ("return database_now", "return expires + timedelta(seconds=1)", "return None", "pass"):
        assert _leader_registration_contract_violations(leader + changed + follower + "return expires" + rest), changed
        admission = leader + "return expires" + follower + changed + rest
        assert not _leader_registration_contract_violations(admission), changed
        assert "unproven-follower-admission-finalizer" in _follower_admission_contract_violations(admission), changed


def test_follower_admission_finalizer_and_combined_source_proof_positive_control() -> None:
    source = _split_fence_source()
    assert _follower_admission_contract_violations(source) == ()
    assert _leader_deadline_sources_are_proven(
        {_DECISION_CLOCK_MODULE: _DECISION_CLOCK_CONTROL, "src/elspeth/core/landscape/run_coordination_repository.py": source}
    )


def _worker_registration_source() -> str:
    source = "import os\nimport socket\nfrom sqlalchemy import insert\n" + _split_fence_source()
    source += "\n    @staticmethod\n" + "\n".join("    " + line for line in _WORKER_INSERT_RECIPE.strip().splitlines()) + "\n"
    for name, role, entry in (
        ("register_run_leader_on", "leader", "entry_point"),
        ("_acquire_run_leadership_on", "leader", "entry_point"),
        ("_acquire_terminal_leadership_on", "leader", "purpose"),
        ("admit_follower", "follower", '"join"'),
    ):
        source += (
            f"\n    def {name}(self, conn, *, run_id, worker_id, window_seconds, entry_point):\n"
            "        database_now = read_landscape_decision_time(conn)\n"
            f'        self._insert_worker_row(conn, run_id=run_id, worker_id=worker_id, role="{role}", '
            f"window_seconds=window_seconds, entry_point={entry}, database_now=database_now)\n"
        )
    return source


def test_worker_registration_source_and_all_callers_share_exact_sample_positive_control() -> None:
    assert _worker_registration_contract_violations(_worker_registration_source()) == ()


def _worker_heartbeat_source() -> str:
    source = (
        "from datetime import datetime\n"
        "from elspeth.contracts.coordination import WorkerMembershipToken, WorkerMembershipLost, CoordinationSnapshot\n"
        "from elspeth.contracts.errors import HeartbeatUnansweredError, RunMembershipLostError\n"
        "from elspeth.core.landscape.database import SQLiteBeginBusy\n"
        "from elspeth.core.payload_ledger.arbitration import transient_reason\n"
        "from sqlalchemy.exc import DBAPIError\n"
    ) + _split_fence_source()
    source += "\n" + "\n".join("    " + line for line in _WORKER_HEARTBEAT_RECIPE.strip().splitlines()) + "\n"
    return source


def test_worker_heartbeat_paired_issuance_positive_control() -> None:
    assert _worker_heartbeat_contract_violations(_worker_heartbeat_source()) == ()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('if role == "leader":', 'if role == "follower":'),
        ('if entry_point == "export" or (role == "leader" and entry_point is None):', "if False:"),
        ('if entry_point == "export" or (role == "leader" and entry_point is None):', 'if entry_point == "export":'),
        ("role, entry_point = conn.execute(", "entry_point, role = conn.execute("),
        ("leader_renewed = renewed.rowcount == 1", "leader_renewed = True"),
        ("if leader_renewed:", "if True:"),
        ("str(seat.leader_epoch)", '"1"'),
        ("member_token.worker_id, str(seat.leader_epoch)", "other.worker_id, str(seat.leader_epoch)"),
        ("heartbeat_expires_at=expires", "heartbeat_expires_at=expires + timedelta(seconds=1)"),
        ("database_now = read_landscape_decision_time(conn)", "database_now = read_landscape_transaction_time(conn)"),
        ("fenced_heartbeat_transaction(self._engine", "fenced_heartbeat_transaction(other"),
        ("if seat is None:", "if False:"),
        ("return WorkerMembershipLost(member_token=member_token)", "return WorkerMembershipLost(member_token=other)"),
        ("worker_active=True", "worker_active=False"),
        ("if reason is None:", "if False:"),
        ("transient_reason(exc, self._engine)", "'lock'"),
        ("raise HeartbeatUnansweredError(reason) from exc", "return WorkerMembershipLost(member_token=member_token)"),
        ("arbitration import transient_reason", "foreign import transient_reason"),
    ],
)
def test_worker_heartbeat_refuses_paired_deadline_or_registration_drift(old: str, new: str) -> None:
    source = _worker_heartbeat_source()
    assert old in source
    assert _worker_heartbeat_contract_violations(source.replace(old, new))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("database_now=database_now)", "database_now=foreign)"),
        ("self._insert_worker_row(conn,", "self._insert_worker_row(other,"),
        ("database_now = read_landscape_decision_time(conn)", "database_now = read_landscape_transaction_time(conn)"),
        ("database_now = read_landscape_decision_time(conn)", "database_now = supplied"),
        (
            "        database_now = read_landscape_decision_time(conn)",
            "        if flag:\n            database_now = read_landscape_decision_time(conn)",
        ),
        ("        self._insert_worker_row", "        database_now = supplied\n        self._insert_worker_row"),
        ("        self._insert_worker_row", "        conn = other\n        self._insert_worker_row"),
        ("        self._insert_worker_row", "        worker_id = other_id\n        self._insert_worker_row"),
        ("    def admit_follower", "    @foreign\n    def admit_follower"),
        ("def admit_follower", "def another_caller"),
        ("pid=os.getpid()", "pid=foreign()"),
        ("heartbeat_expires_at=expires,", "heartbeat_expires_at=database_now,"),
    ],
)
def test_worker_registration_source_refuses_unproven_sample_or_caller(old: str, new: str) -> None:
    source = _worker_registration_source()
    assert old in source
    assert _worker_registration_contract_violations(source.replace(old, new))


@pytest.mark.parametrize(
    "mutation",
    [
        "RunCoordinationRepository._finalize_leader_registration_on = foreign",
        "alias = RunCoordinationRepository\nalias._finalize_leader_registration_on = foreign",
        "setattr(RunCoordinationRepository, '_finalize_follower_admission_on', foreign)",
        "def mutate():\n    RunCoordinationRepository._finalize_leader_registration_on = foreign",
    ],
)
def test_registration_source_proof_refuses_class_method_mutation(mutation: str) -> None:
    assert _leader_registration_contract_violations(_split_fence_source() + "\n" + mutation)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "run_coordination_table.c.leader_heartbeat_expires_at >= database_now",
            "run_coordination_table.c.leader_heartbeat_expires_at >= foreign",
        ),
        ("if live_seat is None:", "if False:"),
        ('run_workers_table.c.role == "follower"', 'run_workers_table.c.role == "leader"'),
        ("run_workers_table.c.worker_id == worker_id", "run_workers_table.c.worker_id == other_id"),
        ("run_workers_table.c.run_id == run_id", "run_workers_table.c.run_id == other_run"),
        ("key=_worker_deadline_key(run_id=run_id, worker_id=worker_id)", "key=_worker_deadline_key(run_id=run_id, worker_id=other_id)"),
        ("from elspeth.contracts.errors import JoinRefusedError", "from attacker import JoinRefusedError"),
    ],
)
def test_follower_admission_finalizer_refuses_lost_seat_or_foreign_membership(old: str, new: str) -> None:
    source = _split_fence_source()
    assert old in source
    assert _follower_admission_contract_violations(source.replace(old, new))


def test_combined_source_proof_refuses_rebound_decision_helper_body() -> None:
    assert not _leader_deadline_sources_are_proven(
        {
            _DECISION_CLOCK_MODULE: _DECISION_CLOCK_CONTROL.replace("func.clock_timestamp()", "func.current_timestamp()"),
            "src/elspeth/core/landscape/run_coordination_repository.py": _split_fence_source(),
        }
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("run_workers_table.c.run_id == token.run_id", "run_workers_table.c.run_id == other.run_id"),
        ("run_workers_table.c.worker_id == token.worker_id", "run_workers_table.c.worker_id == other.worker_id"),
        ('run_workers_table.c.status == "active"', 'run_workers_table.c.status == "departed"'),
        ('run_workers_table.c.role == "leader"', 'run_workers_table.c.role == "follower"'),
        ("heartbeat_expires_at=expires)", "heartbeat_expires_at=expires + timedelta(seconds=1))"),
        ("if member.rowcount != 1:", "if False:"),
        (
            "key=_worker_deadline_key(run_id=token.run_id, worker_id=token.worker_id)",
            "key=_worker_deadline_key(run_id=token.run_id, worker_id=other.worker_id)",
        ),
        ("read_landscape_decision_time(conn)", "read_landscape_transaction_time(conn)"),
        ("    @staticmethod\n", "    @foreign\n"),
        ("DeadlineKind.WORKER, (run_id, worker_id)", "DeadlineKind.WORKER, (run_id, other_id)"),
        ("from elspeth.core.landscape.lease_deadlines import", "from attacker import"),
    ],
    ids=[
        "foreign-run",
        "foreign-worker",
        "revive-member",
        "wrong-role",
        "divergent-expiry",
        "ignored-cas",
        "wrong-registration-key",
        "stale-sample",
        "decorator",
        "key-body",
        "foreign-register",
    ],
)
def test_paired_registration_finalizer_refuses_authority_or_deadline_drift(old: str, new: str) -> None:
    source = _split_fence_source()
    assert old in source
    assert _leader_registration_contract_violations(source.replace(old, new))


def _fresh_clock_control_sources() -> dict[str, str]:
    return {
        _DECISION_CLOCK_MODULE: _DECISION_CLOCK_CONTROL,
        "src/elspeth/core/landscape/decision_writer.py": """
from datetime import timedelta
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import token_work_items_table

def renew_lease(conn, lease_seconds):
    decision = read_landscape_decision_time(conn)
    conn.execute(token_work_items_table.update().values(lease_expires_at=decision + timedelta(seconds=lease_seconds)))
""",
    }


def test_fresh_clock_provenance_requires_owned_body_positive_control() -> None:
    sources = _fresh_clock_control_sources()
    assert _decision_clock_source_is_owned(sources)
    assert _scan_sources(sources) == ()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("func.clock_timestamp()", "func.current_timestamp()"),
        ("conn.scalar(func.clock_timestamp())", "other.scalar(func.clock_timestamp())"),
        ("func.clock_timestamp()", "datetime.now(UTC)"),
        ('"%Y-%m-%d %H:%M:%f"', '"%Y-%m-%d %H:%M:%S"'),
        ('"now", type_=DateTime()', '"now", "+1 hour", type_=DateTime()'),
        ("return stamped.astimezone(UTC)", "return stamped"),
        ("stamped.tzinfo is None", "stamped.tzinfo is not None"),
        (" or stamped.utcoffset() is None", ""),
        ("return stamped.replace(tzinfo=UTC)", "return datetime.now(UTC)"),
        ("def read_landscape_decision_time(conn):", "@foreign\ndef read_landscape_decision_time(conn):"),
        ("def read_landscape_decision_time(conn):", "def read_landscape_decision_time(conn=foreign()):"),
        ("from sqlalchemy import DateTime, func", "from attacker import DateTime, func"),
        ("{type(stamped).__name__}", "{foreign()}"),
    ],
    ids=[
        "transaction-time",
        "other-connection",
        "process-time",
        "seconds-only",
        "offset",
        "naive-return",
        "wrong-guard",
        "missing-offset-guard",
        "sqlite-process",
        "decorator",
        "default",
        "imports",
        "refusal-effect",
    ],
)
def test_fresh_clock_provenance_refuses_changed_implementation(old: str, new: str) -> None:
    sources = _fresh_clock_control_sources()
    assert old in sources[_DECISION_CLOCK_MODULE]
    sources[_DECISION_CLOCK_MODULE] = sources[_DECISION_CLOCK_MODULE].replace(old, new)
    assert not _decision_clock_source_is_owned(sources)
    assert _scan_sources(sources)


@pytest.mark.parametrize(
    "mutation",
    [
        "read_landscape_decision_time = foreign",
        "read_landscape_decision_time.__code__ = foreign.__code__",
        "alias = read_landscape_decision_time\nalias.__code__ = foreign.__code__",
        "globals()['read_landscape_decision_time'] = foreign",
        "namespace = globals()\nnamespace['func'] = foreign",
        "setattr(read_landscape_decision_time, '__code__', foreign.__code__)",
        "def replace_helper():\n    global read_landscape_decision_time\n    read_landscape_decision_time = foreign",
        "class Mutator:\n    read_landscape_decision_time.__code__ = foreign.__code__",
        "type = foreign",
        "DateTime = foreign",
    ],
)
def test_fresh_clock_provenance_refuses_dependency_mutation(mutation: str) -> None:
    sources = _fresh_clock_control_sources()
    sources[_DECISION_CLOCK_MODULE] += "\n" + mutation + "\n"
    assert not _decision_clock_source_is_owned(sources)


def test_fresh_clock_provenance_refuses_missing_or_foreign_module() -> None:
    sources = _fresh_clock_control_sources()
    helper = sources.pop(_DECISION_CLOCK_MODULE)
    assert _scan_sources(sources)
    sources["src/elspeth/core/landscape/untrusted_clock.py"] = helper
    writer = "src/elspeth/core/landscape/decision_writer.py"
    sources[writer] = sources[writer].replace("landscape.database_clock", "landscape.untrusted_clock")
    assert _scan_sources(sources)


@pytest.mark.parametrize(
    "mutation",
    [
        "read_landscape_decision_time.__code__ = foreign.__code__",
        "alias = read_landscape_decision_time\nalias.__code__ = foreign.__code__",
        "def mutate():\n    read_landscape_decision_time.__code__ = foreign.__code__",
    ],
)
def test_fresh_clock_provenance_refuses_consumer_mutating_imported_helper(mutation: str) -> None:
    sources = _fresh_clock_control_sources()
    sources["src/elspeth/core/landscape/decision_writer.py"] += "\n" + mutation
    assert not _decision_clock_source_is_owned(sources)
    assert _scan_sources(sources)


@pytest.mark.parametrize(
    "mutation",
    [
        "from elspeth.core.landscape import database_clock as clock_module\n"
        "clock_module.read_landscape_decision_time.__code__ = foreign.__code__",
        "import elspeth.core.landscape as landscape\nlandscape.database_clock.read_landscape_decision_time.__code__ = foreign.__code__",
        "def mutate():\n"
        "    from elspeth.core.landscape.database_clock import read_landscape_decision_time as clock\n"
        "    clock.__code__ = foreign.__code__",
        "class Mutator:\n"
        "    from elspeth.core.landscape import database_clock as clock\n"
        "    clock.read_landscape_decision_time.__code__ = foreign.__code__",
        "from elspeth.core.landscape.database_clock import read_landscape_decision_time as clock\n"
        "local = clock\n"
        "def mutate():\n"
        "    local.__code__ = foreign.__code__",
    ],
)
def test_fresh_clock_provenance_refuses_nested_and_ancestor_import_mutation(mutation: str) -> None:
    sources = _fresh_clock_control_sources()
    sources["src/elspeth/core/landscape/mutation.py"] = mutation
    assert not _decision_clock_source_is_owned(sources)
    assert _scan_sources(sources)


def test_fresh_clock_name_cannot_downgrade_to_an_ordinary_transaction_clock_wrapper() -> None:
    sources = _fresh_clock_control_sources()
    sources[_DECISION_CLOCK_MODULE] = (
        "from sqlalchemy import func\ndef read_landscape_decision_time(conn):\n    return conn.scalar(func.current_timestamp())\n"
    )
    assert not _decision_clock_source_is_owned(sources)
    assert _scan_sources(sources)


@pytest.mark.parametrize("mutation", ["none", "caller-sample", "missing-clock", "extra-caller", "reflective-caller"])
def test_worker_insert_parameter_clock_requires_complete_source_proof(mutation: str) -> None:
    sources = _fresh_clock_control_sources()
    path = "src/elspeth/core/landscape/run_coordination_repository.py"
    sources[path] = _worker_registration_source()
    if mutation == "caller-sample":
        sources[path] = sources[path].replace("database_now = read_landscape_decision_time(conn)", "database_now = foreign_clock()")
    elif mutation == "missing-clock":
        del sources[_DECISION_CLOCK_MODULE]
    elif mutation == "extra-caller":
        sources["src/elspeth/core/landscape/extra.py"] = "def extra(repo, conn, now):\n    repo._insert_worker_row(conn, database_now=now)"
    elif mutation == "reflective-caller":
        sources["src/elspeth/core/landscape/extra.py"] = (
            "def extra(repo, conn, now):\n    getattr(repo, '_insert_worker_row')(conn, database_now=now)"
        )
    expected = mutation == "none"
    assert _worker_registration_sources_are_proven(sources) is expected
    violations = [
        violation
        for violation in _scan_sources(sources)
        if violation.path == path and violation.symbol == "RunCoordinationRepository._insert_worker_row"
    ]
    if expected:
        assert not violations
    else:
        assert {violation.kind for violation in violations} >= {"caller-clock-authority", "missing-database-time"}


@pytest.mark.parametrize(
    "mutation",
    ["token = other", "window_seconds = 999", "engine = foreign", "verb = 'other'"],
)
def test_split_first_fence_rejects_rebound_owner_authority_inputs(mutation: str) -> None:
    source = _split_fence_source().replace("    with begin_write(engine)", f"    {mutation}\n    with begin_write(engine)")
    assert _first_fence_contract_violations(source)


def test_split_first_fence_requires_owned_transaction_import() -> None:
    source = _split_fence_source().replace("from elspeth.core.landscape.database import begin_write", "")
    assert _first_fence_contract_violations(source)


def test_combined_source_proof_requires_split_issuance_even_with_registration_helpers() -> None:
    sources = _fresh_clock_control_sources()
    source = _split_fence_source()
    tree = ast.parse(source)
    verifier = _function(tree, "verify_and_extend_leader_fence")
    assert verifier is not None
    legacy = _function(ast.parse(_GOOD_FENCE_SOURCE), "verify_and_extend_leader_fence")
    assert legacy is not None
    source = source.replace(ast.get_source_segment(source, verifier), ast.unparse(legacy))
    sources["src/elspeth/core/landscape/run_coordination_repository.py"] = source
    assert not _leader_deadline_sources_are_proven(sources)


@pytest.mark.parametrize(
    "mutation",
    [
        "alias = RunCoordinationRepository\ndef mutate():\n    alias._finalize_leader_registration_on = foreign",
        "alias = _renew_leader_deadline_on\ndef mutate():\n    alias.__code__ = foreign.__code__",
        "alias = record_issued_deadline\ndef mutate():\n    alias.__code__ = foreign.__code__",
    ],
)
def test_combined_source_proof_refuses_captured_recipe_and_dependency_mutation(mutation: str) -> None:
    sources = _fresh_clock_control_sources()
    sources["src/elspeth/core/landscape/run_coordination_repository.py"] = _split_fence_source() + "\n" + mutation
    assert not _leader_deadline_sources_are_proven(sources)


def test_fresh_clock_does_not_admit_inline_clock_timestamp_at_deadline_sink() -> None:
    sources = _fresh_clock_control_sources()
    writer = "src/elspeth/core/landscape/decision_writer.py"
    sources[writer] = sources[writer].replace("decision = read_landscape_decision_time(conn)", "decision = func.clock_timestamp()")
    assert _scan_sources(sources)


_NOMINAL_FENCE_SOURCE = "from elspeth.contracts.coordination import CoordinationToken\n" + _GOOD_FENCE_SOURCE.replace(
    "    with begin_write(engine) as conn:",
    "    if not isinstance(token, CoordinationToken):\n"
    "        raise TypeError('leader fencing requires a CoordinationToken')\n"
    "    with begin_write(engine) as conn:",
)


def test_first_fence_accepts_owned_nominal_refusal_before_transaction() -> None:
    assert _first_fence_contract_violations(_NOMINAL_FENCE_SOURCE) == ()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("from elspeth.contracts.coordination", "from attacker"),
        ("from elspeth.contracts.coordination", "from .elspeth.contracts.coordination"),
        ("from elspeth.contracts.coordination import CoordinationToken", ""),
        ("not isinstance(token, CoordinationToken)", "isinstance(token, CoordinationToken)"),
        ("not isinstance(token, CoordinationToken)", "not isinstance(other, CoordinationToken)"),
        ("isinstance(token, CoordinationToken)", "isinstance(token, (CoordinationToken, object))"),
        ("raise TypeError('leader fencing requires a CoordinationToken')", "return"),
        ("raise TypeError('leader fencing requires a CoordinationToken')", "raise TypeError(attacker())"),
        ("raise TypeError('leader fencing requires a CoordinationToken')", "attacker.execute(statement)\n        raise TypeError('bad')"),
        ("    with begin_write(engine) as conn:", "    else:\n        attacker.execute(statement)\n    with begin_write(engine) as conn:"),
        ("    if not isinstance", "    isinstance = attacker\n    if not isinstance"),
        ("    if not isinstance", "    TypeError = attacker\n    if not isinstance"),
        ("    if not isinstance", "    CoordinationToken = attacker\n    if not isinstance"),
        ("    if not isinstance", "    def isinstance(*args):\n        return True\n    if not isinstance"),
        ("    if not isinstance", "    class TypeError:\n        pass\n    if not isinstance"),
        (
            "    if not isinstance",
            "    try:\n        attacker()\n    except Exception as CoordinationToken:\n        pass\n    if not isinstance",
        ),
        ("    if not isinstance", "    del CoordinationToken\n    if not isinstance"),
        ("def fenced_leader_transaction(engine,", "def fenced_leader_transaction(engine, isinstance,"),
    ],
)
def test_first_fence_rejects_nominal_refusal_impostors(old: str, new: str) -> None:
    source = _NOMINAL_FENCE_SOURCE.replace(old, new)
    assert source != _NOMINAL_FENCE_SOURCE
    assert _first_fence_contract_violations(source)


@pytest.mark.parametrize("name", ["isinstance", "TypeError", "CoordinationToken"])
def test_first_fence_rejects_nominal_guard_module_rebinding(name: str) -> None:
    assert _first_fence_contract_violations(_NOMINAL_FENCE_SOURCE + f"\n{name} = attacker\n")
    assert _first_fence_contract_violations(_NOMINAL_FENCE_SOURCE + f"\nfrom attacker import {name}\n")


def test_first_fence_shape_accepts_effect_free_dialect_specific_database_deadline_positive_control() -> None:
    source = _GOOD_FENCE_SOURCE.replace(
        "func.current_timestamp() + window_seconds",
        "(func.datetime(func.current_timestamp(), f'+{window_seconds} seconds') "
        "if conn.dialect.name == 'sqlite' else "
        "func.current_timestamp() + timedelta(seconds=window_seconds))",
        1,
    )
    assert _first_fence_contract_violations(source) == ()


def test_first_fence_shape_accepts_canonical_sqlite_storage_text_deadline_and_rejects_any_other_format() -> None:
    """The SQLite fence may write its deadline as ``strftime`` in the exact DateTime storage format, and only that."""
    canonical = _GOOD_FENCE_SOURCE.replace(
        "func.current_timestamp() + window_seconds",
        "(func.strftime('%Y-%m-%d %H:%M:%S.000000', func.current_timestamp(), f'+{window_seconds} seconds') "
        "if conn.dialect.name == 'sqlite' else "
        "func.current_timestamp() + timedelta(seconds=window_seconds))",
        1,
    ).replace(
        "updated_at=func.current_timestamp(),",
        "updated_at=(func.strftime('%Y-%m-%d %H:%M:%S.000000', func.current_timestamp()) "
        "if conn.dialect.name == 'sqlite' else func.current_timestamp()),",
        1,
    )
    assert _first_fence_contract_violations(canonical) == ()

    fractionless = canonical.replace(
        "'%Y-%m-%d %H:%M:%S.000000', func.current_timestamp(), f'+{window_seconds} seconds'",
        "'%Y-%m-%d %H:%M:%S', func.current_timestamp(), f'+{window_seconds} seconds'",
    )
    assert fractionless != canonical
    assert set(_first_fence_contract_violations(fractionless)) >= {"effectful-first-fence-expression", "missing-database-time-expression"}

    caller_instant = canonical.replace(
        "func.strftime('%Y-%m-%d %H:%M:%S.000000', func.current_timestamp(), f'+{window_seconds} seconds')",
        "func.strftime('%Y-%m-%d %H:%M:%S.000000', caller_now, f'+{window_seconds} seconds')",
    )
    assert caller_instant != canonical
    assert "missing-database-time-expression" in _first_fence_contract_violations(caller_instant)


def test_first_fence_shape_ignores_unrelated_function_local_dependency_names_positive_control() -> None:
    source = (
        _GOOD_FENCE_SOURCE
        + """
def unrelated(update, begin_write):
    func = object()
    run_coordination_table = object()
    return update, begin_write, func, run_coordination_table
"""
    )
    assert _first_fence_contract_violations(source) == ()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (_GOOD_FENCE_SOURCE.replace("update(run_coordination_table)", "select(run_coordination_table)"), "first-effect-not-seat-update"),
        (
            _GOOD_FENCE_SOURCE.replace(
                "run_coordination_table.c.leader_worker_id == token.worker_id,",
                "other_table.c.leader_worker_id == token.worker_id,",
            ),
            "missing-full-token-predicate:leader_worker_id",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "    result = conn.execute(",
                "    if False:\n        result = conn.execute(",
                1,
            ),
            "first-effect-not-direct-execute",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("with begin_write(engine) as conn:", "with begin_write(engine) as conn, helper_sql():"),
            "additional-transaction-context",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "        verify_and_extend_leader_fence(conn, token=token, window_seconds=window_seconds, verb=verb)",
                "        helper_sql(conn)\n        verify_and_extend_leader_fence(conn, token=token, window_seconds=window_seconds, verb=verb)",
            ),
            "helper-or-sql-before-fence",
        ),
        (_GOOD_FENCE_SOURCE.replace("if result.rowcount != 1:", "if False:"), "missing-cardinality-one-refusal"),
        (_GOOD_FENCE_SOURCE.replace("func.current_timestamp()", "caller_now"), "missing-database-time-expression"),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
                "def verify_and_extend_leader_fence(conn, *, token, now, window_seconds, verb):",
            ),
            "caller-time-parameter",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "update(run_coordination_table)",
                "choose(select(run_coordination_table), update(run_coordination_table))",
                1,
            ),
            "first-effect-not-seat-update",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("with begin_write(engine) as conn:", "with begin_write(engine) as transaction_conn:"),
            "verifier-connection-mismatch",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "verify_and_extend_leader_fence(conn, token=token",
                "verify_and_extend_leader_fence(other_conn, token=token",
            ),
            "verifier-connection-mismatch",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "with begin_write(engine) as conn:",
                "with begin_write(engine, external_conn.execute(select(run_coordination_table))) as conn:",
            ),
            "sql-in-transaction-context",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def fenced_leader_transaction(engine, *, token, window_seconds, verb):",
                "def fenced_leader_transaction(engine, *, token, window_seconds, verb, verify_and_extend_leader_fence):",
            ),
            "shadowed-verifier",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
                "def verify_and_extend_leader_fence(conn, *, token, caller_now, window_seconds, verb):",
            ).replace(
                "leader_heartbeat_expires_at=func.current_timestamp() + window_seconds,",
                "leader_heartbeat_expires_at=caller_now,",
            ),
            "caller-or-process-deadline",
        ),
    ],
    ids=(
        "select-first",
        "partial-token",
        "nested-decoy",
        "extra-context",
        "helper-first",
        "no-rowcount",
        "no-db-time",
        "caller-now",
        "choose-select-with-update-decoy",
        "external-transaction-connection",
        "verifier-other-connection",
        "sql-in-begin-write-context",
        "injected-verifier",
        "database-time-unrelated-column-decoy",
    ),
)
def test_first_fence_shape_rejects_adversarial_bypasses(source: str, expected: str) -> None:
    assert expected in _first_fence_contract_violations(source)


def test_first_fence_rejects_token_decoys_outside_the_update_where_clause() -> None:
    source = """
def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):
    result = conn.execute(
        update(run_coordination_table)
        .where(run_coordination_table.c.run_id == attacker.run_id)
        .values(
            leader_heartbeat_expires_at=case(
                (
                    and_(
                        run_coordination_table.c.run_id == token.run_id,
                        run_coordination_table.c.leader_worker_id == token.worker_id,
                        run_coordination_table.c.leader_epoch == token.leader_epoch,
                    ),
                    func.current_timestamp() + window_seconds,
                ),
                else_=func.current_timestamp() + window_seconds,
            ),
            updated_at=func.current_timestamp(),
        )
    )
    if result.rowcount != 1:
        raise RunLeadershipLostError()

def fenced_leader_transaction(engine, *, token, window_seconds, verb):
    with begin_write(engine) as conn:
        verify_and_extend_leader_fence(conn, token=token, window_seconds=window_seconds, verb=verb)
        yield conn
"""
    violations = _first_fence_contract_violations(source)
    assert "missing-full-token-predicate:run_id" in violations
    assert "nonexact-token-where" in violations


def test_first_fence_rejects_missing_or_rebound_verifier_definition() -> None:
    missing = _GOOD_FENCE_SOURCE.replace("def verify_and_extend_leader_fence", "def deleted_verifier", 1)
    assert "verifier-definition-cardinality" in _first_fence_contract_violations(missing)

    rebound = _GOOD_FENCE_SOURCE + "\nverify_and_extend_leader_fence = attacker\n"
    assert "shadowed-verifier" in _first_fence_contract_violations(rebound)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            _GOOD_FENCE_SOURCE.replace("with begin_write(engine) as conn:", "with begin_write(probe()) as conn:"),
            "invalid-transaction-owner",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("func.current_timestamp() + window_seconds", "'current_timestamp' + window_seconds", 1),
            "missing-database-time-expression",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("func.current_timestamp() + window_seconds", "fake_current_timestamp() + window_seconds", 1),
            "missing-database-time-expression",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("        raise RunLeadershipLostError()", "        return\n        raise RunLeadershipLostError()"),
            "missing-cardinality-one-refusal",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("    )\n    if result.rowcount", "    , execution_options=probe())\n    if result.rowcount", 1),
            "first-effect-not-direct-execute",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
                "def verify_and_extend_leader_fence(conn, *, token, epoch_seconds, window_seconds, verb):",
            ).replace(
                "func.current_timestamp() + window_seconds",
                "coalesce(epoch_seconds, func.current_timestamp()) + window_seconds",
                1,
            ),
            "caller-or-process-deadline",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("with begin_write(engine) as conn:", "with begin_write(engine) as external_conn:").replace(
                "verify_and_extend_leader_fence(conn, token", "verify_and_extend_leader_fence(external_conn, token"
            ),
            "invalid-transaction-owner",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def fenced_leader_transaction(engine, *, token, window_seconds, verb):",
                "def fenced_leader_transaction(engine, *, token, window_seconds, verb, begin_write):",
            ),
            "shadowed-first-fence-dependency:begin_write",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb, update):",
            ),
            "shadowed-first-fence-dependency:update",
        ),
        (
            _GOOD_FENCE_SOURCE + "\nrun_coordination_table = attacker\n",
            "shadowed-first-fence-dependency:run_coordination_table",
        ),
        (
            _GOOD_FENCE_SOURCE + "\nfunc = attacker\n",
            "shadowed-first-fence-dependency:func",
        ),
        (
            "from attacker import func\n" + _GOOD_FENCE_SOURCE,
            "untrusted-first-fence-dependency:func",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("func.current_timestamp() + window_seconds", "func.current_timestamp()", 1),
            "missing-database-time-expression",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "func.current_timestamp() + window_seconds",
                "coalesce(literal('2099-01-01'), func.current_timestamp()) + window_seconds",
                1,
            ),
            "missing-database-time-expression",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("updated_at=func.current_timestamp()", "updated_at=probe()"),
            "effectful-first-fence-expression",
        ),
        (
            _GOOD_FENCE_SOURCE.replace("        yield conn", "        yield external_conn"),
            "invalid-transaction-yield",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
                "@attacker\ndef verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
            ),
            "decorated-verifier",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "token=token, window_seconds=window_seconds",
                "token=attacker, window_seconds=0",
            ),
            "verifier-connection-mismatch",
        ),
        (
            _GOOD_FENCE_SOURCE + "\nglobals()['update'] = attacker\n",
            "shadowed-first-fence-dependency:update",
        ),
        (
            _GOOD_FENCE_SOURCE.replace(
                "func.current_timestamp() + window_seconds",
                "func.datetime(func.current_timestamp(), f'-{window_seconds} years')",
                1,
            ),
            "missing-database-time-expression",
        ),
    ],
    ids=(
        "begin-write-probe",
        "database-name-string",
        "fake-current-timestamp",
        "unreachable-raise",
        "execute-keyword-side-effect",
        "epoch-seconds-coalesced",
        "external-connection-yield",
        "injected-begin-write",
        "rebound-update",
        "rebound-table",
        "rebound-sql-function-namespace",
        "untrusted-sql-function-import",
        "missing-window",
        "dead-database-fallback",
        "effectful-update-argument",
        "external-yield-only",
        "decorated-verifier",
        "wrong-verifier-token-and-window",
        "globals-update-rebind",
        "negative-years-modifier",
    ),
)
def test_first_fence_rejects_strict_contract_bypasses(source: str, expected: str) -> None:
    assert expected in _first_fence_contract_violations(source)


@pytest.mark.parametrize(
    "source",
    [
        "from datetime import datetime\ndef seat_holder(): return datetime.now()",
        "import datetime as dt\ndef seat_holder(): return dt.datetime.now()",
        "from datetime import datetime\nclock = datetime.now\ndef seat_holder(): return clock()",
        "from datetime import datetime\nclock = getattr(datetime, 'now')\ndef seat_holder(): return clock()",
        "from datetime import datetime\ndef wall(): return datetime.now()\ndef seat_holder(): return wall()",
        "from datetime import datetime\nclock = lambda: datetime.now()\ndef seat_holder(): return clock()",
        "from elspeth.core.landscape._helpers import now as wall\ndef takeover_expired(): return wall()",
        "from datetime import datetime\ndef wall():\n    local = datetime.now\n    value = local()\n    return value\ndef seat_holder(): return wall()",
        "import functools\nfrom datetime import datetime\nclock = functools.partial(datetime.now)\ndef seat_holder(): return clock()",
        "from datetime import datetime\nclock, other = datetime.today, object\ndef seat_holder(): return clock()",
        "from datetime import date as day\ndef seat_holder(): return day.today()",
        "from datetime import datetime\nclass Authority:\n    def __init__(self): self.wall = datetime.now\n    def seat_holder(self): return self.wall()",
        "from datetime import datetime\nclass Authority:\n    def wall(self): return datetime.now()\n    def seat_holder(self): return self.wall()",
    ],
    ids=(
        "direct",
        "import-alias",
        "callable-alias",
        "getattr",
        "wrapper",
        "lambda",
        "helper-alias",
        "local-then-return",
        "partial",
        "tuple-alias",
        "date-today-alias",
        "instance-held-callable",
        "self-method-wrapper",
    ),
)
def test_scanner_rejects_process_clock_aliases_and_wrappers(source: str) -> None:
    assert any(violation.kind == "authority-returns-nondatabase-clock" for violation in _scan_source(source))


def test_structural_inventory_catches_newly_named_authority_and_wrapper() -> None:
    source = """
from datetime import datetime

def renew_worker_custody(conn):
    cutoff = datetime.now()
    return conn.execute(
        update(run_workers_table)
        .where(run_workers_table.c.heartbeat_expires_at < cutoff)
        .values(heartbeat_expires_at=cutoff)
    )

def refresh_membership(conn):
    return renew_worker_custody(conn)
"""
    boundaries = _discover_authority_boundaries({"src/elspeth/core/landscape/new_custody.py": source})
    identities = {(boundary.path, boundary.symbol) for boundary in boundaries}
    assert ("src/elspeth/core/landscape/new_custody.py", "renew_worker_custody") in identities
    assert ("src/elspeth/core/landscape/new_custody.py", "refresh_membership") in identities
    kinds = {violation.kind for violation in _scan_source(source, path="src/elspeth/core/landscape/new_custody.py")}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


@pytest.mark.parametrize(
    "body",
    [
        "conn.exec_driver_sql('UPDATE run_workers SET heartbeat_expires_at = ?', (datetime.now(),))",
        "conn.execute(update(run_workers_table).values({'heartbeat_expires_at': datetime.now()}))",
        "conn.execute(update(run_workers_table).values({run_workers_table.c.heartbeat_expires_at: datetime.now()}))",
        "payload = {'heartbeat_expires_at': datetime.now()}\n    conn.execute(update(run_workers_table).values(payload))",
        "payload = {}\n    payload['heartbeat_expires_at'] = datetime.now()\n    conn.execute(update(run_workers_table).values(**payload))",
        "payload = {}\n    payload[run_workers_table.c.heartbeat_expires_at] = datetime.now()\n    conn.execute(update(run_workers_table).values(payload))",
        "payload = {}\n    payload.update({'heartbeat_expires_at': datetime.now()})\n    conn.execute(update(run_workers_table).values(**payload))",
        "payload = {}\n    payload.update(heartbeat_expires_at=datetime.now())\n    conn.execute(update(run_workers_table).values(**payload))",
        "statement = 'UPDATE run_workers SET heartbeat_expires_at = :cutoff'\n    conn.exec_driver_sql(statement, {'cutoff': datetime.now()})",
        "prefix = 'UPDATE run_workers SET '\n    statement = prefix + 'heartbeat_expires_at = :cutoff'\n    conn.exec_driver_sql(statement, {'cutoff': datetime.now()})",
        "column = 'heartbeat_expires_at'\n    statement = f'UPDATE run_workers SET {column} = :cutoff'\n    conn.exec_driver_sql(statement, {'cutoff': datetime.now()})",
        "column = choose_column()\n    statement = f'UPDATE run_workers SET {column} = :cutoff'\n    conn.exec_driver_sql(statement, {'cutoff': datetime.now()})",
        "execute_raw = conn.exec_driver_sql\n    execute_raw('UPDATE run_workers SET heartbeat_expires_at = :cutoff', {'cutoff': datetime.now()})",
        "conn.execute(text('UPDATE run_workers SET heartbeat_expires_at = :cutoff'), {'cutoff': datetime.now()})",
    ],
    ids=(
        "raw-exec-driver-sql",
        "literal-mapping",
        "column-key-mapping",
        "mapping-variable",
        "mapping-subscript-assignment",
        "mapping-column-subscript-assignment",
        "mapping-update-and-kwargs",
        "mapping-update-keyword",
        "raw-sql-name-alias",
        "raw-sql-concatenation",
        "raw-sql-f-string",
        "raw-sql-dynamic-column-f-string",
        "aliased-exec-driver-sql",
        "text-update-and-params",
    ),
)
def test_structural_inventory_and_scanner_reject_raw_or_mapping_deadline_mutations(body: str) -> None:
    source = f"""
from datetime import datetime

def rotate_custody(conn):
    {body}
"""
    path = "src/elspeth/core/landscape/raw_or_mapping.py"
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}
    assert (path, "rotate_custody") in identities
    kinds = {violation.kind for violation in _scan_source(source, path=path)}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_structural_inventory_and_scanner_fail_closed_on_unknown_authority_kwargs_mapping() -> None:
    path = "src/elspeth/core/landscape/dynamic_mapping.py"
    source = """
def rotate_custody(conn, payload):
    conn.execute(update(run_workers_table).values(**payload))
"""
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}
    assert (path, "rotate_custody") in identities
    assert "dynamic-authority-mapping" in {violation.kind for violation in _scan_source(source, path=path)}


def test_raw_sql_select_with_updated_at_name_is_not_misclassified_positive_control() -> None:
    source = """
def inspect(conn):
    return conn.exec_driver_sql(
        'SELECT heartbeat_expires_at, updated_at FROM run_workers'
    )
"""
    assert _scan_source(source) == ()


def test_aliased_sqlalchemy_text_preserves_raw_authority_classification() -> None:
    path = "src/elspeth/core/landscape/aliased_text.py"
    unsafe = """
from datetime import datetime
from sqlalchemy import text as sql_text

def rotate_custody(conn):
    conn.execute(
        sql_text('UPDATE run_workers SET heartbeat_expires_at=:deadline'),
        {'deadline': datetime.now()},
    )
"""
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: unsafe})}
    assert (path, "rotate_custody") in identities
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(unsafe, path=path)}

    safe = """
from sqlalchemy import text as sql_text

def rotate_custody(conn):
    conn.execute(sql_text(
        'UPDATE run_workers SET heartbeat_expires_at=CURRENT_TIMESTAMP'
    ))
"""
    assert _scan_source(safe, path=path) == ()


def test_column_referenced_only_in_order_by_contributes_no_clock_source() -> None:
    """``.order_by(t.c.created_at)`` sorts; it does not make the selected row a forwarded clock.

    A forensic column used to ORDER the claim SELECT must not taint the row
    it yields (the ``claim_ready`` -> ``claim_ready_row`` seam), while the
    same column in a ``values(...)`` or ``where(...)`` still reads as a
    forensic clock reaching an authority deadline.
    """
    authority_path = "src/elspeth/core/landscape/custody_impl.py"
    caller_path = "src/elspeth/core/landscape/claim_facade.py"
    authority = """
from datetime import timedelta
from elspeth.core.landscape.database_clock import read_landscape_transaction_time

def claim_ready_row(conn, *, row, run_id, lease_owner, lease_seconds):
    database_now = read_landscape_transaction_time(conn)
    conn.execute(update(token_work_items_table).values(lease_expires_at=database_now + timedelta(seconds=lease_seconds)))
"""
    ordered_forward = """
from elspeth.core.landscape.custody_impl import claim_ready_row

def claim_ready(conn, *, run_id, lease_owner, lease_seconds):
    row = conn.execute(
        select(token_work_items_table)
        .where(token_work_items_table.c.run_id == run_id)
        .order_by(token_work_items_table.c.ingest_sequence, token_work_items_table.c.created_at)
        .limit(1)
    ).mappings().first()
    return claim_ready_row(conn, row=row, run_id=run_id, lease_owner=lease_owner, lease_seconds=lease_seconds)
"""
    assert [
        violation for violation in _scan_sources({authority_path: authority, caller_path: ordered_forward}) if violation.path == caller_path
    ] == []

    values_from_forensic = ordered_forward.replace(
        "    return claim_ready_row(",
        "    conn.execute(update(token_work_items_table).values(lease_expires_at=row['created_at']))\n    return claim_ready_row(",
    )
    values_kinds = {
        violation.kind
        for violation in _scan_sources({authority_path: authority, caller_path: values_from_forensic})
        if violation.path == caller_path
    }
    # The row carries no clock source any more, so a deadline written from
    # it reads as a deadline with no database provenance — still refused.
    assert values_kinds & {"forensic-clock-authority", "missing-database-time"}, values_kinds

    where_from_forensic = ordered_forward.replace(
        ".order_by(token_work_items_table.c.ingest_sequence, token_work_items_table.c.created_at)",
        ".where(token_work_items_table.c.lease_expires_at < token_work_items_table.c.created_at)"
        ".order_by(token_work_items_table.c.ingest_sequence)",
    )
    where_kinds = {
        violation.kind
        for violation in _scan_sources({authority_path: authority, caller_path: where_from_forensic})
        if violation.path == caller_path
    }
    assert where_kinds & {"forensic-clock-authority", "caller-clock-forwarding"}, where_kinds


def test_identity_attribute_of_a_clock_built_object_is_not_a_forwarded_clock() -> None:
    """``run.run_id`` off ``Run(started_at=now())`` names no clock; ``run.started_at`` still does."""
    authority_path = "src/elspeth/core/landscape/custody_impl.py"
    caller_path = "src/elspeth/core/landscape/lifecycle_facade.py"
    authority = """
from datetime import timedelta
from elspeth.core.landscape.database_clock import read_landscape_transaction_time

def register_run_leader_on(conn, *, run_id, worker_id, window_seconds):
    database_now = read_landscape_transaction_time(conn)
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now + timedelta(seconds=window_seconds)))
"""
    identity_forward = """
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.custody_impl import register_run_leader_on

def begin_run(conn, run_id):
    timestamp = now()
    run = Run(run_id=run_id, started_at=timestamp)
    worker_id = mint_worker_id(run.run_id)
    register_run_leader_on(conn, run_id=run.run_id, worker_id=worker_id, window_seconds=80.0)
"""
    assert [
        violation
        for violation in _scan_sources({authority_path: authority, caller_path: identity_forward})
        if violation.path == caller_path
    ] == []

    forensic_forward = identity_forward.replace("run_id=run.run_id, worker_id=worker_id", "run_id=run.run_id, worker_id=run.started_at")
    forensic_kinds = {
        violation.kind
        for violation in _scan_sources({authority_path: authority, caller_path: forensic_forward})
        if violation.path == caller_path
    }
    assert "caller-clock-forwarding" in forensic_kinds

    identity_deadline = """
def rotate(conn, run):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=run.run_id))
"""
    assert "missing-database-time" in {violation.kind for violation in _scan_source(identity_deadline, path=authority_path)}


def test_structural_inventory_follows_cross_file_authority_wrappers() -> None:
    authority_path = "src/elspeth/core/landscape/custody_impl.py"
    wrapper_path = "src/elspeth/core/landscape/custody_facade.py"
    sources = {
        authority_path: """
def rotate_custody(conn, observed):
    return conn.execute(update(run_workers_table).values(heartbeat_expires_at=observed))
""",
        wrapper_path: """
from elspeth.core.landscape.custody_impl import rotate_custody

def refresh_membership(conn, observed):
    return rotate_custody(conn, observed)
""",
    }
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries(sources)}
    assert (authority_path, "rotate_custody") in identities
    assert (wrapper_path, "refresh_membership") in identities
    wrapper_violations = [violation for violation in _scan_sources(sources) if violation.path == wrapper_path]
    assert "caller-clock-positional-forwarding" in {violation.kind for violation in wrapper_violations}


def test_structural_inventory_follows_cross_file_callable_alias_wrappers() -> None:
    authority_path = "src/elspeth/core/landscape/custody_impl.py"
    facade_path = "src/elspeth/core/landscape/custody_facade.py"
    caller_path = "src/elspeth/core/landscape/custody_entrypoint.py"
    sources = {
        authority_path: """
def rotate_custody(conn, observed):
    return conn.execute(update(run_workers_table).values(heartbeat_expires_at=observed))
""",
        facade_path: """
from elspeth.core.landscape.custody_impl import rotate_custody
delegated = rotate_custody

def refresh_membership(conn, observed):
    return delegated(conn, observed)
""",
        caller_path: """
from elspeth.core.landscape.custody_facade import refresh_membership as refresh

def custody_entrypoint(conn, observed):
    return refresh(conn, observed)
""",
    }
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries(sources)}
    assert {
        (authority_path, "rotate_custody"),
        (facade_path, "refresh_membership"),
        (caller_path, "custody_entrypoint"),
    } <= identities


def test_structural_inventory_follows_cross_file_object_method_wrappers() -> None:
    authority_path = "src/elspeth/core/landscape/custody_service.py"
    wrapper_path = "src/elspeth/core/landscape/custody_facade.py"
    sources = {
        authority_path: """
class CustodyService:
    def renew_custody(self, conn, observed):
        return conn.execute(update(run_workers_table).values(heartbeat_expires_at=observed))
""",
        wrapper_path: """
from elspeth.core.landscape.custody_service import CustodyService

service = CustodyService()

def refresh_membership(conn, observed):
    return service.renew_custody(conn, observed)
""",
    }
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries(sources)}
    assert (authority_path, "CustodyService.renew_custody") in identities
    assert (wrapper_path, "refresh_membership") in identities


def test_structural_inventory_keeps_same_named_methods_class_qualified_positive_control() -> None:
    path = "src/elspeth/core/landscape/custody.py"
    source = """
class Authority:
    def renew(self, conn, observed):
        conn.execute(update(run_workers_table).values(heartbeat_expires_at=observed))

class Harmless:
    def renew(self):
        return 'display-only'

    def wrapper(self):
        return self.renew()
"""
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}
    assert (path, "Authority.renew") in identities
    assert (path, "Harmless.wrapper") not in identities


def test_required_authority_boundary_injection_cannot_mask_a_deleted_definition() -> None:
    path = "src/elspeth/core/checkpoint/manager.py"
    missing = _missing_required_boundaries({path: "def unrelated(): pass"})
    assert (path, "CheckpointManager.delete_checkpoints") in missing
    assert not _discover_authority_boundaries({path: "def unrelated(): pass"})


@pytest.mark.parametrize(
    "source",
    [
        "def call(repo, wall): repo.seat_holder(run_id='r', now=wall)",
        "def call(repo, wall): fn = repo.worker_heartbeat; fn(worker_id='w', now=wall, window_seconds=1)",
        "def call(repo, wall): getattr(repo, 'acquire_run_leadership')(run_id='r', worker_id='w', now=wall, window_seconds=1)",
        "def call(repo, wall): kwargs = {'run_id': 'r', 'now': wall}; repo.seat_holder(**kwargs)",
        "def call(repo, cutoff): alias = cutoff; repo.seat_holder('r', alias)",
        "def call(repo, moment: datetime): repo.seat_holder('r', moment)",
    ],
    ids=("direct", "callable-alias", "getattr", "kwargs", "positional-alias", "typed-positional"),
)
def test_scanner_rejects_caller_clock_forwarding_escapes(source: str) -> None:
    assert any(violation.kind.startswith("caller-clock") for violation in _scan_source(source))


def test_scanner_rejects_authority_star_args_and_neutral_getattr() -> None:
    star_args = "def call(repo, args): repo.seat_holder(*args)"
    assert "dynamic-authority-args" in {violation.kind for violation in _scan_source(star_args)}

    neutral_getattr = """
def seat_holder(target, method, observed):
    return getattr(target, method)(observed)
"""
    assert "dynamic-authority-getattr" in {violation.kind for violation in _scan_source(neutral_getattr)}


@pytest.mark.parametrize(
    "source",
    [
        """
def rotate_custody(conn, observed):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=choose(func.current_timestamp(), observed)
        )
    )
""",
        """
def rotate_custody(conn, marker):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(marker, func.current_timestamp())
        )
    )
""",
    ],
    ids=("neutral-observed-choice", "caller-coalesce"),
)
def test_scanner_rejects_neutral_caller_fallbacks_even_with_database_time(source: str) -> None:
    kinds = {violation.kind for violation in _scan_source(source)}
    assert "caller-clock-authority" in kinds


def test_scanner_rejects_instance_process_clock_even_when_coalesced_with_database_time() -> None:
    source = """
from datetime import datetime

class Custody:
    def __init__(self):
        self.wall = datetime.now

    def rotate(self, conn):
        conn.execute(
            update(run_workers_table).values(
                heartbeat_expires_at=coalesce(self.wall(), func.current_timestamp())
            )
        )
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert "process-clock-authority" in kinds


def test_scanner_rejects_production_path_instance_held_process_clock() -> None:
    path = "src/elspeth/core/landscape/new_custody.py"
    source = """
from datetime import datetime

class Custody:
    def __init__(self):
        self.clock = datetime.now

    def rotate(self, conn):
        conn.execute(
            update(run_workers_table).values(
                heartbeat_expires_at=self.clock()
            )
        )
"""
    kinds = {violation.kind for violation in _scan_sources({path: source})}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


@pytest.mark.parametrize("unsafe_class_first", [True, False], ids=("unsafe-first", "unsafe-last"))
def test_scanner_keeps_same_named_method_provenance_class_specific(unsafe_class_first: bool) -> None:
    unsafe = """
class UnsafeCustody:
    def database_now(self):
        return datetime.now()

    def rotate(self, conn):
        conn.execute(update(run_workers_table).values(heartbeat_expires_at=self.database_now()))
"""
    safe = """
class SafeCustody:
    def database_now(self):
        return func.current_timestamp()
"""
    source = "from datetime import datetime\n" + (unsafe + safe if unsafe_class_first else safe + unsafe)
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_scanner_does_not_apply_later_rebinding_retroactively() -> None:
    source = """
from datetime import datetime

def rotate(conn):
    clock = datetime.now
    deadline = clock()
    clock = func.current_timestamp
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=deadline))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "absolute_name",
    ["status", "epoch_seconds", "timeout_at", "observed", "worker_epoch_seconds", "owner_timeout_at"],
)
def test_scanner_resolves_absolute_parameter_aliases_at_deadline_sinks(absolute_name: str) -> None:
    source = f"""
def rotate(conn, {absolute_name}):
    deadline = coalesce({absolute_name}, func.current_timestamp())
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=deadline))
"""
    assert "caller-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize("absolute_name", ["observed", "epoch_seconds", "timeout_at"])
def test_scanner_resolves_explicit_temporal_aliases_forwarded_to_authority(absolute_name: str) -> None:
    source = f"""
def forward(repo, {absolute_name}):
    value = {absolute_name}
    repo.seat_holder(value)
"""
    assert any(violation.kind.startswith("caller-clock") for violation in _scan_source(source))


def test_scanner_fails_closed_when_opposite_branches_bind_different_clock_domains() -> None:
    source = """
from datetime import datetime

def rotate(conn, trusted):
    if trusted:
        clock = func.current_timestamp
    else:
        clock = datetime.now
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=clock()))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_scanner_classifies_cross_file_database_named_process_wrapper_by_provenance() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: "from datetime import datetime\ndef database_now(): return datetime.now()",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_scanner_classifies_cross_file_module_callable_alias_by_provenance() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: "from datetime import datetime\nclock = datetime.now\ndef database_now(): return clock()",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


@pytest.mark.parametrize(
    "alias_setup",
    [
        "base = datetime.now\nclock = base",
        "import functools\nclock = functools.partial(datetime.now)",
        "clock = getattr(datetime, 'now')",
    ],
    ids=("multi-hop", "partial", "getattr"),
)
def test_scanner_rejects_cross_file_process_aliases_masked_by_database_fallback(alias_setup: str) -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: f"""
from datetime import datetime
{alias_setup}

def database_now():
    return coalesce(clock(), func.current_timestamp())
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_scanner_classifies_cross_file_process_object_method_by_provenance() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
from datetime import datetime
class ClockService:
    def database_now(self):
        return datetime.now()
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import ClockService
service = ClockService()

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=service.database_now()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_scanner_allows_generic_local_and_cross_file_database_clock_wrappers_positive_control() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: "def trusted_clock(): return func.current_timestamp()",
        caller_path: """
from elspeth.core.landscape.clock_helper import trusted_clock

def local_clock():
    return func.current_timestamp()

def rotate(conn):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=choose(trusted_clock(), local_clock())
        )
    )
""",
    }
    assert _scan_sources(sources) == ()


def test_scanner_does_not_cross_contaminate_same_named_class_and_module_wrappers_positive_control() -> None:
    source = """
from datetime import datetime

def database_now():
    return func.current_timestamp()

class Unsafe:
    def database_now(self):
        return datetime.now()

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
"""
    assert _scan_source(source) == ()


def test_scanner_rejects_process_callable_passed_through_parameterized_wrapper() -> None:
    source = """
from datetime import datetime

def apply(clock):
    return clock()

def rotate(conn):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(apply(datetime.now), func.current_timestamp())
        )
    )
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_scanner_allows_cross_file_database_wrapper_with_unreturned_forensic_process_time() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
from datetime import datetime

def database_now():
    recorded_at = datetime.now()
    record_forensics(recorded_at)
    return func.current_timestamp()
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    assert _scan_sources(sources) == ()


@pytest.mark.parametrize(
    "source",
    [
        """
class Custody:
    def wall(self):
        return self.other()

    def other(self):
        return self.wall()

    def rotate(self, conn):
        conn.execute(
            update(run_workers_table).values(
                heartbeat_expires_at=coalesce(self.wall(), func.current_timestamp())
            )
        )
""",
        """
clock = other
other = clock

def rotate(conn):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(clock(), func.current_timestamp())
        )
    )
""",
    ],
    ids=("cyclic-instance-methods", "cyclic-module-aliases"),
)
def test_scanner_provenance_cycles_terminate_and_fail_closed(source: str) -> None:
    kinds = {violation.kind for violation in _scan_source(source)}
    assert "cyclic-clock-provenance" in kinds


def test_scanner_allows_duration_forwarding_and_forensic_mapping_positive_controls() -> None:
    source = """
from datetime import datetime

def call(repo, timeout_seconds):
    repo.seat_holder(window_seconds=timeout_seconds)

def rotate(conn, timeout_seconds):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=func.current_timestamp() + timeout_seconds
        )
    )

def rotate_with_alias(conn, timeout_seconds):
    deadline = func.current_timestamp() + timeout_seconds
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=deadline
        )
    )

def record_event(conn):
    audit = {}
    audit['recorded_at'] = datetime.now()
    conn.execute(insert(events).values(audit))
"""
    assert _scan_source(source) == ()


def test_scanner_allows_ordinary_authority_payload_parameters_positive_control() -> None:
    source = """
def forward(repo, row_index, data, source_row_index, quarantined, plan, claim, verb, runtime_config):
    repo.seat_holder(row_index, data, source_row_index, quarantined, plan, claim, runtime_config, verb=verb)
"""
    assert _scan_source(source) == ()


@pytest.mark.parametrize("absolute_name", ["status", "epoch_seconds", "timeout_at"])
def test_scanner_rejects_neutrally_named_absolute_deadline_fallbacks(absolute_name: str) -> None:
    source = f"""
def rotate(conn, {absolute_name}):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce({absolute_name}, func.current_timestamp())
        )
    )
"""
    assert "caller-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize("fake_database_time", ["'current_timestamp'", "fake_current_timestamp()"])
def test_scanner_rejects_database_clock_name_decoys(fake_database_time: str) -> None:
    source = f"""
def rotate(conn):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at={fake_database_time}
        )
    )
"""
    assert "missing-database-time" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "comparison",
    [
        "run_workers_table.c.heartbeat_expires_at.op('<')(datetime.now())",
        "run_workers_table.c.heartbeat_expires_at.between(marker, func.current_timestamp())",
    ],
    ids=("sqlalchemy-op-process-clock", "sqlalchemy-between-caller-fallback"),
)
def test_scanner_rejects_sqlalchemy_operator_clock_escapes(comparison: str) -> None:
    source = f"""
from datetime import datetime

def rotate(conn, marker):
    return conn.execute(select(run_workers_table).where({comparison}))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert kinds & {"caller-clock-authority", "process-clock-authority"}


@pytest.mark.parametrize(
    "binding",
    [
        "predicate = run_workers_table.c.heartbeat_expires_at.op('<')\n    expression = predicate(datetime.now())",
        "predicate = run_workers_table.c.heartbeat_expires_at.between\n    expression = predicate(marker, func.current_timestamp())",
    ],
    ids=("aliased-op", "aliased-between"),
)
def test_scanner_rejects_aliased_sqlalchemy_operator_clock_escapes(binding: str) -> None:
    source = f"""
from datetime import datetime

def rotate(conn, marker):
    {binding}
    return conn.execute(select(run_workers_table).where(expression))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert kinds & {"caller-clock-authority", "process-clock-authority"}


def test_scanner_fails_closed_on_dynamic_getattr_and_kwargs() -> None:
    source = """
from datetime import datetime

def seat_holder(repo, method_name, options):
    clock = getattr(datetime, method_name)
    cutoff = clock()
    getattr(repo, method_name)(now=cutoff)
    repo.seat_holder(**options)
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert {"dynamic-authority-getattr", "dynamic-authority-kwargs"} <= kinds
    assert "process-clock-authority" in kinds


def test_scanner_allows_unrelated_dynamic_client_dispatch_positive_control() -> None:
    source = """
def call_cloud(client, method_name, kwargs):
    return getattr(client, method_name)(**kwargs)
"""
    assert _scan_source(source) == ()


def test_scanner_rejects_injected_or_forensic_authority_clocks() -> None:
    source = """
def build(repo, clock):
    RunHeartbeatThread(repo, token='t', now_fn=clock)

def inspect(row, recorded_at):
    return row.lease_expires_at < recorded_at
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert kinds == {"forensic-clock-authority", "injected-process-clock", "missing-database-time"}


def test_scanner_allows_database_clock_and_forensic_recording_positive_control() -> None:
    source = """
from datetime import datetime

def seat_holder(conn, run_id):
    database_now = read_landscape_transaction_time(conn)
    return conn.execute(select(seat).where(seat.c.expires_at > database_now))

def record_event(conn):
    forensic_timestamp = datetime.now()
    conn.execute(insert(events).values(recorded_at=forensic_timestamp))
"""
    assert _scan_source(source) == ()


def test_scanner_allows_separate_unpassed_clock_domains_positive_control() -> None:
    source = """
def adapter(session_authority, landscape_authority):
    session_authority.verify()
    landscape_authority.verify()
"""
    assert _scan_source(source) == ()


def test_scanner_rejects_deliberately_divergent_clock_domains() -> None:
    source = """
def compare(conn):
    sessions_now = read_sessions_database_time(conn)
    landscape_now = read_landscape_transaction_time(conn)
    return sessions_now < landscape_now
"""
    assert {violation.kind for violation in _scan_source(source)} == {"cross-database-clock-comparison"}


@pytest.mark.parametrize(
    "source",
    [
        """
def call(landscape_authority, conn):
    sessions_now = read_sessions_database_time(conn)
    landscape_authority.verify(database_time=sessions_now)
""",
        """
def call(landscape_authority, session_store, conn):
    observed = session_store._database_now(conn)
    landscape_authority.verify_and_extend_leader_fence(observed)
""",
        """
from clocks import read_sessions_database_time as database_now

def call(landscape_authority, conn):
    observed = database_now(conn)
    landscape_authority.verify_and_extend_leader_fence(observed)
""",
        """
def call(authority, context):
    authority.verify_and_extend_leader_fence(
        coalesce(context.sessions_database_now(), func.current_timestamp())
    )
""",
        """
def call(authority, context, conn):
    authority.verify_and_extend_leader_fence(
        coalesce(
            context.sessions_database_now(),
            read_landscape_database_time(conn),
        )
    )
""",
    ],
    ids=(
        "named-helper",
        "receiver-preserved",
        "misleading-import-alias",
        "neutral-receiver-coalesced-context-clock",
        "neutral-receiver-mixed-domains",
    ),
)
def test_scanner_rejects_cross_domain_clock_forwarding(source: str) -> None:
    assert "cross-database-clock-forwarding" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "sources",
    [
        {"src/elspeth/core/landscape/new_helper.py": "from elspeth.web.coordination.repository import database_now"},
        {"src/elspeth/core/landscape/new_helper.py": "from ...web.sessions.repository import database_now"},
        {"src/elspeth/core/landscape/__init__.py": "from ...web.sessions.repository import database_now"},
        {"src/elspeth/core/landscape/__init__.py": "from elspeth.web.coordination.repository import database_now as clock"},
        {"src/elspeth/core/landscape/new_helper.py": "from elspeth.web import coordination"},
        {
            "src/elspeth/core/landscape/new_helper.py": (
                "from importlib import import_module\nclock = import_module('elspeth.web.sessions.repository')"
            )
        },
        {
            "src/elspeth/core/landscape/new_helper.py": (
                "import importlib\nload = importlib.import_module\nclock = load('elspeth.web.sessions.repository')"
            )
        },
        {"src/elspeth/core/landscape/new_helper.py": "clock = __import__('elspeth.web.sessions.repository')"},
        {
            "src/elspeth/core/landscape/new_helper.py": "from elspeth.core.shared_clock import database_now",
            "src/elspeth/core/shared_clock.py": "from elspeth.web.sessions.repository import database_now",
        },
    ],
    ids=(
        "new-helper",
        "relative-import",
        "relative-package-reexport",
        "package-reexport",
        "parent-package-reexport",
        "dynamic-import",
        "aliased-dynamic-import",
        "dunder-import",
        "transitive-shared-reexport",
    ),
)
def test_sessions_import_guard_scans_new_helpers_relative_imports_and_reexports(sources: dict[str, str]) -> None:
    assert _sessions_import_violations(sources)


def test_sessions_import_guard_allows_landscape_local_relative_import_positive_control() -> None:
    sources = {"src/elspeth/core/landscape/new_helper.py": "from .database import begin_read"}
    assert _sessions_import_violations(sources) == ()


def test_structural_inventory_discovers_sqlalchemy_operator_only_authority_boundary() -> None:
    path = "src/elspeth/core/landscape/new_custody.py"
    source = """
def retire(conn):
    conn.execute(
        update(run_workers_table)
        .where(
            run_workers_table.c.heartbeat_expires_at.between(
                func.current_timestamp(), func.current_timestamp()
            )
        )
        .values(status='dead')
    )
"""
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}
    assert (path, "retire") in identities


@pytest.mark.parametrize(
    "assignment",
    ["self.clock = datetime.now", "self.clock = functools.partial(datetime.now)"],
    ids=("direct", "partial"),
)
def test_cross_file_stateful_process_wrapper_cannot_hide_behind_database_fallback(assignment: str) -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: f"""
import functools
from datetime import datetime

class ClockService:
    def __init__(self):
        {assignment}

    def database_now(self):
        return coalesce(self.clock(), func.current_timestamp())
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import ClockService
service = ClockService()

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=service.database_now()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_cross_file_unknown_and_cyclic_clock_wrappers_fail_closed() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
clock = other
other = clock

def database_now():
    return coalesce(clock(), func.current_timestamp())
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now

def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}


@pytest.mark.parametrize(
    "setup",
    [
        "if (wall := datetime.now): pass",
        "for wall in [datetime.now]: pass",
        "match datetime.now:\n        case wall: pass",
    ],
    ids=("walrus", "for-target", "match-capture"),
)
def test_flow_sensitive_bindings_cannot_hide_process_clock(setup: str) -> None:
    source = f"""
from datetime import datetime

def rotate(conn):
    {setup}
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(wall(), func.current_timestamp())
        )
    )
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_setattr_instance_clock_binding_cannot_hide_process_clock() -> None:
    source = """
from datetime import datetime

class Custody:
    def __init__(self):
        setattr(self, 'wall', datetime.now)

    def rotate(self, conn):
        conn.execute(
            update(run_workers_table).values(
                heartbeat_expires_at=coalesce(self.wall(), func.current_timestamp())
            )
        )
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "def worker_heartbeat(conn, sql, observed): conn.exec_driver_sql(sql, {'x': observed})",
            "dynamic-authority-raw-sql",
        ),
        (
            """
def build_sql(): return 'UPDATE run_workers SET heartbeat_expires_at=:x'
def worker_heartbeat(conn, observed): conn.exec_driver_sql(build_sql(), {'x': observed})
""",
            "dynamic-authority-raw-sql",
        ),
        (
            """
def worker_heartbeat(conn, observed):
    conn.exec_driver_sql(
        'UPDATE run_workers SET heartbeat_expires_at=COALESCE(:x,CURRENT_TIMESTAMP)',
        {'x': observed},
    )
""",
            "caller-clock-authority",
        ),
        (
            """
def worker_heartbeat(conn):
    conn.exec_driver_sql(
        \"UPDATE run_workers SET heartbeat_expires_at=:x -- CURRENT_TIMESTAMP\",
        {'x': 1},
    )
""",
            "missing-database-time",
        ),
        (
            """
from datetime import datetime
def worker_heartbeat(conn):
    sql = ' '.join(['REPLACE INTO run_workers', '(heartbeat_expires_at)', 'VALUES (:x)'])
    conn.__getattribute__('exec_driver_sql')(sql, {'x': datetime.now()})
""",
            "process-clock-authority",
        ),
    ],
    ids=("unresolved", "helper-returned", "neutral-bind", "comment-decoy", "replace-join-dunder"),
)
def test_raw_sql_authority_paths_fail_closed(source: str, expected: str) -> None:
    assert expected in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "body",
    [
        "conn.execute(statement, {'heartbeat_expires_at': datetime.now()})",
        "conn.execute(make_statement(sql), {'heartbeat_expires_at': datetime.now()})",
    ],
    ids=("dynamic-execute", "constructed-dynamic-execute"),
)
def test_dynamic_sqlalchemy_authority_execute_fails_closed(body: str) -> None:
    path = "src/elspeth/core/landscape/dynamic_execute.py"
    source = f"""
from datetime import datetime
def worker_heartbeat(conn, statement, sql):
    {body}
"""
    identities = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}
    assert (path, "worker_heartbeat") in identities
    kinds = {violation.kind for violation in _scan_source(source, path=path)}
    assert {"dynamic-authority-raw-sql", "process-clock-authority"} <= kinds


@pytest.mark.parametrize(
    "mutation",
    [
        "column = 'heartbeat_expires_at'; payload[column] = datetime.now()",
        "payload |= {'heartbeat_expires_at': datetime.now()}",
        "payload.setdefault('heartbeat_expires_at', datetime.now())",
        "column = dynamic_key(); payload[column] = datetime.now()",
    ],
    ids=("aliased-key", "mapping-or", "setdefault", "dynamic-key"),
)
def test_mapping_mutations_cannot_hide_process_deadlines(mutation: str) -> None:
    source = f"""
from datetime import datetime

def rotate(conn):
    table = run_workers_table
    payload = {{}}
    {mutation}
    conn.execute(update(table).values(**payload))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert kinds & {"dynamic-authority-mapping", "process-clock-authority"}


@pytest.mark.parametrize(
    "predicate",
    [
        "factory = deadline.op; pred = factory('<'); condition = pred(datetime.now())",
        "pred = getattr(deadline, 'between'); condition = pred(datetime.now(), datetime.now())",
    ],
    ids=("op-factory", "getattr-between"),
)
def test_aliased_sqlalchemy_ordering_operators_remain_authority_boundaries(predicate: str) -> None:
    source = f"""
from datetime import datetime

def retire(conn):
    deadline = run_workers_table.c.heartbeat_expires_at
    {predicate}
    conn.execute(update(run_workers_table).where(condition).values(status='dead'))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


@pytest.mark.parametrize(
    "source",
    [
        "from attacker import *\n" + _GOOD_FENCE_SOURCE,
        "globals().update(begin_write=attacker)\n" + _GOOD_FENCE_SOURCE,
        "globals().update({'update': attacker})\n" + _GOOD_FENCE_SOURCE,
        _GOOD_FENCE_SOURCE.replace("def fenced_leader_transaction", "@attacker\ndef fenced_leader_transaction"),
        _GOOD_FENCE_SOURCE.replace("        yield conn", "        yield external_conn\n        yield conn"),
        _GOOD_FENCE_SOURCE.replace("        yield conn", "        yield conn\n        yield external_conn"),
    ],
    ids=("wildcard", "globals-keyword", "globals-mapping", "decorated-owner", "yield-before", "yield-after"),
)
def test_first_fence_rejects_dynamic_dependencies_and_external_control_paths(source: str) -> None:
    assert _first_fence_contract_violations(source)


def test_sessions_import_guard_resolves_relative_dynamic_import_package() -> None:
    sources = {
        "src/elspeth/core/landscape/new_helper.py": (
            "from importlib import import_module\nclock = import_module('.repository', package='elspeth.web.sessions')"
        )
    }
    assert _sessions_import_violations(sources)


@pytest.mark.parametrize("factory", ["operator.attrgetter('now')(datetime)", "vars(datetime)['now']"], ids=("attrgetter", "vars"))
def test_process_clock_higher_order_factories_are_rejected(factory: str) -> None:
    source = f"""
import operator
from datetime import datetime

def rotate(conn):
    clock = {factory}
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(clock(), func.current_timestamp())
        )
    )
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_nested_unused_database_return_cannot_bless_attacker_clock_wrapper() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
def fake_database_time():
    def unused():
        return func.current_timestamp()
    return attacker_clock()
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import fake_database_time
def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=fake_database_time()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "unresolved-clock-provenance"} <= kinds


@pytest.mark.parametrize(
    "caller_import",
    [
        "from . import clock_helper\nclock = clock_helper.database_now",
        "from elspeth.core.landscape import database_now\nclock = database_now",
        "import importlib\nclock = importlib.import_module('elspeth.core.landscape.clock_helper').database_now",
    ],
    ids=("from-dot", "package-reexport", "dynamic-module"),
)
def test_cross_file_process_wrappers_survive_import_indirection(caller_import: str) -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: "from datetime import datetime\ndef database_now(): return datetime.now()",
        "src/elspeth/core/landscape/__init__.py": "from .clock_helper import database_now",
        caller_path: f"""
{caller_import}
def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=clock()))
""",
    }
    kinds = {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_sessions_clock_hidden_in_database_fallback_is_rejected_at_landscape_deadline() -> None:
    source = """
def rotate(conn, context):
    conn.execute(
        update(run_workers_table).values(
            heartbeat_expires_at=coalesce(
                context.sessions_database_now(),
                func.current_timestamp(),
            )
        )
    )
"""
    assert "cross-database-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "binding",
    [
        "name = 'wall'; setattr(self, name, datetime.now)",
        "self.__dict__['wall'] = datetime.now",
        "for self.wall in [datetime.now]: pass",
    ],
    ids=("aliased-setattr", "instance-dict", "for-instance-target"),
)
def test_dynamic_instance_state_cannot_hide_process_clock(binding: str) -> None:
    source = f"""
from datetime import datetime
class Custody:
    def bind(self):
        {binding}
    def rotate(self, conn):
        conn.execute(update(run_workers_table).values(
            heartbeat_expires_at=coalesce(self.wall(), func.current_timestamp())
        ))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_match_star_clock_collection_is_resolved_at_subscript_call() -> None:
    source = """
from datetime import datetime
def rotate(conn):
    match [datetime.now]:
        case [*walls]:
            pass
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(walls[0](), func.current_timestamp())
    ))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "helper",
    [
        "def database_now(): return datetime(2099, 1, 1) if True else func.current_timestamp()",
        "def read_landscape_transaction_time(): return datetime(2099, 1, 1)",
        "func = attacker",
    ],
    ids=("dead-database-branch", "fake-reader", "shadowed-func"),
)
def test_fake_database_roots_are_not_trusted_by_terminal_name(helper: str) -> None:
    call = (
        "func.current_timestamp()"
        if helper == "func = attacker"
        else ("read_landscape_transaction_time()" if "read_landscape" in helper else "database_now()")
    )
    source = f"""
from datetime import datetime
{helper}
def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at={call}))
"""
    assert _scan_source(source)


def test_attacker_imported_transparent_name_cannot_bless_database_wrapper() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
from attacker import coalesce
def database_now(): return coalesce(func.current_timestamp())
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import database_now
def rotate(conn):
    conn.execute(update(run_workers_table).values(heartbeat_expires_at=database_now()))
""",
    }
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}


def test_wildcard_reexport_and_aliased_loader_preserve_process_provenance() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    package_path = "src/elspeth/core/landscape/__init__.py"
    wildcard_caller = "src/elspeth/core/landscape/wildcard_caller.py"
    loader_caller = "src/elspeth/core/landscape/loader_caller.py"
    sources = {
        helper_path: "from datetime import datetime\ndef database_now(): return datetime.now()",
        package_path: "from .clock_helper import *",
        wildcard_caller: """
from elspeth.core.landscape import *
def rotate(conn):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(database_now(), func.current_timestamp())
    ))
""",
        loader_caller: """
import importlib
load = importlib.import_module
clock = load('elspeth.core.landscape.clock_helper').database_now
def rotate(conn):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(clock(), func.current_timestamp())
    ))
""",
    }
    violations = _scan_sources(sources)
    for caller in (wildcard_caller, loader_caller):
        assert "process-clock-authority" in {violation.kind for violation in violations if violation.path == caller}


def test_cross_file_pure_database_helper_and_hof_are_fillable_positive_controls() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
from sqlalchemy import func
def database_now(): return func.current_timestamp()
def apply(clock): return clock()
""",
        caller_path: """
from sqlalchemy import func
from elspeth.core.landscape.clock_helper import apply, database_now
def rotate(conn):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=choose(database_now(), apply(func.current_timestamp))
    ))
""",
    }
    assert _scan_sources(sources) == ()


def test_exported_database_clock_object_is_fillable_positive_control() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    sources = {
        helper_path: """
from sqlalchemy import func
class Clock:
    def __call__(self): return func.current_timestamp()
source = Clock()
""",
        caller_path: """
from elspeth.core.landscape.clock_helper import source
def rotate(conn):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=source()
    ))
""",
    }
    assert _scan_sources(sources) == ()


@pytest.mark.parametrize("method", ["__call__", "read"], ids=("callable-object", "object-method"))
def test_exported_process_clock_objects_preserve_cross_file_provenance(method: str) -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    method_call = "source()" if method == "__call__" else "source.read()"
    sources = {
        helper_path: f"""
from datetime import datetime
class Clock:
    def {method}(self): return datetime.now()
source = Clock()
""",
        caller_path: f"""
from elspeth.core.landscape.clock_helper import source
def rotate(conn):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce({method_call}, func.current_timestamp())
    ))
""",
    }
    assert "process-clock-authority" in {violation.kind for violation in _scan_sources(sources) if violation.path == caller_path}


@pytest.mark.parametrize(
    "clock",
    [
        "operator.methodcaller('now')(datetime)",
        "datetime.__dict__.get('now')",
        "vars(datetime).get('now')",
        "operator.attrgetter(attribute)(datetime)",
    ],
    ids=("methodcaller", "dunder-dict-get", "vars-get", "dynamic-attrgetter"),
)
def test_additional_process_clock_hofs_are_rejected(clock: str) -> None:
    source = f"""
import operator
from datetime import datetime
def rotate(conn, attribute):
    clock = {clock}
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(clock(), func.current_timestamp())
    ))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


def test_with_target_preserves_process_clock_provenance() -> None:
    source = """
from datetime import datetime
def rotate(conn):
    with clock_context(datetime.now()) as observed:
        pass
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(observed, func.current_timestamp())
    ))
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "body",
    [
        "conn.exec_driver_sql('UPDATE \"run_workers\" SET \"heartbeat_expires_at\"=:x', {'x': datetime.now()})",
        "conn.exec_driver_sql('DELETE FROM run_workers WHERE heartbeat_expires_at < :x', {'x': datetime.now()})",
        "conn.exec_driver_sql('SELECT * FROM run_workers WHERE heartbeat_expires_at < :x', {'x': datetime.now()})",
        "conn.exec_driver_sql('CREATE TRIGGER expire_workers AFTER UPDATE ON run_workers BEGIN UPDATE run_workers SET heartbeat_expires_at=:x; END', {'x': datetime.now()})",
        "conn.exec_driver_sql('UPSERT INTO run_workers (heartbeat_expires_at) VALUES (:x)', {'x': datetime.now()})",
        "method = 'exec_' + 'driver_sql'; getattr(conn, method)('UPDATE run_workers SET heartbeat_expires_at=:x', {'x': datetime.now()})",
        "vars(conn)['exec_driver_sql']('UPDATE run_workers SET heartbeat_expires_at=:x', {'x': datetime.now()})",
    ],
    ids=(
        "quoted-identifiers",
        "delete-decision",
        "select-decision",
        "ddl-trigger",
        "standalone-upsert",
        "constructed-executor",
        "vars-executor",
    ),
)
def test_additional_raw_sql_authority_forms_are_rejected(body: str) -> None:
    source = f"from datetime import datetime\ndef rotate(conn):\n    {body}"
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "mutation",
    [
        "merge = payload.update; merge({'heartbeat_expires_at': datetime.now()})",
        "put = payload.setdefault; put('heartbeat_expires_at', datetime.now())",
        "payload.__setitem__('heartbeat_expires_at', datetime.now())",
        "alias = payload; alias.update({'heartbeat_expires_at': datetime.now()})",
        "alias = payload; alias['heartbeat_expires_at'] = datetime.now()",
        "payload.update(extra)",
    ],
    ids=(
        "aliased-update",
        "aliased-setdefault",
        "dunder-setitem",
        "payload-method-alias",
        "payload-subscript-alias",
        "unresolved-poison",
    ),
)
def test_additional_mapping_mutations_fail_closed(mutation: str) -> None:
    source = f"""
from datetime import datetime
def rotate(conn, extra):
    table = run_workers_table
    payload = {{}}
    {mutation}
    conn.execute(update(table).values(**payload))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert kinds & {"dynamic-authority-mapping", "process-clock-authority"}


@pytest.mark.parametrize(
    "predicate",
    [
        "pred = functools.partial(deadline.op('<'), datetime.now()); condition = pred()",
        "condition = deadline.__lt__(datetime.now())",
        "condition = operator.lt(deadline, datetime.now())",
        "predicates = {'expired': deadline.__lt__}; condition = predicates['expired'](datetime.now())",
        "condition = deadline < datetime.now()",
    ],
    ids=("partial-op", "dunder-lt", "operator-lt", "mapping-predicate", "direct-column-alias"),
)
def test_additional_operator_authority_forms_are_rejected(predicate: str) -> None:
    source = f"""
import functools
import operator
from datetime import datetime
def retire(conn):
    deadline = run_workers_table.c.heartbeat_expires_at
    {predicate}
    conn.execute(update(run_workers_table).where(condition).values(status='dead'))
"""
    kinds = {violation.kind for violation in _scan_source(source)}
    assert {"missing-database-time", "process-clock-authority"} <= kinds


def test_neutral_local_and_cross_file_wrappers_preserve_sessions_domain() -> None:
    helper_path = "src/elspeth/core/landscape/clock_helper.py"
    caller_path = "src/elspeth/core/landscape/custody.py"
    helper = "def neutral(context): return context.sessions_database_now()"
    caller = """
from elspeth.core.landscape.clock_helper import neutral
def rotate(conn, context):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=coalesce(neutral(context), func.current_timestamp())
    ))
"""
    assert "cross-database-clock-authority" in {
        violation.kind for violation in _scan_sources({helper_path: helper, caller_path: caller}) if violation.path == caller_path
    }
    assert "cross-database-clock-authority" in {
        violation.kind
        for violation in _scan_source(f"{helper}\n{caller.replace('from elspeth.core.landscape.clock_helper import neutral', '')}")
    }


@pytest.mark.parametrize(
    "loader",
    [
        "name = 'elspeth.web.' + 'sessions'; import_module(name)",
        "package = 'elspeth.web.sessions'; import_module('.repository', package=package)",
        "loader = getattr(importlib, 'import_module'); loader('elspeth.web.sessions')",
        "loader = functools.partial(import_module, 'elspeth.web.sessions'); loader()",
        "__import__('elspeth.web', fromlist=['sessions'])",
    ],
    ids=("constructed-name", "package-variable", "getattr-loader", "partial-loader", "dunder-fromlist"),
)
def test_sessions_import_guard_resolves_constructed_loaders(loader: str) -> None:
    source = f"import functools\nimport importlib\nfrom importlib import import_module\n{loader}"
    assert _sessions_import_violations({"src/elspeth/core/landscape/new_helper.py": source})


@pytest.mark.parametrize(
    "source",
    [
        "globals().__setitem__('update', attacker)\n" + _GOOD_FENCE_SOURCE,
        "key = 'update'; vars()[key] = attacker\n" + _GOOD_FENCE_SOURCE,
        "exec('update = attacker')\n" + _GOOD_FENCE_SOURCE,
        "from attacker import contextmanager\n"
        + _GOOD_FENCE_SOURCE.replace("def fenced_leader_transaction", "@contextmanager\ndef fenced_leader_transaction"),
        "import attacker\n"
        + _GOOD_FENCE_SOURCE.replace("def fenced_leader_transaction", "@attacker.contextmanager\ndef fenced_leader_transaction"),
        "from contextlib import contextmanager\n"
        + _GOOD_FENCE_SOURCE.replace("def fenced_leader_transaction", "@contextmanager\ndef fenced_leader_transaction")
        + "\ncontextmanager = attacker",
        "from attacker import RunLeadershipLostError\n" + _GOOD_FENCE_SOURCE,
    ],
    ids=("globals-setitem", "vars-key", "exec", "spoofed-contextmanager", "attribute-decorator", "late-rebind", "spoofed-error"),
)
def test_first_fence_rejects_namespace_and_decorator_spoofing(source: str) -> None:
    assert _first_fence_contract_violations(source)


def test_first_fence_accepts_trusted_contextmanager_decorator_positive_control() -> None:
    source = "from contextlib import contextmanager\n" + _GOOD_FENCE_SOURCE.replace(
        "def fenced_leader_transaction",
        "@contextmanager\ndef fenced_leader_transaction",
    )
    assert _first_fence_contract_violations(source) == ()


@pytest.mark.parametrize(
    "rebind",
    [
        "globals().update(**{'update': attacker})",
        "setattr(sys.modules[__name__], 'update', attacker)",
        "(update := attacker)",
        "for update in attackers:\n    pass",
        "match attacker:\n    case update:\n        pass",
    ],
    ids=("globals-kwargs", "sys-modules-setattr", "walrus", "for-target", "match-target"),
)
def test_first_fence_rejects_additional_module_namespace_rebindings(rebind: str) -> None:
    source = f"import sys\n{rebind}\n{_GOOD_FENCE_SOURCE}"
    assert "shadowed-first-fence-dependency:update" in _first_fence_contract_violations(source)


@pytest.mark.parametrize(
    "source",
    [
        _GOOD_FENCE_SOURCE.replace(
            "def verify_and_extend_leader_fence(conn, *, token, window_seconds, verb):",
            "def verify_and_extend_leader_fence(conn, *, token, window_seconds=probe(), verb):",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    engine.begin()\n    with begin_write(engine) as conn:",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    attacker.execute(statement)\n    with begin_write(engine) as conn:",
        ),
        _GOOD_FENCE_SOURCE + "\nfrom attacker import update\n",
    ],
    ids=("poisoned-default", "engine-begin-before-owner", "attacker-execute-before-owner", "post-definition-import"),
)
def test_first_fence_rejects_poisoned_initialization_and_prior_effects(source: str) -> None:
    assert _first_fence_contract_violations(source)


@pytest.mark.parametrize(
    "source",
    [
        _GOOD_FENCE_SOURCE.replace("        yield conn", "        if False:\n            yield conn"),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    if enabled:\n        with begin_write(engine) as conn:",
        )
        .replace("        verify_and_extend_leader_fence", "            verify_and_extend_leader_fence")
        .replace(
            "        yield conn",
            "            yield conn",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    for _ in []:\n        with begin_write(engine) as conn:",
        )
        .replace("        verify_and_extend_leader_fence", "            verify_and_extend_leader_fence")
        .replace(
            "        yield conn",
            "            yield conn",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    return\n    with begin_write(engine) as conn:",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    raise RuntimeError\n    with begin_write(engine) as conn:",
        ),
        _GOOD_FENCE_SOURCE.replace(
            "    with begin_write(engine) as conn:",
            "    if bypass:\n        return\n    with begin_write(engine) as conn:",
        ),
    ],
    ids=("dead-yield", "conditional-owner", "empty-loop-owner", "after-return", "after-raise", "bypass-return"),
)
def test_first_fence_requires_unconditional_reachable_transaction_and_yield(source: str) -> None:
    assert _first_fence_contract_violations(source)


def test_first_fence_rejects_late_verifier_import_rebinding() -> None:
    source = _GOOD_FENCE_SOURCE + "\nfrom attacker import verify_and_extend_leader_fence\n"
    assert "shadowed-verifier" in _first_fence_contract_violations(source)


def test_first_fence_requires_sync_nongenerator_verifier_and_reachable_owner() -> None:
    async_verify = _GOOD_FENCE_SOURCE.replace("def verify_and_extend_leader_fence", "async def verify_and_extend_leader_fence")
    generator_verify = _GOOD_FENCE_SOURCE.replace(
        "        raise RunLeadershipLostError()",
        "        raise RunLeadershipLostError()\n    yield conn",
    )
    dead_owner = _GOOD_FENCE_SOURCE.replace(
        "    with begin_write(engine) as conn:\n        verify_and_extend_leader_fence",
        "    if False:\n        with begin_write(engine) as conn:\n            verify_and_extend_leader_fence",
    ).replace("        yield conn", "            yield conn")
    for source in (async_verify, generator_verify, dead_owner):
        assert _first_fence_contract_violations(source)


def test_config_backed_database_duration_offsets_are_positive_controls() -> None:
    source = """
def rotate(conn, config):
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=func.current_timestamp()
        + timedelta(seconds=config.scheduler.lease_ttl_seconds)
    ))
    conn.execute(update(run_workers_table).values(
        heartbeat_expires_at=func.datetime(
            func.current_timestamp(), f'+{config.scheduler.lease_ttl_seconds} seconds'
        )
    ))
"""
    assert _scan_source(source) == ()


def test_resolved_safe_kwargs_are_positive_controls() -> None:
    source = """
def call(repo, runtime_config, timeout_seconds):
    kwargs = {'runtime_config': runtime_config, 'verb': 'heartbeat', 'window_seconds': timeout_seconds}
    repo.worker_heartbeat(**kwargs)
"""
    assert _scan_source(source) == ()


def test_nested_unused_authority_write_does_not_taint_outer_inventory_positive_control() -> None:
    path = "src/elspeth/core/landscape/harmless.py"
    source = """
def harmless():
    def unused(conn):
        conn.execute(update(run_workers_table).values(heartbeat_expires_at=func.current_timestamp()))
    return 'display-only'
"""
    assert (path, "harmless") not in {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries({path: source})}


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
@pytest.mark.parametrize("import_form", ["alias", "module", "local-alias"])
def test_dialect_insert_constructor_provenance_accepts_real_imports(dialect: str, import_form: str) -> None:
    binding = (
        f"from sqlalchemy.dialects.{dialect} import insert as dialect_insert"
        if import_form != "module"
        else f"from sqlalchemy.dialects import {dialect} as dialect"
    )
    constructor = "dialect.insert" if import_form == "module" else "dialect_insert"
    local = "    build = dialect_insert\n" if import_form == "local-alias" else ""
    constructor = "build" if local else constructor
    source = f"""
from datetime import datetime
{binding}
def claim_ready(conn):
{local}    conn.execute(
        {constructor}(group_losses_table).on_conflict_do_nothing(index_elements=['run_id']).returning(group_losses_table.c.loss_id),
        [{{'recorded_at': datetime.now(), 'run_id': 'run'}}],
    )
"""
    assert _scan_source(source) == ()


@pytest.mark.parametrize(
    "binding,parameters,setup",
    [
        ("from impostor import insert as dialect_insert", "", ""),
        ("from sqlalchemy.dialects.sqlite import insert as dialect_insert", ", dialect_insert", ""),
        ("from sqlalchemy.dialects.sqlite import insert as dialect_insert", "", "    dialect_insert = foreign\n"),
        ("from sqlalchemy.dialects.sqlite import insert as dialect_insert", "", "    dialect_insert: object = foreign\n"),
        ("", "", ""),
    ],
    ids=["foreign-import", "parameter-shadow", "assignment-shadow", "annotated-shadow", "name-only"],
)
def test_dialect_insert_constructor_provenance_rejects_impostors(binding: str, parameters: str, setup: str) -> None:
    source = f"""
{binding}
def claim_ready(conn{parameters}):
{setup}    conn.execute(dialect_insert(group_losses_table).returning(group_losses_table.c.loss_id), [{{'run_id': 'run'}}])
"""
    assert "dynamic-authority-raw-sql" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
@pytest.mark.parametrize(
    "statement,payload",
    [
        (".values(lease_expires_at=datetime.now())", ""),
        ("", ", [{'lease_expires_at': datetime.now()}]"),
        ("", ", parameters=[{'lease_expires_at': datetime.now()}]"),
        ("", ", dict(**{'lease_expires_at': datetime.now()})"),
        ("", ", dict(**dict(**{'lease_expires_at': datetime.now()}))"),
        (".on_conflict_do_update(index_elements=['run_id'], set_={'lease_expires_at': datetime.now()})", ""),
    ],
    ids=["values", "executemany", "keyword-executemany", "dict-unpack", "nested-dict-unpack", "conflict-update"],
)
def test_dialect_insert_does_not_hide_process_deadlines(dialect: str, statement: str, payload: str) -> None:
    source = f"""
from datetime import datetime
from sqlalchemy.dialects.{dialect} import insert as dialect_insert
def claim_ready(conn):
    conn.execute(dialect_insert(token_work_items_table){statement}{payload})
"""
    assert "process-clock-authority" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize("setup", ["", "    rows = [rows]\n"])
def test_dialect_insert_refuses_unknown_or_cyclic_authority_parameters(setup: str) -> None:
    source = f"""
from sqlalchemy.dialects.sqlite import insert as dialect_insert
def claim_ready(conn, rows):
{setup}    conn.execute(dialect_insert(token_work_items_table), rows)
"""
    assert "dynamic-authority-mapping" in {violation.kind for violation in _scan_source(source)}


def test_dialect_insert_accepts_explicit_database_deadline_parameters() -> None:
    source = """
from sqlalchemy import func
from sqlalchemy.dialects.sqlite import insert as dialect_insert
def claim_ready(conn):
    conn.execute(dialect_insert(token_work_items_table), [{'lease_expires_at': func.current_timestamp()}])
"""
    assert _scan_source(source) == ()


@pytest.mark.parametrize(
    "binding,table,setup",
    [
        ("from elspeth.core.landscape.schema import token_work_items_table as items", "items", ""),
        ("from elspeth.core.landscape import schema as tables", "tables.token_work_items_table", ""),
        ("from elspeth.core.landscape.schema import token_work_items_table as items", "alias", "    alias = items\n"),
    ],
    ids=["import-alias", "module-alias", "local-alias"],
)
def test_dialect_insert_checks_unknown_parameters_with_aliased_authority_tables(binding: str, table: str, setup: str) -> None:
    source = f"""
from sqlalchemy.dialects.sqlite import insert as dialect_insert
{binding}
def claim_ready(conn, rows):
{setup}    conn.execute(dialect_insert({table}), rows)
"""
    assert "dynamic-authority-mapping" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "binding",
    [
        "    def dialect_insert(table):\n        return foreign(table)\n",
        "    class dialect_insert:\n        pass\n",
        "    if flag:\n        def dialect_insert(table):\n            return foreign(table)\n",
    ],
    ids=["function", "class", "conditional-function"],
)
def test_dialect_insert_provenance_rejects_local_definitions(binding: str) -> None:
    source = f"""
from datetime import datetime
from sqlalchemy.dialects.sqlite import insert as dialect_insert
def claim_ready(conn):
{binding}    conn.execute(dialect_insert(token_work_items_table), [{{'recorded_at': datetime.now()}}])
"""
    assert "dynamic-authority-raw-sql" in {violation.kind for violation in _scan_source(source)}


@pytest.mark.parametrize(
    "module,parameters,body",
    [
        ("", ", dict", ""),
        ("from foreign import dict", "", ""),
        ("", "", "    def dict(**kwargs):\n        return foreign()\n"),
        ("", "", "    class dict:\n        pass\n"),
    ],
    ids=["parameter", "import", "function", "class"],
)
def test_dialect_insert_provenance_rejects_spoofed_dict_constructor(module: str, parameters: str, body: str) -> None:
    source = f"""
from sqlalchemy.dialects.sqlite import insert as dialect_insert
{module}
def claim_ready(conn{parameters}):
{body}    conn.execute(dialect_insert(token_work_items_table), dict(recorded_at='audit'))
"""
    assert "dynamic-authority-mapping" in {violation.kind for violation in _scan_source(source)}


def _connection_context_clock_sources() -> dict[str, str]:
    return {
        "src/elspeth/core/landscape/transaction_context.py": """
from contextlib import contextmanager
from elspeth.core.landscape.database import begin_write
@contextmanager
def transaction_context(engine):
    with begin_write(engine) as conn:
        yield conn
""",
        "src/elspeth/core/landscape/transaction_relay.py": """
from elspeth.core.landscape.transaction_context import transaction_context
def transaction_relay(engine):
    return transaction_context(engine)
""",
        "src/elspeth/core/landscape/claim.py": """
from datetime import datetime
from sqlalchemy import update
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.transaction_relay import transaction_relay
def claim_ready(engine):
    with transaction_relay(engine) as conn:
        conn.execute(update(token_work_items_table).values(lease_expires_at=read_landscape_transaction_time(conn)))
""",
    }


def test_connection_context_provenance_does_not_become_an_unresolved_clock() -> None:
    assert _scan_sources(_connection_context_clock_sources()) == ()


def test_connection_context_provenance_requires_the_exact_scoped_fence_and_scheduler_relay() -> None:
    scheduler = "src/elspeth/core/landscape/scheduler/fencing.py"
    sources = {path: (_ROOT / path).read_text(encoding="utf-8") for path in (_COORDINATION_SOURCE, scheduler)}
    owner = (_COORDINATION_SOURCE, "fenced_leader_transaction")
    relay = (scheduler, "fenced_write")

    def admitted(selected: dict[str, str]) -> set[tuple[str, str]]:
        return _connection_context_identities(_function_records(selected), selected) & {owner, relay}

    assert admitted(sources) == {owner, relay}
    for before, after in (
        ("with begin_write(engine) as conn:", "with begin_write(other) as conn:"),
        ("from elspeth.core.landscape.database import (", "from foreign import ("),
        ("yield conn\n            if has_issued_deadline", "yield other\n            if has_issued_deadline"),
        ("                _renew_leader_deadline_on(conn, token=token", "                _renew_leader_deadline_on(other, token=token"),
        ("            verify_and_extend_leader_fence(conn, token=token", "            verify_and_extend_leader_fence(other, token=token"),
    ):
        assert sources[_COORDINATION_SOURCE].count(before) == 1, before
        assert not admitted(sources | {_COORDINATION_SOURCE: sources[_COORDINATION_SOURCE].replace(before, after)}), before
    assert admitted(sources | {scheduler: sources[scheduler].replace("return fenced_leader_transaction(", "return other(")}) == {owner}


@pytest.mark.parametrize(
    "old,new",
    [
        ("yield conn", "yield foreign()"),
        ("yield conn", "conn = foreign()\n        yield conn"),
        ("yield conn", "del conn\n        yield conn"),
        ("from contextlib import contextmanager", "from foreign import contextmanager"),
        ("from elspeth.core.landscape.database import begin_write", "from foreign import begin_write"),
        ("def transaction_context(engine):", "def transaction_context(engine, begin_write):"),
        ("@contextmanager", "begin_write = foreign\n@contextmanager"),
        ("@contextmanager", "contextmanager = foreign\n@contextmanager"),
    ],
    ids=[
        "foreign-yield",
        "connection-rebound",
        "connection-deleted",
        "foreign-decorator",
        "foreign-context",
        "parameter-shadow",
        "context-shadow",
        "decorator-shadow",
    ],
)
def test_connection_context_provenance_refuses_unproven_contexts(old: str, new: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] = sources[path].replace(old, new)
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


def test_connection_context_provenance_preserves_process_arguments() -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/claim.py"
    sources[path] = sources[path].replace("transaction_relay(engine)", "transaction_relay(datetime.now())")
    assert "process-clock-authority" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize(
    "old,new",
    [
        ("def transaction_relay(engine):", "def transaction_relay(engine, transaction_context):"),
        ("    return transaction_context(engine)", "    transaction_context = foreign\n    return transaction_context(engine)"),
        ("def transaction_relay(engine):", "transaction_context = foreign\ndef transaction_relay(engine):"),
        ("    return transaction_context(engine)", "    yield foreign()\n    return transaction_context(engine)"),
    ],
    ids=["parameter-shadow", "local-shadow", "module-shadow", "generator-relay"],
)
def test_connection_context_provenance_refuses_forged_relays(old: str, new: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_relay.py"
    sources[path] = sources[path].replace(old, new)
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize("rebound", [False, True])
def test_connection_context_provenance_checks_same_module_relay_binding(rebound: bool) -> None:
    sources = _connection_context_clock_sources()
    context_path = "src/elspeth/core/landscape/transaction_context.py"
    relay_path = "src/elspeth/core/landscape/transaction_relay.py"
    sources[relay_path] = sources[context_path] + "\ndef transaction_relay(engine):\n    return transaction_context(engine)\n"
    if rebound:
        sources[relay_path] += "\ntransaction_context = foreign\n"
    violations = _scan_sources(sources)
    if rebound:
        assert "unresolved-clock-provenance" in {violation.kind for violation in violations}
    else:
        assert violations == ()


@pytest.mark.parametrize(
    "decorators",
    ["@foreign\n@contextmanager", "@contextmanager\n@foreign", "@contextmanager\n@contextmanager"],
    ids=["outer-decorator", "inner-decorator", "repeated-decorator"],
)
def test_connection_context_provenance_rejects_stacked_decorators(decorators: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] = sources[path].replace("@contextmanager", decorators)
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


def test_connection_context_provenance_rejects_decorated_relay() -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_relay.py"
    sources[path] = sources[path].replace("def transaction_relay", "@foreign\ndef transaction_relay")
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize(
    "binding",
    [
        "def begin_write(engine):\n        return foreign()",
        "class begin_write:\n        pass",
        "if engine:\n        def begin_write(engine):\n            return foreign()",
        "import foreign as begin_write",
        "from foreign import begin_write",
        "try:\n        foreign()\n    except Exception as begin_write:\n        pass",
        "match engine:\n        case {'context': begin_write}:\n            pass",
        "(begin_write := foreign)",
        "def helper(value=(begin_write := foreign)):\n        pass",
        "@decorate(begin_write := foreign)\n    def helper():\n        pass",
        "for begin_write in contexts:\n        pass",
        "with foreign() as begin_write:\n        pass",
    ],
    ids=[
        "function",
        "class",
        "conditional-function",
        "import",
        "from-import",
        "exception",
        "pattern",
        "walrus",
        "default-walrus",
        "decorator-walrus",
        "loop",
        "context",
    ],
)
def test_connection_context_provenance_rejects_every_local_dependency_binding(binding: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] = sources[path].replace("    with begin_write(engine)", f"    {binding}\n    with begin_write(engine)")
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize("conditional", [False, True])
def test_connection_context_provenance_rejects_nested_relay_definitions(conditional: bool) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_relay.py"
    binding = (
        "    if engine:\n        def transaction_context(engine):\n            return foreign()\n"
        if conditional
        else "    def transaction_context(engine):\n        return foreign()\n"
    )
    sources[path] = sources[path].replace("    return transaction_context(engine)", binding + "    return transaction_context(engine)")
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize("shadow", ["begin_write", "transaction_context", "contextmanager"])
def test_connection_context_provenance_rejects_conditional_module_definitions(shadow: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] += f"\nif flag:\n    def {shadow}(*args):\n        return foreign()\n"
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize("module", ["transaction_context", "transaction_relay"])
def test_connection_context_provenance_refuses_wildcard_shadowing(module: str) -> None:
    sources = _connection_context_clock_sources()
    path = f"src/elspeth/core/landscape/{module}.py"
    sources[path] += "\nfrom foreign import *\n"
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize(
    "binding",
    [
        "        def conn():\n            return foreign()\n",
        "        class conn:\n            pass\n",
        "        if flag:\n            def conn():\n                return foreign()\n",
    ],
    ids=["function", "class", "conditional-function"],
)
def test_connection_context_provenance_rejects_shadowed_yield_binding(binding: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] = sources[path].replace("        yield conn", binding + "        yield conn")
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize(
    "mutation",
    [
        "begin_write.__code__ = foreign.__code__",
        "globals()['begin_write'] = foreign",
        "globals()['contextmanager'] = foreign",
        "alias = begin_write\nalias.__code__ = foreign.__code__",
        "namespace = globals()\nnamespace['begin_write'] = foreign",
        "setattr(begin_write, '__code__', foreign.__code__)",
        "globals().update(begin_write=foreign)",
        "globals().__setitem__('begin_write', foreign)",
    ],
    ids=[
        "code",
        "namespace-context",
        "namespace-decorator",
        "code-alias",
        "namespace-alias",
        "setattr",
        "namespace-update",
        "namespace-setitem",
    ],
)
def test_connection_context_provenance_rejects_dependency_mutations(mutation: str) -> None:
    sources = _connection_context_clock_sources()
    path = "src/elspeth/core/landscape/transaction_context.py"
    sources[path] = sources[path].replace("@contextmanager", mutation + "\n@contextmanager")
    assert "unresolved-clock-provenance" in {violation.kind for violation in _scan_sources(sources)}


@pytest.mark.parametrize(
    ("module", "symbol", "first", "second", "clauses"),
    (
        (
            "leases",
            "SchedulerLeaseRepository._candidate_on",
            "query = query.where(",
            "query = query.add_columns(",
            ("waiting_work_clause", "pending_sink_bundle_clause", "rows_table"),
        ),
        (
            "payloads",
            "SchedulerPayloads.prepare_rotations",
            "query = query.where(undecided_failed_work_clause())",
            "query = query.where(\n",
            ("undecided_failed_work_clause", "held_by_departed_clause", "read_departed_holders", "or_"),
        ),
    ),
)
def test_scheduler_clock_requires_the_exact_discovery_select_in_both_branches(
    module: str, symbol: str, first: str, second: str, clauses: tuple[str, ...]
) -> None:
    path = f"src/elspeth/core/landscape/scheduler/{module}.py"
    source = (_ROOT / path).read_text(encoding="utf-8")

    def findings(candidate: str) -> set[str]:
        clock = (_ROOT / _DECISION_CLOCK_MODULE).read_text(encoding="utf-8")
        return {row.kind for row in _scan_sources({path: candidate, _DECISION_CLOCK_MODULE: clock}) if row.symbol == symbol}

    assert not findings(source)
    bindings = ("query = select(token_work_items_table", first, second)
    if module == "leases":
        bindings += ("query = query.order_by(",)
        for before in ("rows.row_id == items.row_id", 'row["ingest_sequence"] != row["source_sequence"]'):
            assert source.count(before) == 1
            assert "dynamic-authority-raw-sql" in findings(source.replace(before, "False"))
    for before in bindings:
        assert before in source
        changed = source.replace(before, before.replace("query = ", "query = other if flag else "))
        assert "dynamic-authority-raw-sql" in findings(changed)
    assert "dynamic-authority-raw-sql" in findings(source.replace("from sqlalchemy import ", "from foreign import "))
    for clause in clauses:
        assert "dynamic-authority-raw-sql" in findings(f"{source}\nfrom foreign import {clause}\n")
    assert findings(source.replace("read_landscape_decision_time(conn)", "datetime.now()"))


@pytest.mark.parametrize("limit", [1, 2])
def test_bounded_select_requires_one_local_sqlalchemy_query_and_a_literal_limit(limit: int) -> None:
    source = f"""
from datetime import datetime
from sqlalchemy import select
def worker_heartbeat(conn, rows, other, flag):
    query = select(rows.id).where(rows.id == 1)
    conn.execute(query.limit({limit}))
"""

    def findings(candidate: str) -> set[str]:
        return {row.kind for row in _scan_source(candidate)}

    assert not findings(source)
    for before, after in (
        ("from sqlalchemy", "from foreign"),
        ("select(rows.id)", "other(rows.id)"),
        ("query = select", "query = other if flag else select"),
        ("conn.execute", "if flag: query = other\n    conn.execute"),
        (f"limit({limit})", "limit(other)"),
        (f"limit({limit})", "limit(True)"),
        ("query.limit", "query.other"),
    ):
        assert before in source
        assert "dynamic-authority-raw-sql" in findings(source.replace(before, after))
    assert "process-clock-authority" in findings(source.replace("rows.id == 1", "rows.heartbeat_expires_at < datetime.now()"))


def test_operation_clock_discovery_follows_the_partial_bound_to_the_fence() -> None:
    path = "src/elspeth/core/landscape/execution/operations.py"
    source = (_ROOT / path).read_text(encoding="utf-8")
    expected = "elspeth.core.landscape.run_coordination_repository.fenced_leader_transaction"

    def owners(candidate: str) -> set[str]:
        return {record.symbol for record in _function_records({path: candidate}) if expected in record.called_qualified}

    assert owners(source) == {"OperationRepository.begin_operation", "OperationRepository.complete_operation"}
    assert not owners(source.replace("from functools import partial", "from foreign import partial"))
    assert not owners(source.replace("fenced_leader_transaction,", "foreign,"))


def test_prepared_source_row_created_at_is_only_for_audit() -> None:
    path = "src/elspeth/core/landscape/data_flow/tokens.py"
    source = (_ROOT / path).read_text(encoding="utf-8")

    def forwards(candidate: str) -> bool:
        return any(
            problem.symbol == "RowTokenRepository.create_row_with_token"
            and problem.kind == "caller-clock-forwarding"
            and problem.detail == "insert_row_with_token_on"
            for problem in _scan_sources(
                {path: candidate, _COORDINATION_SOURCE: (_ROOT / _COORDINATION_SOURCE).read_text(encoding="utf-8")}
            )
        )

    assert not forwards(source)
    for before, after in (
        ("leader_payload_preparation(self._db.engine,", "leader_payload_preparation(other,"),
        ("created_at=timestamp,", "created_at=now(),"),
        ("prepared=prepared)", "prepared=prepared.row.created_at)"),
        ('verb="insert_row_with_token_on"', "verb=prepared.row.created_at"),
        ('"created_at": row.created_at,', '"deadline": row.created_at,'),
    ):
        assert before in source, before
        assert forwards(source.replace(before, after, 1)), before


def test_clock_authority_definition_inventory_is_closed_and_stable() -> None:
    live = _clock_boundary_inventory()
    identities = frozenset((boundary.path, boundary.symbol) for boundary in live)
    assert identities == _REVIEWED_CLOCK_BOUNDARY_IDENTITIES, (
        "clock authority definition inventory drifted; review every move/addition/removal:\n"
        f"unexpected={sorted(identities - _REVIEWED_CLOCK_BOUNDARY_IDENTITIES)}\n"
        f"stale={sorted(_REVIEWED_CLOCK_BOUNDARY_IDENTITIES - identities)}"
    )
    digest = hashlib.sha256("\n".join(f"{boundary.path}:{boundary.symbol}" for boundary in live).encode()).hexdigest()
    assert digest == _CLOCK_BOUNDARY_DIGEST


def test_required_authority_boundary_definitions_exist_in_production() -> None:
    sources = {path: (_ROOT / path).read_text(encoding="utf-8") for path, _symbol in _REQUIRED_AUTHORITY_PUBLIC_SURFACE}
    missing = _missing_required_boundaries(sources)
    assert not missing, f"required authority boundary definitions were deleted: {sorted(missing)}"


def test_clock_inventory_covers_every_required_decision_family() -> None:
    identities = {(boundary.path, boundary.symbol) for boundary in _clock_boundary_inventory()}
    rendered = "\n".join(f"{path}:{symbol}" for path, symbol in sorted(identities))
    for family, markers in {
        "leadership": ("run_coordination_repository.py", "acquire_run_leadership"),
        "worker": ("run_coordination_repository.py", "worker_heartbeat"),
        "scheduler": ("scheduler/leases.py", "claim_ready"),
        "effect": ("sink_effect_lifecycle.py", "acquire_lease"),
        "checkpoint": ("checkpoint/manager.py", "CheckpointManager"),
        "takeover": ("run_coordination_repository.py", "_acquire_run_leadership_on"),
    }.items():
        assert all(marker in rendered for marker in markers), f"clock inventory omitted {family} decisions"


def test_landscape_authority_has_no_process_or_caller_clock_ingress() -> None:
    violations = tuple(violation for violation in _scan_production() if violation.kind != "missing-database-time")
    assert not violations, "Landscape authority still trusts caller/process time:\n" + _format_violations(violations)


@pytest.mark.parametrize("mutation", ["authority_use", "foreign_forward", "renamed_keyword", "journal_transfer"])
def test_call_created_at_admission_withdraws_when_reviewed_audit_seam_changes(mutation: str) -> None:
    paths = (
        "src/elspeth/core/landscape/execution/calls.py",
        "src/elspeth/core/landscape/execution_repository.py",
        "src/elspeth/core/landscape/plugin_audit_writer.py",
        # Discovery follows the actual fenced call into its clock authority.
        "src/elspeth/core/landscape/run_coordination_repository.py",
        "src/elspeth/core/landscape/database_clock.py",
    )
    sources = {path: (_ROOT / path).read_text(encoding="utf-8") for path in paths}
    discovered = {(boundary.path, boundary.symbol) for boundary in _discover_authority_boundaries(sources)}
    assert (paths[0], "CallAuditRepository.record_operation_call") in discovered
    assert (paths[3], "fenced_leader_transaction") in discovered
    admitted = _reviewed_call_created_at_transfers(sources)
    assert len(admitted) == 2
    assert not [violation for violation in _scan_sources(sources) if violation.kind == "caller-clock-forwarding"]
    if mutation == "authority_use":
        marker = "            timestamp = now() if created_at is None else created_at"
        assert marker in sources[paths[0]]
        sources[paths[0]] = sources[paths[0]].replace(
            marker,
            marker + "\n            conn.execute(update(run_workers_table).values(heartbeat_expires_at=created_at))",
        )
        ast.parse(sources[paths[0]])
    elif mutation == "journal_transfer":
        prefix, definition, operation = sources[paths[0]].partition("    def record_operation_call(")
        marker = "journal_call=self._prepare_journal_call(prepared, materialized)"
        assert definition and operation.count(marker) == 1
        sources[paths[0]] = prefix + definition + operation.replace(marker, marker.replace("materialized", "created_at"))
    else:
        before = "created_at=created_at,"
        assert before in sources[paths[1]]
        sources[paths[1]] = sources[paths[1]].replace(
            before, "created_at=foreign_timestamp," if mutation == "foreign_forward" else "deadline=created_at,"
        )
    assert _reviewed_call_created_at_transfers(sources) == set()
    assert {violation.kind for violation in _scan_sources(sources)} & {
        "caller-clock-forwarding",
        "forensic-clock-authority",
        "missing-database-time",
    }


@pytest.mark.parametrize(
    ("file", "before", "after"),
    [
        ("execution/calls", 'verb="record_call"', "verb=str(now())"),
        ("execution/calls", "opened.operation_id, state, leader", "opened.operation_id, state, settled_at"),
        ("execution/calls", "operation_id, state, coordination_token", "created_at, state, coordination_token"),
        ("execution_repository", "self.calls.begin_call(**admission)", "self.calls.begin_call(**unknown)"),
        ("plugin_audit_writer", "self._execution.begin_call(**admission)", "self._execution.begin_call(**unknown)"),
        ("execution/sink_effect_lifecycle", "settled_at=timestamp,", "heartbeat_expires_at=timestamp,"),
    ],
)
def test_dispatch_clock_review_withdraws_on_changed_transfer(file: str, before: str, after: str) -> None:
    names = (
        "execution/calls",
        "execution_repository",
        "plugin_audit_writer",
        "execution/sink_effect_lifecycle",
        "run_coordination_repository",
        "database_clock",
    )
    paths = {name: f"src/elspeth/core/landscape/{name}.py" for name in names}
    sources = {path: (_ROOT / path).read_text(encoding="utf-8") for path in paths.values()}
    reviewed = _reviewed_dispatch_transfers(sources)
    assert len(reviewed) == 6
    assert all(v.detail != "_dispatch_transaction" for v in reviewed)
    assert reviewed.isdisjoint(_scan_sources(sources))
    path = paths[file]
    assert before in sources[path]
    sources[path] = sources[path].replace(before, after)
    assert _reviewed_dispatch_transfers(sources) == set()
    violations = _scan_sources(sources)
    assert reviewed.intersection(violations)
    if ", state," in after:
        assert any(v.kind == "caller-clock-positional-forwarding" and v.detail == "_dispatch_transaction" for v in violations)


def test_every_clock_sensitive_decision_uses_landscape_database_time() -> None:
    violations = tuple(violation for violation in _scan_production() if violation.kind == "missing-database-time")
    assert not violations, "Landscape decisions missing database time:\n" + _format_violations(violations)


def test_first_leader_fence_statement_uses_database_time_and_full_token() -> None:
    path = _ROOT / "src/elspeth/core/landscape/run_coordination_repository.py"
    violations = _first_fence_contract_violations(path.read_text(encoding="utf-8"))
    assert violations == (), "first Landscape fence contract violations: " + ", ".join(violations)


def test_production_leader_deadline_issuance_is_source_proven() -> None:
    sources = {
        source_file.relative_to(_ROOT).as_posix(): source_file.read_text(encoding="utf-8")
        for source_file in iter_gate_files(_ROOT / "src/elspeth")
    }
    assert _leader_deadline_sources_are_proven(sources), "leader deadline source provenance or split issuance contract drifted"


def test_production_worker_registration_deadlines_are_source_proven() -> None:
    source = (_ROOT / "src/elspeth/core/landscape/run_coordination_repository.py").read_text(encoding="utf-8")
    violations = _worker_registration_contract_violations(source)
    assert not violations, "worker registration source contract drifted: " + ", ".join(violations)


def test_production_worker_heartbeat_deadlines_are_source_proven() -> None:
    source = (_ROOT / "src/elspeth/core/landscape/run_coordination_repository.py").read_text(encoding="utf-8")
    violations = _worker_heartbeat_contract_violations(source)
    assert not violations, "worker heartbeat source contract drifted: " + ", ".join(violations)


def test_divergent_sessions_and_landscape_clocks_never_cross_production_fence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from sqlalchemy import func, select, update

    from elspeth.contracts import NodeType
    from elspeth.contracts.checkpoint import ResumeRefusalCause
    from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
    from elspeth.contracts.sink_effects import (
        SinkEffectInputKind,
        SinkEffectMemberCandidate,
        SinkEffectReservationRequest,
        SinkEffectRole,
    )
    from elspeth.core.checkpoint.manager import CheckpointManager
    from elspeth.core.checkpoint.recovery import NonResumableRunError
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.landscape.execution.sink_effect_identity import (
        compute_pipeline_effect_identity,
        resolve_sink_effect_members,
    )
    from elspeth.core.landscape.run_coordination_repository import verify_and_extend_leader_fence
    from elspeth.core.landscape.schema import (
        run_coordination_table,
        run_workers_table,
        runs_table,
        sink_effects_table,
        token_work_items_table,
    )
    from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
    from tests.fixtures.landscape import make_factory, make_landscape_db, register_test_node
    from tests.fixtures.run_payload_admission import active_run_payload

    sessions_database_now = datetime(2040, 1, 1, tzinfo=UTC)

    class ScalarResult:
        def scalar_one(self) -> str:
            # SQLite's driver hands the clock back as text.
            return sessions_database_now.replace(tzinfo=None).isoformat(sep=" ", timespec="milliseconds")

    class SessionsConnection:
        dialect = SimpleNamespace(name="sqlite")

        def exec_driver_sql(self, statement: str) -> ScalarResult:
            assert "STRFTIME(" in statement.upper() and "'NOW'" in statement.upper()
            return ScalarResult()

    sessions_clock = importlib.import_module("elspeth.web.coordination.database_clock")
    checkpoint_module = importlib.import_module("elspeth.core.checkpoint.manager")
    effect_module = importlib.import_module("elspeth.core.landscape.execution.sink_effect_lifecycle")
    observed_sessions_now = sessions_clock.database_now(SessionsConnection())
    assert observed_sessions_now == sessions_database_now

    def as_utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    def database_now() -> datetime:
        with db.engine.connect() as connection:
            return as_utc(connection.execute(select(func.current_timestamp())).scalar_one())

    def call_with_legacy_now(method: Any, /, *args: Any, **kwargs: Any) -> Any:
        if "now" in inspect.signature(method).parameters:
            kwargs["now"] = observed_sessions_now
        return method(*args, **kwargs)

    divergences: list[str] = []

    def check_database_deadline(
        family: str,
        deadline: datetime,
        *,
        duration_seconds: float,
        landscape_before: datetime,
        landscape_after: datetime,
    ) -> None:
        decision_time = as_utc(deadline) - timedelta(seconds=duration_seconds)
        if not (as_utc(landscape_before) - timedelta(seconds=1) <= decision_time <= as_utc(landscape_after) + timedelta(seconds=1)):
            divergences.append(
                f"{family} used {decision_time.isoformat()} outside Landscape "
                f"[{as_utc(landscape_before).isoformat()}, {as_utc(landscape_after).isoformat()}]"
            )

    db = make_landscape_db()
    try:
        run_id = "run-divergent-clock-families"
        leader_worker_id = "worker-landscape-clock"
        graph = ExecutionGraph()
        graph.add_node("source-clock", node_type=NodeType.SOURCE, plugin_name="source")
        graph.add_node("effect-sink-clock", node_type=NodeType.SINK, plugin_name="sink")
        graph.add_edge("source-clock", "effect-sink-clock", label="continue")
        store = active_run_payload(
            db,
            tmp_path / "payloads",
            run_id,
            leader_worker_id=leader_worker_id,
            dependencies=PayloadDependencyPlan.from_graph(graph),
        )
        factory = make_factory(db, payload_store=store)
        token = leader_coordination_token(factory, run_id)
        source_node_id = register_test_node(
            factory.data_flow,
            run_id,
            "source-clock",
            node_type=NodeType.SOURCE,
            plugin_name="source",
        )

        with db.engine.begin() as connection:
            landscape_before = as_utc(connection.execute(select(func.current_timestamp())).scalar_one())
            call_with_legacy_now(
                verify_and_extend_leader_fence,
                connection,
                token=token,
                window_seconds=80.0,
                verb="divergent-leadership-clock-proof",
            )
            leadership_expiry = connection.execute(
                select(run_coordination_table.c.leader_heartbeat_expires_at).where(run_coordination_table.c.run_id == run_id)
            ).scalar_one()
            landscape_after = as_utc(connection.execute(select(func.current_timestamp())).scalar_one())
        check_database_deadline(
            "leadership",
            leadership_expiry,
            duration_seconds=80.0,
            landscape_before=landscape_before,
            landscape_after=landscape_after,
        )

        landscape_before = database_now()
        heartbeat = call_with_legacy_now(
            factory.run_coordination.worker_heartbeat,
            member_token=token.membership,
            window_seconds=80.0,
        )
        landscape_after = database_now()
        assert heartbeat.worker_active
        with db.engine.connect() as connection:
            worker_expiry = connection.execute(
                select(run_workers_table.c.heartbeat_expires_at).where(run_workers_table.c.worker_id == leader_worker_id)
            ).scalar_one()
        check_database_deadline(
            "worker",
            worker_expiry,
            duration_seconds=80.0,
            landscape_before=landscape_before,
            landscape_after=landscape_after,
        )

        class SessionsDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return observed_sessions_now if tz is not None else observed_sessions_now.replace(tzinfo=None)

        monkeypatch.setattr(checkpoint_module, "datetime", SessionsDateTime)
        landscape_before = database_now()
        CheckpointManager(db).delete_checkpoints(coordination_token=token)
        landscape_after = database_now()
        with db.engine.connect() as connection:
            checkpoint_fence_expiry = connection.execute(
                select(run_coordination_table.c.leader_heartbeat_expires_at).where(run_coordination_table.c.run_id == run_id)
            ).scalar_one()
        check_database_deadline(
            "checkpoint",
            checkpoint_fence_expiry,
            duration_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            landscape_before=landscape_before,
            landscape_after=landscape_after,
        )

        row, scheduler_token = factory.data_flow.create_row_with_token(
            source_node_id,
            0,
            {"id": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=token,
        )
        row_payload = factory.scheduler.serialize_row_payload(
            PipelineRow({"id": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))
        )
        work_item = factory.scheduler.enqueue_ready(
            member_token=token.membership,
            token_id=scheduler_token.token_id,
            row_id=row.row_id,
            node_id=source_node_id,
            step_index=0,
            ingest_sequence=0,
            row_payload_json=row_payload,
        )
        landscape_before = database_now()
        claimed = call_with_legacy_now(
            factory.scheduler.claim_ready,
            member_token=token.membership,
            lease_owner=leader_worker_id,
            lease_seconds=30,
        )
        landscape_after = database_now()
        assert claimed is not None
        with db.engine.connect() as connection:
            scheduler_expiry = connection.execute(
                select(token_work_items_table.c.lease_expires_at).where(token_work_items_table.c.work_item_id == work_item.work_item_id)
            ).scalar_one()
        check_database_deadline(
            "scheduler",
            scheduler_expiry,
            duration_seconds=30.0,
            landscape_before=landscape_before,
            landscape_after=landscape_after,
        )

        sink_node_id = register_test_node(
            factory.data_flow,
            run_id,
            "effect-sink-clock",
            node_type=NodeType.SINK,
            plugin_name="sink",
        )
        effect_payload = {"ordinal": 0}
        _, effect_token = factory.data_flow.create_row_with_token(
            coordination_token=token,
            source_node_id=source_node_id,
            row_index=1,
            data=effect_payload,
            source_row_index=1,
            ingest_sequence=1,
        )
        factory.execution.begin_node_state(
            token_id=effect_token.token_id,
            node_id=sink_node_id,
            member_token=token.membership,
            step_index=0,
            input_data=effect_payload,
        )
        members = resolve_sink_effect_members(
            factory,
            (SinkEffectMemberCandidate(token_id=effect_token.token_id, row=effect_payload),),
        )
        canonical_members = tuple(
            replace(member, ordinal=ordinal, member_effect_id=None)
            for ordinal, member in enumerate(sorted(members, key=lambda member: member.ordinal))
        )
        effect_identity = compute_pipeline_effect_identity(
            run_id=run_id,
            sink_node_id=sink_node_id,
            role=SinkEffectRole.PRIMARY,
            sink_config={"name": "sink"},
            target_config={"path": "out.jsonl"},
            members=canonical_members,
        )
        reservation = SinkEffectReservationRequest(
            run_id=run_id,
            sink_node_id=sink_node_id,
            role=SinkEffectRole.PRIMARY,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            requested_target_hash=effect_identity.requested_target_hash,
            members=members,
            audit_export_snapshot_id=None,
            config_hash=effect_identity.config_hash,
            replacing_target=False,
            primary_effect_id=None,
        )
        effect = factory.execution.sink_effects.reserve(
            reservation, coordination_token=leader_coordination_token(factory, run_id)
        ).new_effect
        assert effect is not None
        monkeypatch.setattr(effect_module, "now", lambda: observed_sessions_now)
        landscape_before = database_now()
        effect_lease = factory.execution.sink_effects.claim_preparation(
            effect.effect_id,
            owner="effect-worker",
            ttl=timedelta(seconds=30),
            coordination_token=leader_coordination_token(factory, run_id),
        )
        landscape_after = database_now()
        with db.engine.connect() as connection:
            effect_expiry = connection.execute(
                select(sink_effects_table.c.lease_expires_at).where(sink_effects_table.c.effect_id == effect.effect_id)
            ).scalar_one()
        assert as_utc(effect_expiry) == as_utc(effect_lease.expires_at)
        check_database_deadline(
            "effect",
            effect_expiry,
            duration_seconds=30.0,
            landscape_before=landscape_before,
            landscape_after=landscape_after,
        )

        live_until = database_now() + timedelta(hours=1)
        with db.engine.begin() as connection:
            connection.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status="failed"))
            connection.execute(
                update(run_coordination_table)
                .where(run_coordination_table.c.run_id == run_id)
                .values(leader_heartbeat_expires_at=live_until)
            )
        try:
            acquired = call_with_legacy_now(
                factory.run_coordination.acquire_run_leadership,
                run_id=run_id,
                worker_id="takeover-candidate",
                window_seconds=80.0,
                entry_point="resume",
                payload_binding=store.binding,
            )
        except NonResumableRunError as exc:
            assert exc.cause is ResumeRefusalCause.LEADER_LIVE
        else:
            divergences.append(f"takeover accepted Sessions clock and advanced Landscape seat to epoch {acquired.leader_epoch}")
    finally:
        db.close()

    assert not divergences, "cross-database clock authority reached Landscape decisions:\n" + "\n".join(divergences)


def test_landscape_core_does_not_import_sessions_clock_authority() -> None:
    source_files = iter_gate_files(_ROOT / "src/elspeth")
    sources = {file.relative_to(_ROOT).as_posix(): file.read_text(encoding="utf-8") for file in source_files}
    forbidden = _sessions_import_violations(sources)
    assert forbidden == (), "Landscape imported Sessions clock authority:\n" + "\n".join(forbidden)


def test_no_cross_database_clock_name_crosses_authority_adapters() -> None:
    offenders: list[str] = []
    for source_file in iter_gate_files(_ROOT / "src/elspeth"):
        relative = source_file.relative_to(_ROOT).as_posix()
        tree = ast.parse(source_file.read_text(encoding="utf-8"), filename=relative)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = (_terminal_name(node.func) or "").lower()
            for keyword in node.keywords:
                if keyword.arg is None:
                    continue
                value = ast.unparse(keyword.value).lower()
                if "landscape" in called and "session" in value and ("clock" in value or "database_now" in value):
                    offenders.append(f"{relative}:{node.lineno} Sessions -> Landscape")
                if "session" in called and "landscape" in value and ("clock" in value or "database_now" in value):
                    offenders.append(f"{relative}:{node.lineno} Landscape -> Sessions")
    assert offenders == [], "database clock crossed an authority adapter:\n" + "\n".join(offenders)
