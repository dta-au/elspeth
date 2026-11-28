"""Records written by the previous build still finalize on this build.

An effect interrupted after the provider returned, or after the external write
landed, is finished by whichever build runs next. That build re-derives the
stored returned result and compares bytes, and the database sink compares its
ledger marker with the evidence shape it expects. A change to either encoding
would strand every interrupted effect written before the upgrade.

Each finalize test seeds the stored record in the shape v0.8.18 writes, spelled
out here: its envelope keys and schema strings, its descriptor payload, and
the database sink's evidence and marker. The values come from the test's own
inputs, never from the record the current build wrote, and the current
record's key sets are asserted against that shape before seeding, so a change
to the encoder cannot make the seed follow it. Each has a mutation partner
proving the comparison it relies on is live.

Two envelopes in ``data/`` were produced by v0.8.18's own encoder and
attempt-record constructor, in an installed v0.8.18 package: one exactly at
the 64 KiB bound v0.8.18 accepted, and one carrying an integral double beyond
the safe integer range. This build decodes each and re-encodes it to the same
bytes.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import MetaData, Table, create_engine, select, update

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectCommitResult
from elspeth.contracts.url import SanitizedDatabaseUrl
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_attempt_results import (
    decode_sink_effect_returned_result,
    encode_sink_effect_returned_result,
)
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

# The descriptor payload v0.8.18 writes: its attempt-result codec's
# ``_descriptor_payload`` and the database sink's ``_descriptor_json`` both
# emit exactly these keys.
_V0818_DESCRIPTOR_KEYS = frozenset({"artifact_type", "content_hash", "metadata", "path_or_uri", "size_bytes"})
_V0818_DATABASE_EVIDENCE_KEYS = frozenset({"accepted_ordinals", "descriptor", "diversion_attribution", "diverted_ordinals"})


def _v0818_descriptor_payload(descriptor: ArtifactDescriptor) -> dict[str, object]:
    """``descriptor`` as v0.8.18 writes it."""
    return {
        "artifact_type": descriptor.artifact_type,
        "content_hash": descriptor.content_hash,
        "metadata": None if descriptor.metadata is None else deep_thaw(descriptor.metadata),
        "path_or_uri": descriptor.path_or_uri,
        "size_bytes": descriptor.size_bytes,
    }


def _v0818_database_descriptor(url: str) -> dict[str, object]:
    """The database sink's descriptor for ``_ROWS`` accepted rows, as v0.8.18 writes it.

    The sink hashes the canonical JSON of the rows it inserted, and the
    pipeline members here carry ``{"ordinal": n}``.
    """
    rows = canonical_json([{"ordinal": ordinal} for ordinal in range(_ROWS)]).encode("utf-8")
    return {
        "artifact_type": "database",
        "content_hash": sha256(rows).hexdigest(),
        "metadata": {"row_count": _ROWS, "table": "output"},
        "path_or_uri": f"db://output@{SanitizedDatabaseUrl.from_raw_url(url).sanitized_url}",
        "size_bytes": len(rows),
    }


def _require_v0818_descriptor_shape(value: object) -> None:
    assert type(value) is dict
    assert set(value) == _V0818_DESCRIPTOR_KEYS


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
        _require_v0818_descriptor_shape(stored["descriptor"])
        assert target.descriptor is not None and target.effect_id is not None
        # The sink's own descriptor and the evidence it returns ({"effect_id": ...}).
        seeded = _commit_envelope(_v0818_descriptor_payload(target.descriptor), {"effect_id": target.effect_id})
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError, match="finalization evidence differs from the returned attempt winner"):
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
        _require_v0818_database_shape(stored)
        descriptor = _v0818_database_descriptor(url)
        seeded = _commit_envelope(descriptor, _database_evidence(descriptor))
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError, match="finalization evidence differs from the returned attempt winner"):
                coordinator.execute(request, sink)
            return
        result = coordinator.execute(request, sink)

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (_ROWS, _ROWS, 1)
    finally:
        db.close()


def _require_v0818_database_shape(stored: Mapping[str, object]) -> None:
    """The current record's descriptor and database evidence carry v0.8.18's key sets."""
    _require_v0818_descriptor_shape(stored["descriptor"])
    evidence = stored["evidence"]
    assert type(evidence) is dict
    assert set(evidence) == _V0818_DATABASE_EVIDENCE_KEYS
    _require_v0818_descriptor_shape(evidence["descriptor"])


def _store_marker_evidence(url: str, evidence: Mapping[str, object]) -> None:
    engine = create_engine(url)
    ledger = Table(LEDGER_TABLE, MetaData(), autoload_with=engine)
    with engine.begin() as conn:
        assert conn.execute(update(ledger).values(evidence_json=canonical_json(dict(evidence)))).rowcount == 1
    engine.dispose()


def _marker_descriptor_json(url: str) -> str:
    engine = create_engine(url)
    ledger = Table(LEDGER_TABLE, MetaData(), autoload_with=engine)
    with engine.connect() as conn:
        (descriptor_json,) = conn.execute(select(ledger.c.descriptor_json)).one()
    engine.dispose()
    assert type(descriptor_json) is str
    return descriptor_json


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
        descriptor = _v0818_database_descriptor(url)
        # The ledger row's descriptor carries v0.8.18's keys, and the sink
        # compares the marker evidence's descriptor with it.
        _require_v0818_descriptor_shape(json.loads(_marker_descriptor_json(url)))
        marker = _database_evidence(descriptor)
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


# Produced by v0.8.18's own encoder and attempt-record constructor, in an
# installed v0.8.18 package (canonical version sha256-rfc8785-v2). The first is
# exactly 64 KiB, which v0.8.18's attempt record accepted (one byte more it
# refused); the second carries float(2**60) in its evidence.
_DATA = Path(__file__).parent / "data"
_V0818_EDGE_ENVELOPE = ("v0818-commit-envelope-65536.json", 65_536, "7f701bc0bad2556eadbda081c23062eb4f049e84d69a4153426a216cb58696e8")
_V0818_DOUBLE_ENVELOPE = (
    "v0818-commit-envelope-double-2-60.json",
    329,
    "8babedb75d1aa491e66b81521009a855d0c6fa1139ab71bf1a4bb648d40892e8",
)


def _v0818_envelope(name: str, length: int, digest: str) -> bytes:
    raw = (_DATA / name).read_bytes()
    assert len(raw) == length
    assert sha256(raw).hexdigest() == digest
    return raw


@pytest.mark.parametrize(
    ("name", "length", "digest"),
    [pytest.param(*_V0818_EDGE_ENVELOPE, id="at-the-64-kib-bound"), pytest.param(*_V0818_DOUBLE_ENVELOPE, id="double-beyond-safe-range")],
)
def test_a_v0818_commit_envelope_decodes_and_re_encodes_to_the_same_bytes(name: str, length: int, digest: str) -> None:
    raw = _v0818_envelope(name, length, digest)

    result = decode_sink_effect_returned_result(SinkEffectAttemptAction.COMMIT, raw.decode("utf-8"))

    assert type(result) is SinkEffectCommitResult
    assert canonical_json(encode_sink_effect_returned_result(result)).encode("utf-8") == raw


def test_a_v0818_commit_envelope_reads_back_its_double_beyond_the_safe_range_as_that_double() -> None:
    raw = _v0818_envelope(*_V0818_DOUBLE_ENVELOPE)

    result = decode_sink_effect_returned_result(SinkEffectAttemptAction.COMMIT, raw.decode("utf-8"))

    assert type(result) is SinkEffectCommitResult
    weight = result.evidence["weight"]
    assert type(weight) is float
    assert weight == float(2**60)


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
        _require_v0818_database_shape(stored)
        descriptor = _v0818_database_descriptor(url)
        seeded = _reconcile_envelope(descriptor, _database_evidence(descriptor))
        _store_attempt_bytes(db, attempt_id, _one_byte_longer(seeded) if mutate else seeded)

        coordinator = SinkEffectCoordinator(factory=factory, worker_id="worker-a", coordination_token=leader_token_for(db, run_id))
        if mutate:
            with pytest.raises(LandscapeRecordError, match="finalization evidence differs from the returned attempt winner"):
                coordinator.execute(request, database_sink(url))
            return
        result = coordinator.execute(request, database_sink(url))

        assert result.effect.state.value == "finalized"
        assert database_counts(url) == (_ROWS, _ROWS, 1)
    finally:
        db.close()
