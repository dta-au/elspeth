"""Confirmed maintenance recovers interrupted direct RUN publication."""

from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.payload_admission import ClaimRequest
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import PayloadAttemptState, PayloadHolderState
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.payload_ledger import authority, closure, runtime, store
from elspeth.core.payload_ledger.attempts import claim_on
from elspeth.core.payload_ledger.authority import retire_staging_on
from elspeth.core.payload_ledger.files import verify_member
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from tests.fixtures.public_purge import PublicPurgeDeployment, enrolled_deployment


def _install_without_seal(case: PublicPurgeDeployment, run_id: str, *contents: bytes) -> RunPayloadContext:
    """Stop after canonical replacement with only the PENDING claim committed."""
    stage = RunPayloadContext.stage(case.db, root=case.binding.root, run_id=run_id)
    payloads = {sha256(data).hexdigest(): data for data in contents}
    members = tuple(ClaimRequest(key, True) for key in sorted(payloads))
    with case.db.write_connection() as conn:
        pending = claim_on(conn, case.binding, stage.store.authority, attempt_id=uuid4().hex, members=members)
    policy = RunPayloadPolicy.for_storage(shared=False)
    for member in pending.members:
        content = payloads[member.sha256]
        verify_member(case.binding, pending, member, content=content, policy=policy.reopen_policy)
        assert case.store.retrieve(member.sha256) == content
    return stage


def assert_managed_purge_recovery(landscape_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def earlier(conn: Connection) -> datetime:
        return read_landscape_decision_time(conn) - timedelta(hours=1)

    with enrolled_deployment(landscape_url, tmp_path) as case:
        with monkeypatch.context() as clock:
            clock.setattr(runtime, "read_landscape_decision_time", earlier)
            clock.setattr(authority, "read_landscape_decision_time", earlier)
            clock.setattr(store, "read_landscape_decision_time", earlier)
            _install_without_seal(case, "expired", b"orphan", b"shared")
        live = _install_without_seal(case, "live", b"shared").admission.staging
        orphan, shared = sha256(b"orphan").hexdigest(), sha256(b"shared").hexdigest()
        with case.db.read_only_connection() as conn:
            now = read_landscape_decision_time(conn)
            assert conn.scalars(select(holders.c.holder_id).where(holders.c.expires_at <= now)).all() == ["expired"]

    runner = CliRunner()
    command = ["--managed", "purge", "--settings", str(case.settings), "--retention-days", "1"]
    for mode in ("--dry-run", "--yes"):
        result = runner.invoke(app, [*command, mode], env=case.env)
        assert result.exit_code == 0, (result.output, result.exception)
        with (
            case.target.launch(inspect_only=True),
            LandscapeDB.from_url(landscape_url, read_only=True, create_tables=False) as inspection,
            inspection.read_only_connection() as conn,
        ):
            stages = dict(conn.execute(select(holders.c.holder_id, holders.c.state)).tuples().all())
            states = dict(conn.execute(select(attempts.c.holder_id, attempts.c.state)).tuples().all())
        assert stages["live"] == PayloadHolderState.STAGING
        assert states["live"] == PayloadAttemptState.PENDING
        assert case.store.retrieve(shared) == b"shared"
        if mode == "--dry-run":
            assert "Expired staging yes, invalidated attempts no, expired source pins 0." in result.output
            assert stages["expired"] == PayloadHolderState.STAGING
            assert states["expired"] == PayloadAttemptState.PENDING
            assert case.store.retrieve(orphan) == b"orphan"
        else:
            assert stages["expired"] == PayloadHolderState.RETIRED, result.output
            assert states["expired"] == PayloadAttemptState.REAPED
            assert "Expired stages 1, reaped attempts 1" in result.output
            # The live stage started before this purge gave the expired one up, so it may hold the same bytes without a record.
            assert "Physical removals 0" in result.output
            assert case.store.retrieve(orphan) == b"orphan"

    # That stage has ended, and the one that is live now started after the expired one was given up.
    with case.target.launch() as active, LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        active.require_open_database(db)
        with db.write_connection() as conn:
            retire_staging_on(conn, case.binding, live, retirement_id="live-ended")
        _install_without_seal(replace(case, db=db), "later", b"shared")
    monkeypatch.setattr(closure, "CLOCK_MARGIN_SECONDS", 0)
    removal = runner.invoke(app, [*command, "--yes"], env=case.env)
    assert removal.exit_code == 0, (removal.output, removal.exception)
    assert "Physical removals 1" in removal.output
    assert "Expired stages 0" in removal.output
    assert not case.store.exists(orphan)
    assert case.store.retrieve(shared) == b"shared"

    replay = runner.invoke(app, [*command, "--yes"], env=case.env)
    assert replay.exit_code == 0, (replay.output, replay.exception)
    assert "Physical removals 0" in replay.output
    assert "Expired stages 0, reaped attempts 0" in replay.output
    assert case.store.retrieve(shared) == b"shared"


def test_managed_purge_reaps_only_expired_direct_stage_after_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert_managed_purge_recovery(f"sqlite:///{tmp_path / 'landscape.db'}", tmp_path, monkeypatch)
