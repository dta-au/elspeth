"""Records written by the previous build still finalize on this build.

An effect interrupted after the provider returned, or after the external write
landed, is finished by whichever build runs next. That build re-derives the
stored returned result and compares bytes, and the database sink compares its
ledger marker with the evidence shape it expects. A change to either encoding
would strand every interrupted effect written before the upgrade.

Each test seeds the stored record in a shape the test spells out literally
(the shape this release line writes), never via the current encoder, so a
change to the encoder cannot make the seed follow it. Each has a mutation
partner proving the comparison it relies on is live.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import MetaData, Table, create_engine, select, update

from elspeth.contracts.hashing import canonical_json
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import sink_effect_attempts_table
from elspeth.engine.executors.sink_effects import (
    SinkEffectCoordinator,
    SinkEffectExecutionSeam,
    SinkEffectInjectedFault,
    SinkEffectUnknownError,
)
from tests.fixtures.landscape import leader_token_for, make_factory, make_landscape_db
from tests.fixtures.stores import MockPayloadStore
from tests.unit.core.landscape.test_sink_effect_reservation import _pipeline_members
from tests.unit.engine.test_sink_effect_executor import _CumulativeObservableSink, _CumulativeTarget, _execution_request
from tests.unit.engine.test_sink_effect_returned_record_bound import LEDGER_TABLE, database_counts, database_sink, provision_database

_ROWS = 2


def _fail_at(seam: SinkEffectExecutionSeam) -> Callable[[SinkEffectExecutionSeam], None]:
    def hook(reached: SinkEffectExecutionSeam) -> None:
        if reached is seam:
            raise SinkEffectInjectedFault(reached)

    return hook


def _single_attempt(db: LandscapeDB, action: str, state: str, *, kind: str | None = None) -> tuple[str, dict[str, object]]:
    """The one attempt with this action and state (and, for a reconcile, this result kind)."""
    with db.read_only_connection() as conn:
        rows = conn.execute(
            select(sink_effect_attempts_table.c.attempt_id, sink_effect_attempts_table.c.evidence_json).where(
                sink_effect_attempts_table.c.action == action, sink_effect_attempts_table.c.state == state
            )
        ).fetchall()
    matches: list[tuple[str, dict[str, object]]] = []
    for attempt_id, evidence_json in rows:
        stored = None if evidence_json is None else json.loads(evidence_json)
        if kind is None or (type(stored) is dict and stored["kind"] == kind):
            matches.append((attempt_id, stored))
    assert len(matches) == 1, rows
    attempt_id, stored = matches[0]
    assert type(stored) is dict
    return attempt_id, stored


def _store_attempt_bytes(db: LandscapeDB, attempt_id: str, evidence_json: str) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            update(sink_effect_attempts_table)
            .where(sink_effect_attempts_table.c.attempt_id == attempt_id)
            .values(evidence_json=evidence_json, evidence_hash=sha256(evidence_json.encode("utf-8")).hexdigest())
        )


def _database_evidence(descriptor: object) -> dict[str, object]:
    """The database sink's provider evidence as this release line writes it."""
    return {
        "accepted_ordinals": list(range(_ROWS)),
        "descriptor": descriptor,
        "diversion_attribution": [],
        "diverted_ordinals": [],
    }


def _commit_envelope(descriptor: object, evidence: object) -> str:
    """A returned commit's stored envelope as this release line writes it."""
    return canonical_json(
        {
            "accepted_ordinals": list(range(_ROWS)),
            "descriptor": descriptor,
            "diverted_ordinals": [],
            "evidence": evidence,
            "schema": "sink-effect-commit-result-v1",
        }
    )


def _reconcile_envelope(descriptor: object, evidence: object) -> str:
    """A returned result-derived reconcile's stored envelope as this release line writes it."""
    return canonical_json(
        {
            "accepted_ordinals": list(range(_ROWS)),
            "descriptor": descriptor,
            "diverted_ordinals": [],
            "evidence": evidence,
            "kind": "applied_with_exact_descriptor",
            "schema": "sink-effect-reconcile-result-v2",
        }
    )


def _one_byte_longer(evidence_json: str) -> str:
    # Valid JSON with the same content, one byte longer than its canonical form.
    assert evidence_json.startswith("{")
    return "{ " + evidence_json[1:]


@pytest.mark.parametrize("mutate", [False, True], ids=["prior-build-bytes", "one-byte-mutation"])
def test_prior_build_returned_commit_finalizes_without_a_second_commit(mutate: bool) -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        run_id, sink_id, members = _pipeline_members(factory, _ROWS)
        target = _CumulativeTarget()
        sink = _CumulativeObservableSink(target)
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=_fail_at(SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE),
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        attempt_id, stored = _single_attempt(db, "commit", "returned")
        seeded = _commit_envelope(stored["descriptor"], stored["evidence"])
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError):
                coordinator.execute(request, sink)
            return
        result = coordinator.execute(request, sink)

        assert result.effect.state.value == "finalized"
        assert sink.commit_calls == 1
        assert target.published_rows == [[{"ordinal": ordinal} for ordinal in range(_ROWS)]]
    finally:
        db.close()


