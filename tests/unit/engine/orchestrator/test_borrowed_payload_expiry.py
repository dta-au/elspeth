"""Reach the promotion with a warm borrowed receipt after one end has passed, or after a purge released that hold."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import authority, store
from elspeth.core.payload_ledger import pins as pin_service
from elspeth.core.payload_ledger.pins import matches_pin_on, matches_release_on
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadRequest, RunPayloadStore
from elspeth.engine.answered_beats import AnsweredBeats
from elspeth.engine.orchestrator import Orchestrator
from tests.unit.engine.orchestrator.test_run_payload_admission import _completed_source, _pipeline


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("deadline", ["stage", "pin"])
@pytest.mark.parametrize("released", [False, True], ids=["end-passed", "released"])
def test_populated_staging_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RunMode, deadline: str, released: bool) -> None:
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    root = tmp_path / "payload"
    with LandscapeDB.from_url(url) as db:
        key = _completed_source(db, root)
        policy = RunPayloadPolicy(staging_duration=timedelta(minutes=1 if deadline == "stage" else 10))
        request = RunPayloadRequest.create(db, run_id="target", policy=policy)
        target = RunPayloadContext.stage(db, root=root, run_id=request.run_id, request=request, policy=policy)
        generation = target.admission.staging.holder.generation
        engine = Orchestrator(db)
        config, _ = _pipeline()
        config = replace(config, config={"run_mode": mode.value, "replay_from": "origin"})

        try:
            with engine._run_lifecycle._source_payloads(target, mode=mode, source_run_id="origin", locally_staged=True) as (
                borrowed,
                committed,
            ):
                assert borrowed is not None and not committed
                pin = borrowed.admission.source_pin
                assert pin is not None and pin.owner_id == target.admission.staging.reservation_id
                (source_member,) = pin.members
                (seal,) = borrowed.admission.sealed
                assert source_member.sha256 == key and source_member.attempt_id != seal.attempt_id
                assert (request.expires_at < pin.expires_at) == (deadline == "stage")
                assert borrowed.store.retrieve(key) == b"source input"
                with db.read_only_connection() as conn:
                    end = select(holders.c.expires_at).where(holders.c.holder_id == "target")
                    if deadline == "pin":
                        end = select(pins.c.expires_at).where(pins.c.pin_id == pin.pin_id)
                    now = conn.execute(end).scalar_one().replace(tzinfo=UTC)
                    assert matches_pin_on(conn, pin)
                    assert (
                        conn.execute(select(acquisitions.c.supplied).where(acquisitions.c.attempt_id == seal.attempt_id)).scalar_one()
                        is False
                    )
                with monkeypatch.context() as clock:
                    for module in (store, authority, pin_service):
                        clock.setattr(module, "read_landscape_decision_time", lambda conn: now)
                    # The end has passed. Until a purge releases the hold, that stops nothing.
                    if not released:
                        assert borrowed.store.retrieve(key) == b"source input"
                    else:
                        staging = target.admission.staging
                        with db.write_connection() as conn:
                            if deadline == "stage":
                                authority.retire_staging_on(
                                    conn, target.store.binding, staging, retirement_id=staging.reservation_id, require_expired=True
                                )
                            else:
                                pin_service.expire_pin_on(conn, target.store.binding, pin)
                    factory, _, token = engine._initialize_database_phase(
                        config,
                        borrowed.store,
                        None,
                        payload_context=borrowed,
                        openrouter_catalog_sha256="b" * 64,
                        openrouter_catalog_source="bundled",
                        answered_beats=AnsweredBeats(),
                    )
                assert not released
                assert isinstance(factory.payload_store, RunPayloadStore)
                assert factory.payload_store.retrieve(key) == b"source input"
                factory.run_coordination.release_seat(token=token)
        except PayloadLedgerError as exc:
            assert released
            assert str(exc) == authority.PREPARATION_RELEASED

    with LandscapeDB.from_url(url, create_tables=False) as reopened, reopened.read_only_connection() as conn:
        assert matches_release_on(conn, pin)
        released_at = conn.execute(select(pins.c.released_at).where(pins.c.pin_id == pin.pin_id)).scalar_one()
        assert released_at is not None
        assert conn.execute(
            select(members.c.sha256, members.c.attempt_id, members.c.released_at).where(members.c.pin_id == pin.pin_id)
        ).all() == [(key, source_member.attempt_id, released_at)]
        retired_by = pin.owner_id if released else None
        holder = conn.execute(select(holders).where(holders.c.holder_id == "target")).one()
        assert holder.generation == generation
        assert (holder.state, holder.retirement_id) == ("RETIRED" if released else "ACTIVE", retired_by)
        for table, column in (
            (runs, runs.c.run_id),
            (seats, seats.c.run_id),
            (publications, publications.c.holder_id),
            (obligations, obligations.c.holder_id),
        ):
            assert conn.scalars(select(column).where(column == "target")).all() == ([] if released else ["target"]), table.name
        assert conn.execute(
            select(attempts.c.attempt_id, attempts.c.state, attempts.c.disposition_id).where(
                attempts.c.holder_id == "target", attempts.c.seat_epoch.is_(None)
            )
        ).all() == [(seal.attempt_id, "RETIRED" if released else "SEALED", retired_by)]
        for table in (claims, acquisitions):
            evidence = dict(
                conn.execute(select(table.c.attempt_id, table.c.protection_ended_by).where(table.c.sha256 == key)).tuples().all()
            )
            assert evidence.pop(seal.attempt_id) == retired_by
            assert source_member.attempt_id in evidence and set(evidence.values()) == {None}
        assert conn.execute(select(obligations.c.sha256, obligations.c.retirement_id).where(obligations.c.holder_id == "origin")).all() == [
            (key, None)
        ]
        assert (root / key[:2] / key).read_bytes() == b"source input"
