"""Operator-visible progress from managed purge receipts."""

import os
import signal
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from elspeth.cli_purge import report_purge, stop_after_disposition
from elspeth.contracts.payload_identity import HolderKey, PayloadBinding, PayloadHolderKind
from elspeth.core.landscape.schema import PayloadPermitState, PayloadReservationOrigin, PayloadWorkKind, PayloadWorkState
from elspeth.core.payload_ledger.closure import ClosurePlan
from elspeth.core.payload_ledger.discovery import PurgeCursor
from elspeth.core.payload_ledger.executor import CloseState, PurgeDisposition, PurgePass, PurgeProgress
from elspeth.core.payload_ledger.issuance import Issuance, PurgeEpoch, PurgeMember, Reservation
from elspeth.core.payload_ledger.retirement import RetirementCandidate

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_MEMBER = PurgeMember("work-a", "a" * 64, 3)
_BINDING = PayloadBinding("store", "namespace", "root", Path("private-directory"))
_EPOCH = PurgeEpoch(_BINDING, "epoch-a", "executor-a", "local")
_REQUEST = Issuance(Reservation(_EPOCH, _MEMBER, PayloadReservationOrigin.ACTIVE, None, 0), "issue-a", _NOW)
_BATCH = PurgeProgress(
    cursor=PurgeCursor(),
    nominated=(),
    occupied=(),
    retirements=(),
    dispositions=(),
    unresolved=(),
    resolved=(),
    unconfirmed_transfers=(),
    superseded=(),
    pending_members=(),
    pending=(),
    withdrawn=(),
    quarantine_ids=(),
    deferred=(),
    epoch=_EPOCH,
    close_id="close-a",
    close=CloseState.CLOSED,
    fallback=None,
    advisory_seconds=0.25,
    pages=1,
    more=False,
    stopped=False,
    contention=False,
)


@pytest.mark.parametrize("state", [PayloadPermitState.FAILED, PayloadPermitState.UNSENT])
def test_unfinished_disposition_links_to_member(state: PayloadPermitState, capsys: pytest.CaptureFixture[str]) -> None:
    receipt = PurgeDisposition(_REQUEST, "receipt-a", state, 0, None)
    plan = ClosurePlan(
        "work-a", "namespace", PayloadWorkKind.PURGE, _MEMBER.sha256, 3, "planner", 1, 1, 1, 1, PayloadWorkState.ADMITTED, _NOW, _NOW
    )
    batch = replace(_BATCH, dispositions=(receipt,), pending_members=(_MEMBER,), pending=(plan,))
    report_purge("root", PurgePass((batch,)))
    out, err = capsys.readouterr()
    assert "Pending group work-a, state ADMITTED" in out
    assert "Pending member group work-a, SHA256 prefix aaaaaaaaaaaaaaaa, incarnation 3" in out
    assert f"Disposition receipt-a {state.name}, issuance issue-a, group work-a" in out
    assert "Physical removals 0" in out
    assert "Partial progress" in err and "invoke purge again" in err


def test_unknown_issuance_needs_evidence_even_when_current_batch_closed(capsys: pytest.CaptureFixture[str]) -> None:
    batch = replace(_BATCH, epoch=replace(_EPOCH, epoch_id="epoch-b"), unresolved=(_REQUEST,), pending_members=(_MEMBER,))
    report_purge("root", PurgePass((batch,)))
    out, err = capsys.readouterr()
    assert "Unresolved issuance issue-a, epoch epoch-a, executor executor-a, group work-a" in out
    assert "proof of executor exit and the request disposition" in out
    assert "invoke purge again" not in err and "blocked" in err
    assert "private-directory" not in out + err


def test_report_limits_details_and_separates_contention_from_more_work(capsys: pytest.CaptureFixture[str]) -> None:
    candidate = RetirementCandidate(
        "namespace", HolderKey(PayloadHolderKind.RUN, "private-owner", 1), "private-reservation", "b" * 64, 2, _NOW, None, None
    )
    members = tuple(PurgeMember(f"work-{i:02}", "a" * 64, 1) for i in range(25))
    batch = replace(
        _BATCH, pending_members=members, deferred=(candidate,), contention=True, more=True, quarantine_ids=("unsafe\n\x1b[31m",)
    )
    report_purge("root", PurgePass((batch,)))
    out, err = capsys.readouterr()
    assert "database contention yes" in out and "more work yes" in out
    assert "Deferred retirement RUN, SHA256 prefix bbbbbbbbbbbbbbbb, incarnation 2" in out
    assert "private-" not in out + err and "unsafe" not in out and "b" * 64 not in out
    assert "work-00" in out and "work-24" not in out and "omitted" in out
    assert "25 observed members pending" in err


def test_later_receipt_clears_pending_member(capsys: pytest.CaptureFixture[str]) -> None:
    initial = replace(_BATCH, pending_members=(_MEMBER,), more=True)
    final = replace(_BATCH, dispositions=(PurgeDisposition(_REQUEST, "receipt-a", PayloadPermitState.REMOVED, 8, None),))
    report_purge("root", PurgePass((initial, final)))
    out, err = capsys.readouterr()
    assert "Physical removals 1, bytes 8" in out
    assert "Pending member group" not in out and not err


def test_unknown_close_id_is_not_a_receipt(capsys: pytest.CaptureFixture[str]) -> None:
    batch = replace(_BATCH, close=CloseState.UNKNOWN, stopped=True, more=True)
    report_purge("root", PurgePass((batch,)))
    out, err = capsys.readouterr()
    assert "stop or deadline yes" in out
    assert "close UNKNOWN, unconfirmed close ID close-a" in out
    assert "receipt close-a" not in out
    assert "Check the exact epoch" in err and "invoke purge again" not in err


def test_nested_stop_does_not_reenter_event_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    with stop_after_disposition() as stop:
        interrupt = signal.getsignal(signal.SIGINT)
        terminate = signal.getsignal(signal.SIGTERM)
        assert callable(interrupt) and callable(terminate)
        original = stop.set
        setting = False

        def nested_signal() -> None:
            nonlocal setting
            assert not setting, "nested signal would reacquire the non-reentrant Event lock"
            setting = True
            terminate(signal.SIGTERM, None)
            original()
            setting = False

        monkeypatch.setattr(stop, "set", nested_signal)
        assert not stop.is_set()
        interrupt(signal.SIGINT, None)
        assert stop.is_set()
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_each_stop_signal_requests_a_stop_and_is_restored(signum: signal.Signals) -> None:
    """A lost terminal stops the command at a safe boundary, as an interrupt does. It does not end the process."""
    before = signal.getsignal(signum)
    with stop_after_disposition() as stop:
        assert not stop.is_set()
        os.kill(os.getpid(), signum)
        assert stop.is_set()
    assert signal.getsignal(signum) == before