@pytest.mark.parametrize("mutate", [False, True], ids=["prior-build-bytes", "one-byte-mutation"])
def test_prior_build_database_returned_commit_finalizes_without_republishing(tmp_path: Path, mutate: bool) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, _ROWS)
        request = _execution_request(run_id, sink_id, members)
        sink = database_sink(url)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=_fail_at(SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE),
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, sink)
        attempt_id, stored = _single_attempt(db, "commit", "returned")
        seeded = _commit_envelope(stored["descriptor"], _database_evidence(_provider_descriptor(stored)))
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError):
                coordinator.execute(request, sink)
            return
        result = coordinator.execute(request, sink)

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (_ROWS, _ROWS, 1)
    finally:
        db.close()


def _provider_descriptor(stored: Mapping[str, object]) -> object:
    evidence = stored["evidence"]
    assert type(evidence) is dict
    return evidence["descriptor"]


def _store_marker_evidence(url: str, evidence: Mapping[str, object]) -> None:
    engine = create_engine(url)
    ledger = Table(LEDGER_TABLE, MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        assert conn.execute(update(ledger).values(evidence_json=canonical_json(dict(evidence)))).rowcount == 1
    engine.dispose()


def _marker_descriptor(url: str) -> object:
    engine = create_engine(url)
    ledger = Table(LEDGER_TABLE, MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        (descriptor_json,) = conn.execute(select(ledger.c.descriptor_json)).one()
    engine.dispose()
    assert type(descriptor_json) is str
    return json.loads(descriptor_json)


@pytest.mark.parametrize("mutate", [False, True], ids=["prior-build-marker", "marker-shape-mutation"])
def test_prior_build_database_marker_reconciles_without_republishing(tmp_path: Path, mutate: bool) -> None:
    """The write landed and its response was lost: the next build reconciles from the marker."""
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, _ROWS)
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=_fail_at(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN),
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, database_sink(url))
        _single_attempt(db, "commit", "response_lost")
        marker = _database_evidence(_marker_descriptor(url))
        if mutate:
            # A marker shape this build does not expect is refused, never reinterpreted.
            del marker["diversion_attribution"]
        _store_marker_evidence(url, marker)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            # The sink reads a divergent marker as an unknown outcome, so the effect is never committed again.
            with pytest.raises(SinkEffectUnknownError):
                coordinator.execute(request, database_sink(url))
            assert database_counts(url) == (_ROWS, _ROWS, 1)
            return
        result = coordinator.execute(request, database_sink(url))

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (_ROWS, _ROWS, 1)
    finally:
        db.close()


@pytest.mark.parametrize("mutate", [False, True], ids=["prior-build-bytes", "one-byte-mutation"])
def test_prior_build_returned_reconcile_finalizes_without_republishing(
    tmp_path: Path, mutate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'target.db'}"
    provision_database(url)
    db = make_landscape_db()
    try:
        factory = make_factory(db, payload_store=MockPayloadStore())
        run_id, sink_id, members = _pipeline_members(factory, _ROWS)
        request = _execution_request(run_id, sink_id, members)
        with pytest.raises(SinkEffectInjectedFault):
            SinkEffectCoordinator(
                factory=factory,
                worker_id="worker-a",
                fault_hook=_fail_at(SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN),
                coordination_token=leader_token_for(db, run_id),
            ).execute(request, database_sink(url))

        # The next attempt reconciles from the marker, then fails before finalizing,
        # leaving a returned reconcile attempt behind.
        def refuse_finalize(*_args: object, **_kwargs: object) -> object:
            raise SinkEffectInjectedFault(SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE)

        with monkeypatch.context() as patch:
            patch.setattr(SinkEffectCoordinator, "_finalize", refuse_finalize, raising=True)
            with pytest.raises(SinkEffectInjectedFault):
                SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id)).execute(
                    request, database_sink(url)
                )
        # The database sink also reconciles once before its first commit (marker absent);
        # the record under test is the reconcile that found the landed write.
        attempt_id, stored = _single_attempt(db, "reconcile", "returned", kind="applied_with_exact_descriptor")
        seeded = _reconcile_envelope(stored["descriptor"], _database_evidence(_provider_descriptor(stored)))
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError):
                coordinator.execute(request, database_sink(url))
            return
        result = coordinator.execute(request, database_sink(url))

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (_ROWS, _ROWS, 1)
    finally:
        db.close()
