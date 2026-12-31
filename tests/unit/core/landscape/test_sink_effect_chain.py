"""What an output's earlier effects left at its target: only finished ones that published count."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from sqlalchemy import delete, select, update

from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import SinkEffectDescriptorMode, SinkEffectState
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError, SinkEffectPredecessorOpenError
from elspeth.core.landscape.execution.sink_effect_chain import decode_sink_effect_plan
from elspeth.core.landscape.execution.sink_effect_lifecycle import _plan_json
from elspeth.core.landscape.schema import artifacts_table, sink_effects_table
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db
from tests.unit.core.landscape.test_sink_effect_finalization import _descriptor, _prepared, _request
from tests.unit.core.landscape.test_sink_effect_lifecycle import _reserved

_NEXT = "f" * 64


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    db = make_landscape_db()
    try:
        yield db
    finally:
        db.close()


def _finalized(db: LandscapeDB) -> str:
    factory = make_factory(db)
    effect, members, lease = _prepared(factory, count=1, replacing_target=True)
    factory.execution.sink_effects.finalize(
        _request(factory, effect, members, lease), coordination_token=leader_coordination_token(factory, effect.run_id)
    )
    return effect.effect_id


def _nothing_published(db: LandscapeDB, kind: str | None) -> None:
    """Record the one effect as one that wrote nothing, for the reason ``kind``."""
    with db.engine.begin() as conn:
        plan = decode_sink_effect_plan(conn.scalar(select(sink_effects_table.c.plan_json)))
        if kind is not None:
            plan = replace(plan, descriptor_mode=SinkEffectDescriptorMode.NO_PUBLICATION, safe_evidence={"publication_kind": kind})
        conn.execute(update(sink_effects_table).values(plan_json=_plan_json(plan)))
        conn.execute(update(artifacts_table).values(publication_performed=False, publication_evidence_kind="inherited"))


def _before(db: LandscapeDB, predecessor: str | None) -> ArtifactDescriptor | None:
    return make_factory(db).execution.sink_effects.published_before(_NEXT, predecessor_effect_id=predecessor)


def test_no_earlier_effect_left_nothing(db: LandscapeDB) -> None:
    assert _before(db, None) is None


def test_an_earlier_effect_that_published_left_its_file(db: LandscapeDB) -> None:
    assert _before(db, _finalized(db)) == _descriptor()


@pytest.mark.parametrize("kind", ["virtual", "inherited"])
def test_an_earlier_effect_without_a_publication_left_nothing(db: LandscapeDB, kind: str) -> None:
    predecessor = _finalized(db)
    _nothing_published(db, kind)
    assert _before(db, predecessor) is None


def test_an_earlier_effect_that_found_its_own_bytes_vouches_for_them(db: LandscapeDB) -> None:
    predecessor = _finalized(db)
    _nothing_published(db, "reaffirmed")
    assert _before(db, predecessor) == _descriptor()


@pytest.mark.parametrize("state", [SinkEffectState.RESERVED, SinkEffectState.IN_FLIGHT])
def test_an_earlier_effect_that_is_still_open_gives_no_answer(db: LandscapeDB, state: SinkEffectState) -> None:
    """Also one in flight whose outcome is unknown: it may have published."""
    factory = make_factory(db)
    effect = _reserved(factory) if state is SinkEffectState.RESERVED else _prepared(factory, count=1)[0]
    stored = factory.execution.sink_effects.get_effect(effect.effect_id)
    assert stored is not None and stored.state is state
    with pytest.raises(SinkEffectPredecessorOpenError, match="is waiting for predecessor"):
        _before(db, effect.effect_id)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("no_artifact", "missing its artifact"),
        ("no_kind", "missing publication evidence"),
        ("no_plan", "missing its durable plan"),
        ("other_type", "invalid artifact type"),
        ("no_effect", "predecessor disappeared"),
    ],
)
def test_a_damaged_record_gives_no_answer(db: LandscapeDB, damage: str, message: str) -> None:
    predecessor = _finalized(db)
    if damage in {"no_kind", "no_plan"}:
        _nothing_published(db, None)
    with db.engine.begin() as conn:
        if damage == "no_artifact":
            conn.execute(delete(artifacts_table))
        elif damage == "other_type":
            conn.execute(update(artifacts_table).values(artifact_type="other"))
        elif damage == "no_plan":
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
            conn.execute(update(sink_effects_table).values(plan_json=None))
    with pytest.raises(LandscapeRecordError, match=message):
        _before(db, "e" * 64 if damage == "no_effect" else predecessor)
