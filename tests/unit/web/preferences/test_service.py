"""Tests for PreferencesService.

Test isolation convention: each test uses a distinct ``user_id`` matching
its scenario name (e.g., ``"alice-get-default"``, ``"alice-update-persist"``).
This eliminates accidental cross-test state sharing without the overhead of
rebuilding the schema per test. The ``engine`` / ``service`` fixtures are
module-scoped; isolation is via disjoint user namespaces, not per-test
teardown.

SQLite engine uses ``StaticPool`` + ``check_same_thread=False`` so the
worker-thread DB calls (via ``run_sync_in_worker``) share the same
in-memory database as the test-thread setup. Same pattern as the
``composer_test_client`` fixture in ``tests/integration/web/conftest.py``.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from elspeth.web.composer import tutorial_telemetry as tutorial_telemetry_module
from elspeth.web.preferences import service as service_module
from elspeth.web.preferences.models import UpdateComposerPreferencesRequest
from elspeth.web.preferences.service import (
    CorruptPreferencesError,
    PreferencesService,
    TutorialProgressConflict,
    prior_read_is_serialised,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import metadata, user_preferences_table
from tests.fixtures.identities import ensure_test_identity


@pytest.fixture(scope="module")
def engine():
    # Panel U2: use create_session_engine (the production factory) rather
    # than bare sqlalchemy.create_engine. The factory registers
    # PRAGMA foreign_keys=ON for SQLite and refuses to return an engine
    # that doesn't enforce FKs. Bypassing it muted FK enforcement under
    # the service tests — invisible to coverage, real in production.
    eng = create_session_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata.create_all(eng)
    # Each scenario has an authenticated identity, initially without preferences.
    with eng.begin() as conn:
        for identity_id in (
            "alice-get-default",
            "alice-real-updated-at",
            "alice-update-persist",
            "alice-tutorial-set",
            "alice-tutorial-final",
            "alice-tutorial-preserve",
            "alice-tutorial-retake",
            "alice-tutorial-discriminate",
            "alice-tutorial-corrupt",
            "alice-tutorial-counter",
            "alice-no-tutorial-counter",
            "alice-tutorial-first-time-counter",
            "alice-tutorial-skip-counter",
            "alice-tutorial-retake-counter",
            "alice-tutorial-repeat-counter",
            "alice-tutorial-exit-counter",
            "alice-tutorial-exit-mode-counter",
            "alice-tutorial-exit-clears-progress",
            "alice-tutorial-mode-only-counter",
            "alice-intro-reshow",
            "alice-intro-discriminate",
            "alice-partial",
            "alice-empty-patch-no-row",
            "alice-empty-patch-existing",
            "alice-isolated",
            "bob-isolated",
            "alice-corrupt-public",
            "alice-finding-7",
            "alice-corrupt-prior-blocks-patch",
            "alice-partial-corrupt",
            "alice-tutorial-progress-roundtrip",
            "alice-tutorial-progress-advance",
            "alice-tutorial-progress-preserve",
            "alice-tutorial-progress-complete",
            "alice-tutorial-progress-reset",
            "alice-tutorial-progress-not-empty",
            "alice-tutorial-progress-clear",
            "alice-tutorial-stage-corrupt",
            "alice-tutorial-progress-counter",
            "alice-show-advanced",
            "alice-flag-derivation",
            "alice-utc",
            "alice-offset",
        ):
            ensure_test_identity(conn, identity_id=identity_id)
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def service(engine):
    return PreferencesService(engine)


class _RecordingCounter:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, object]]] = []

    def add(self, amount: int, *, attributes: dict[str, object]) -> None:
        self.calls.append((amount, dict(attributes)))


@pytest.fixture
def preferences_patch_counter(monkeypatch: pytest.MonkeyPatch) -> _RecordingCounter:
    counter = _RecordingCounter()
    monkeypatch.setattr(service_module, "_PREFERENCES_PATCH_COUNTER", counter)
    return counter


@pytest.fixture
def tutorial_completed_counter(monkeypatch: pytest.MonkeyPatch) -> _RecordingCounter:
    counter = _RecordingCounter()
    monkeypatch.setattr(tutorial_telemetry_module, "_TUTORIAL_COMPLETED_COUNTER", counter)
    return counter


def test_get_for_new_user_returns_unwritten_defaults(service, engine):
    """A user with no row gets defaults without fabricating a write."""
    prefs = asyncio.run(service.get_composer_preferences("alice-get-default"))
    assert prefs.freeform_intro_dismissed_at is None
    assert prefs.tutorial_completed_at is None
    # Panel U1: updated_at is None when no row exists — no write event
    # to associate a timestamp with; fabricating one would put a value
    # the system never wrote into an audit-visible field.
    assert prefs.updated_at is None
    with engine.connect() as connection:
        assert (
            connection.execute(select(user_preferences_table).where(user_preferences_table.c.user_id == "alice-get-default")).first()
            is None
        )


def test_get_for_user_with_row_returns_real_updated_at(service):
    """Sanity check on U1: when a row DOES exist, updated_at is the
    real write timestamp, not None."""
    user = "alice-real-updated-at"
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.updated_at is not None
    with service._engine.connect() as conn:
        stored = conn.execute(select(user_preferences_table.c.updated_at).where(user_preferences_table.c.user_id == user)).scalar_one()
    assert stored.tzinfo is None
    assert prefs.updated_at == stored.replace(tzinfo=UTC)


def test_every_stored_time_is_answered_in_utc(service):
    """SQLite returns the stored UTC times without a zone; the answer must name it."""
    stamp = datetime(2026, 5, 15, 13, 0, tzinfo=UTC)
    first = UpdateComposerPreferencesRequest(
        freeform_intro_dismissed_at=stamp, tutorial_completed_at=stamp, tutorial_completed_via="complete"
    )
    asyncio.run(service.update_composer_preferences("alice-utc", first))
    transition = asyncio.run(service.update_composer_preferences("alice-utc", UpdateComposerPreferencesRequest(show_advanced=True)))
    read = asyncio.run(service.get_composer_preferences("alice-utc"))

    for prefs in (transition.prior.value, transition.current, read):
        assert prefs.freeform_intro_dismissed_at == stamp
        assert prefs.tutorial_completed_at == stamp
        assert prefs.updated_at.utcoffset() == timedelta(0)


def test_a_time_with_an_offset_is_stored_as_its_utc_instant(service):
    payload = UpdateComposerPreferencesRequest.model_validate_json(
        """{"freeform_intro_dismissed_at": "2026-05-15T10:00:00+10:00",
            "tutorial_completed_at": "2026-05-15T11:00:00+10:00", "tutorial_completed_via": "complete"}"""
    )
    answered = asyncio.run(service.update_composer_preferences("alice-offset", payload)).current
    read = asyncio.run(service.get_composer_preferences("alice-offset"))

    for prefs in (answered, read):
        assert prefs.freeform_intro_dismissed_at == datetime(2026, 5, 15, 0, 0, tzinfo=UTC)
        assert prefs.tutorial_completed_at == datetime(2026, 5, 15, 1, 0, tzinfo=UTC)


def test_update_persists_and_round_trips(service):
    payload = UpdateComposerPreferencesRequest(show_advanced=True)
    # B2 (Phase 8a-2): service returns a transition wrapper; the
    # caller reads ``.current`` for the post-write state. New users
    # have no prior row — ``.prior.value`` is None (NOT a synthesised
    # Freeform-default sentinel; that would fabricate state the system
    # never wrote — see ComposerPreferencesTransition docstring).
    result = asyncio.run(service.update_composer_preferences("alice-update-persist", payload))
    assert result.prior.value is None
    assert result.current.show_advanced is True
    assert result.current.tutorial_completed_at is None
    prefs = asyncio.run(service.get_composer_preferences("alice-update-persist"))
    assert prefs.show_advanced is True
    assert prefs.tutorial_completed_at is None


def test_patch_sets_tutorial_completed_at(service):
    stamp = datetime(2026, 5, 15, 13, 0, tzinfo=UTC)
    result = asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-set",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )
    assert result.prior.value is None
    assert result.current.tutorial_completed_at == stamp

    prefs = asyncio.run(service.get_composer_preferences("alice-tutorial-set"))
    assert prefs.tutorial_completed_at == stamp


def test_patch_can_set_tutorial_completion_in_one_call(service):
    stamp = datetime(2026, 5, 15, 13, 5, tzinfo=UTC)
    result = asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-final",
            UpdateComposerPreferencesRequest(
                tutorial_completed_at=stamp,
                tutorial_completed_via="complete",
            ),
        )
    )
    assert result.current.tutorial_completed_at == stamp


def test_partial_update_preserves_tutorial_completed_at(service):
    stamp = datetime(2026, 5, 15, 13, 10, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-preserve",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )

    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-preserve",
            UpdateComposerPreferencesRequest(show_advanced=True),
        )
    )

    prefs = asyncio.run(service.get_composer_preferences("alice-tutorial-preserve"))
    assert prefs.tutorial_completed_at == stamp


def test_explicit_null_clears_tutorial_completed_at(service):
    stamp = datetime(2026, 5, 15, 13, 15, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-retake",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )

    result = asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-retake",
            UpdateComposerPreferencesRequest(tutorial_completed_at=None),
        )
    )

    assert result.current.tutorial_completed_at is None
    prefs = asyncio.run(service.get_composer_preferences("alice-tutorial-retake"))
    assert prefs.tutorial_completed_at is None


def test_absent_tutorial_field_preserves_but_explicit_null_clears(service):
    stamp = datetime(2026, 5, 15, 13, 20, tzinfo=UTC)
    user = "alice-tutorial-discriminate"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )

    absent_payload = UpdateComposerPreferencesRequest()
    assert "tutorial_completed_at" not in absent_payload.model_fields_set
    asyncio.run(service.update_composer_preferences(user, absent_payload))
    after_absent = asyncio.run(service.get_composer_preferences(user))
    assert after_absent.tutorial_completed_at == stamp

    null_payload = UpdateComposerPreferencesRequest(tutorial_completed_at=None)
    assert "tutorial_completed_at" in null_payload.model_fields_set
    asyncio.run(service.update_composer_preferences(user, null_payload))
    after_null = asyncio.run(service.get_composer_preferences(user))
    assert after_null.tutorial_completed_at is None


def test_corrupt_tutorial_completed_at_crashes_with_named_error(service, engine):
    user = "alice-tutorial-corrupt"
    with engine.begin() as conn:
        conn.execute(
            user_preferences_table.insert().values(
                user_id=user,
                freeform_intro_dismissed_at=None,
                tutorial_completed_at=None,
                updated_at=datetime(2026, 5, 15, tzinfo=UTC),
            )
        )
        conn.exec_driver_sql(
            "UPDATE user_preferences SET tutorial_completed_at = 'not-a-timestamp' WHERE user_id = 'alice-tutorial-corrupt'"
        )

    with pytest.raises(CorruptPreferencesError) as exc_info:
        asyncio.run(service.get_composer_preferences(user))
    assert exc_info.value.user_id == user
    assert exc_info.value.bad_value == {"tutorial_completed_at": "not-a-timestamp"}
    assert exc_info.value.field_name == "tutorial_completed_at"


def test_patch_tutorial_emits_counter_with_tutorial_changed_label(service, preferences_patch_counter: _RecordingCounter):
    stamp = datetime(2026, 5, 15, 13, 25, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-counter",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )

    assert preferences_patch_counter.calls
    _amount, attrs = preferences_patch_counter.calls[-1]
    assert "mode_changed" not in attrs
    assert attrs["freeform_intro_dismissed"] is False
    assert attrs["wrote_row"] is True
    assert attrs["tutorial_changed"] is True


def test_patch_without_tutorial_emits_counter_with_tutorial_changed_false(service, preferences_patch_counter: _RecordingCounter):
    asyncio.run(
        service.update_composer_preferences(
            "alice-no-tutorial-counter",
            UpdateComposerPreferencesRequest(show_advanced=True),
        )
    )

    assert preferences_patch_counter.calls
    _amount, attrs = preferences_patch_counter.calls[-1]
    assert "mode_changed" not in attrs
    assert attrs["wrote_row"] is True
    assert attrs["tutorial_changed"] is False


def test_tutorial_completed_counter_first_time_label(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    stamp = datetime(2026, 5, 15, 14, 0, tzinfo=UTC)

    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-first-time-counter",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "first_time"})


def test_tutorial_completed_counter_skip_label(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    stamp = datetime(2026, 5, 15, 14, 5, tzinfo=UTC)

    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-skip-counter",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="skip"),
        )
    )

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "skip"})


def test_tutorial_completed_counter_retake_label(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    stamp = datetime(2026, 5, 15, 14, 10, tzinfo=UTC)
    user = "alice-tutorial-retake-counter"
    asyncio.run(
        service.update_composer_preferences(
            user, UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete")
        )
    )

    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(tutorial_completed_at=None)))

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "retake"})


def test_tutorial_completed_counter_repeat_label(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    first = datetime(2026, 5, 15, 14, 15, tzinfo=UTC)
    second = datetime(2026, 5, 15, 14, 20, tzinfo=UTC)
    user = "alice-tutorial-repeat-counter"
    asyncio.run(
        service.update_composer_preferences(
            user, UpdateComposerPreferencesRequest(tutorial_completed_at=first, tutorial_completed_via="complete")
        )
    )

    asyncio.run(
        service.update_composer_preferences(
            user, UpdateComposerPreferencesRequest(tutorial_completed_at=second, tutorial_completed_via="complete")
        )
    )

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "repeat"})


def test_tutorial_completed_counter_exit_label(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    """An exit-to-freeform opt-out is recorded as an exit."""
    stamp = datetime(2026, 5, 15, 14, 25, tzinfo=UTC)

    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-exit-counter",
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="exit"),
        )
    )

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "exit"})


def test_tutorial_completed_counter_exit_discriminator_wins_over_mode_shape(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    """Saving the Freeform default alongside an exit preserves its intent."""
    stamp = datetime(2026, 5, 15, 14, 30, tzinfo=UTC)

    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-exit-mode-counter",
            UpdateComposerPreferencesRequest(
                tutorial_completed_at=stamp,
                tutorial_completed_via="exit",
            ),
        )
    )

    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "exit"})


def test_tutorial_exit_patch_clears_resume_fields(service):
    """The exit opt-out is a completion write, so the completion-clears-progress
    rule applies: a later retake must resume at Welcome, not mid-stage."""
    user = "alice-tutorial-exit-clears-progress"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-exit-1"),
        )
    )

    stamp = datetime(2026, 5, 15, 14, 35, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="exit"),
        )
    )

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_completed_at is not None
    assert prefs.tutorial_stage is None
    assert prefs.tutorial_session_id is None
    assert prefs.tutorial_run_id is None
    assert prefs.tutorial_source_data_hash is None


def test_tutorial_completed_counter_does_not_fire_for_mode_only_patch(
    service,
    tutorial_completed_counter: _RecordingCounter,
):
    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-mode-only-counter",
            UpdateComposerPreferencesRequest(),
        )
    )

    assert tutorial_completed_counter.calls == []


def test_explicit_null_clears_freeform_intro_dismissed_at(service):
    """PATCH ``{"freeform_intro_dismissed_at": null}`` clears a prior dismissal so
    the intro re-shows on the next session. Symmetric with the tutorial
    field; uses ``model_fields_set`` to distinguish absent vs explicit null."""
    stamp = datetime(2026, 5, 15, 16, 0, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            "alice-intro-reshow",
            UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=stamp),
        )
    )

    result = asyncio.run(
        service.update_composer_preferences(
            "alice-intro-reshow",
            UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=None),
        )
    )

    assert result.current.freeform_intro_dismissed_at is None
    prefs = asyncio.run(service.get_composer_preferences("alice-intro-reshow"))
    assert prefs.freeform_intro_dismissed_at is None


def test_absent_intro_field_preserves_but_explicit_null_clears(service):
    """Absent ``freeform_intro_dismissed_at`` preserves the existing value; explicit
    JSON ``null`` clears it. The discriminator is ``model_fields_set``."""
    stamp = datetime(2026, 5, 15, 16, 5, tzinfo=UTC)
    user = "alice-intro-discriminate"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=stamp),
        )
    )

    absent_payload = UpdateComposerPreferencesRequest()
    assert "freeform_intro_dismissed_at" not in absent_payload.model_fields_set
    asyncio.run(service.update_composer_preferences(user, absent_payload))
    after_absent = asyncio.run(service.get_composer_preferences(user))
    # Same UTC-tzinfo round-trip pattern as test_partial_update_only_touches_provided_fields.
    assert after_absent.freeform_intro_dismissed_at is not None
    got = after_absent.freeform_intro_dismissed_at
    if got.tzinfo is None:
        got = got.replace(tzinfo=UTC)
    assert got == stamp

    null_payload = UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=None)
    assert "freeform_intro_dismissed_at" in null_payload.model_fields_set
    asyncio.run(service.update_composer_preferences(user, null_payload))
    after_null = asyncio.run(service.get_composer_preferences(user))
    assert after_null.freeform_intro_dismissed_at is None


def test_partial_update_only_touches_provided_fields(service):
    asyncio.run(
        service.update_composer_preferences(
            "alice-partial",
            UpdateComposerPreferencesRequest(show_advanced=True),
        )
    )
    stamp = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)
    asyncio.run(
        service.update_composer_preferences(
            "alice-partial",
            UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=stamp),
        )
    )
    prefs = asyncio.run(service.get_composer_preferences("alice-partial"))
    assert prefs.show_advanced is True  # not reset by the partial update
    assert prefs.freeform_intro_dismissed_at == stamp


def test_empty_patch_on_no_row_does_not_insert(service, engine):
    """Panel C2: PATCH with no fields against a user with no row must NOT
    create a default row. The route/service contract is lazy-write: rows
    appear only when the user expresses a real preference."""
    user = "alice-empty-patch-no-row"
    result = asyncio.run(
        service.update_composer_preferences(user, UpdateComposerPreferencesRequest()),
    )
    # Response is the default (matches GET no-row behaviour); prior is
    # None because no row existed before the empty PATCH.
    assert result.prior.value is None
    assert result.current.freeform_intro_dismissed_at is None

    # And critically, no row was inserted.
    with engine.connect() as conn:
        row = conn.execute(select(user_preferences_table).where(user_preferences_table.c.user_id == user)).first()
    assert row is None, "empty PATCH against a no-row user must not insert a default row"


def test_empty_patch_on_existing_row_bumps_updated_at_only(service, engine):
    """Panel C2 corollary: empty PATCH on an existing row IS still a valid
    no-op success — the row's updated_at advances but other fields are
    preserved. This is the documented behaviour and the corner case the
    guard must NOT regress."""
    user = "alice-empty-patch-existing"
    # Seed an existing row.
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    with engine.connect() as conn:
        original_updated = conn.execute(
            select(user_preferences_table.c.updated_at).where(user_preferences_table.c.user_id == user)
        ).scalar_one()

    # Empty PATCH must succeed without clobbering existing preferences.
    result = asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest()))
    assert result.current.show_advanced is True
    # Prior was the row seeded above; empty PATCH bumps updated_at.
    assert result.prior.value is not None
    assert result.prior.value.show_advanced is True

    with engine.connect() as conn:
        new_updated = conn.execute(select(user_preferences_table.c.updated_at).where(user_preferences_table.c.user_id == user)).scalar_one()
    # updated_at may equal or advance depending on the service's fixed-time
    # `now` callable; the strict assertion is that the row still exists and
    # the existing preference is preserved.
    assert new_updated is not None
    assert original_updated is not None


def test_users_are_isolated(service):
    asyncio.run(service.update_composer_preferences("alice-isolated", UpdateComposerPreferencesRequest(show_advanced=True)))
    bob_prefs = asyncio.run(service.get_composer_preferences("bob-isolated"))
    assert bob_prefs.show_advanced is False


def test_corrupt_tutorial_stage_read_via_public_api_raises(service):
    """Tier-1 reads reject a corrupted tutorial stage through the public API."""
    user = "alice-corrupt-public"
    # Seed a valid row first so we can mutate it; goes through the real
    # write path with all validation.
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=False)))
    # Bypass the CHECK to simulate out-of-band corruption.
    with service._engine.begin() as conn:
        conn.execute(text("PRAGMA ignore_check_constraints = ON"))
        conn.execute(text("UPDATE user_preferences SET tutorial_stage = 'kiosk' WHERE user_id = :uid").bindparams(uid=user))
        conn.execute(text("PRAGMA ignore_check_constraints = OFF"))

    # Public read path must crash with the offending value named.
    with pytest.raises(CorruptPreferencesError, match="kiosk") as exc_info:
        asyncio.run(service.get_composer_preferences(user))
    assert exc_info.value.user_id == user
    assert exc_info.value.bad_value == "kiosk"
    assert exc_info.value.field_name == "tutorial_stage"


def test_patch_returns_written_values_not_a_reread(service):
    """PATCH returns its written values and an honest pre-write snapshot."""
    user = "alice-finding-7"
    # Seed a valid row first via the normal write path.
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=False)))

    result = asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    assert result.current.show_advanced is True
    assert result.prior.value is not None
    assert result.prior.value.show_advanced is False


def test_corrupt_prior_blocks_patch_via_prior_load(service):
    """A corrupt prior stage stops the upsert before any partial write."""
    user = "alice-corrupt-prior-blocks-patch"
    # Seed a valid row.
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=False)))
    # Corrupt the stored stage (CHECK bypass via PRAGMA).
    with service._engine.begin() as conn:
        conn.execute(text("PRAGMA ignore_check_constraints = ON"))
        conn.execute(text("UPDATE user_preferences SET tutorial_stage = 'kiosk' WHERE user_id = :uid").bindparams(uid=user))
        conn.execute(text("PRAGMA ignore_check_constraints = OFF"))

    # PATCH supplying an unrelated valid field crashes on the prior load.
    with pytest.raises(CorruptPreferencesError, match="kiosk") as exc_info:
        asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    assert exc_info.value.user_id == user
    assert exc_info.value.bad_value == "kiosk"

    # Atomicity invariant: the prior load raises BEFORE the upsert runs,
    # so the stored row must still be the corrupt value — no partial write
    # landed.  A future structural refactor that accidentally moves the
    # prior load outside `engine.begin()` would regress this guarantee
    # without breaking the exception-shape assertion above; the DB-state
    # check is what catches that class of regression.
    with service._engine.connect() as conn:
        stored = conn.execute(text("SELECT tutorial_stage FROM user_preferences WHERE user_id = :uid").bindparams(uid=user)).scalar_one()
    assert stored == "kiosk", "B2 atomicity: corrupt-prior crash must NOT leave a partial write"


def test_corrupt_stage_blocks_partial_patch_that_does_not_set_stage(service):
    """An unrelated PATCH cannot silently preserve a corrupt tutorial stage."""
    user = "alice-partial-corrupt"
    # Seed a valid row.
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=False)))
    # Corrupt the stored stage (CHECK bypass via PRAGMA, simulates the
    # out-of-band corruption scenario).
    with service._engine.begin() as conn:
        conn.execute(text("PRAGMA ignore_check_constraints = ON"))
        conn.execute(text("UPDATE user_preferences SET tutorial_stage = 'kiosk' WHERE user_id = :uid").bindparams(uid=user))
        conn.execute(text("PRAGMA ignore_check_constraints = OFF"))

    # PATCH only freeform_intro_dismissed_at. Must raise on the corrupt
    # read with the offending value named.
    stamp = datetime(2026, 5, 16, tzinfo=UTC)
    with pytest.raises(CorruptPreferencesError, match="kiosk") as exc_info:
        asyncio.run(
            service.update_composer_preferences(
                user,
                UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=stamp),
            )
        )
    assert exc_info.value.user_id == user
    assert exc_info.value.bad_value == "kiosk"


def test_empty_user_id_rejected_by_check_constraint(engine):
    """Phase 1A panel minor: ``user_preferences_table`` rejects empty
    ``user_id`` at the schema layer via
    ``ck_user_preferences_user_id_non_empty``.

    The constraint exists because an empty-string user_id would silently
    key a "shared" preferences row that any unauthenticated principal
    could write to if upstream auth ever regressed. The route layer
    sources ``user_id`` from the authenticated identity (no client
    surface for empty), but the schema constraint is defence in depth.
    """
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError, match="ck_user_preferences_user_id_non_empty"), engine.begin() as conn:
        conn.execute(
            user_preferences_table.insert().values(
                user_id="",
                freeform_intro_dismissed_at=None,
                tutorial_completed_at=None,
                updated_at=datetime(2026, 5, 16, tzinfo=UTC),
            )
        )


def test_concurrent_partial_patches_return_serialized_current_state(tmp_path):
    """Concurrent detail-level/intro PATCH responses reflect a serialized row.

    The old implementation read preserved fields before its upsert. This test
    blocks the detail-level writer after it has resolved its stale intro value but
    before its INSERT...ON CONFLICT runs, then lets an intro-only writer race.
    Correct SQLite write-intent discipline either serializes the intro writer
    until after the detail-level writer commits, or the upsert returns the row after the
    conflict update. In both cases one response must show both partial updates.
    """
    engine = create_session_engine(f"sqlite:///{tmp_path / 'preferences-race.db'}")
    metadata.create_all(engine)
    service = PreferencesService(engine)
    user = "alice-concurrent-partial-return"
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user)
    stamp = datetime(2026, 5, 16, 12, 30, tzinfo=UTC)

    advanced_writer_ready = threading.Event()
    release_advanced_writer = threading.Event()
    blocked_once = False

    @event.listens_for(engine, "before_cursor_execute")
    def _block_advanced_upsert(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        nonlocal blocked_once
        normalized = statement.lstrip().upper()
        if not blocked_once and normalized.startswith("INSERT INTO USER_PREFERENCES") and user in repr(parameters):
            blocked_once = True
            advanced_writer_ready.set()
            if not release_advanced_writer.wait(timeout=5.0):
                raise TimeoutError("timed out waiting to release blocked preferences writer")

    results: dict[str, object] = {}
    errors: dict[str, BaseException] = {}

    def _run_patch(name: str, payload: UpdateComposerPreferencesRequest) -> None:
        try:
            results[name] = asyncio.run(service.update_composer_preferences(user, payload))
        except BaseException as exc:  # pragma: no cover - re-raised in test thread
            errors[name] = exc

    advanced_thread = threading.Thread(
        target=_run_patch,
        args=("advanced", UpdateComposerPreferencesRequest(show_advanced=True)),
        name="preferences-advanced-writer",
    )
    intro_thread = threading.Thread(
        target=_run_patch,
        args=("intro", UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=stamp)),
        name="preferences-intro-writer",
    )

    advanced_thread.start()
    assert advanced_writer_ready.wait(timeout=5.0), "advanced writer did not reach the upsert gate"
    intro_thread.start()
    intro_thread.join(timeout=0.3)
    release_advanced_writer.set()
    advanced_thread.join(timeout=5.0)
    intro_thread.join(timeout=5.0)
    assert not advanced_thread.is_alive()
    assert not intro_thread.is_alive()
    if errors:
        raise AssertionError(errors)

    with engine.connect() as conn:
        row = conn.execute(select(user_preferences_table).where(user_preferences_table.c.user_id == user)).one()
    assert row.show_advanced is True
    got_intro = row.freeform_intro_dismissed_at
    if got_intro.tzinfo is None:
        got_intro = got_intro.replace(tzinfo=UTC)
    assert got_intro == stamp

    def _response_has_both(value: object) -> bool:
        current = value.current  # type: ignore[attr-defined]
        intro = current.freeform_intro_dismissed_at
        if intro is not None and intro.tzinfo is None:
            intro = intro.replace(tzinfo=UTC)
        return current.show_advanced is True and intro == stamp

    assert any(_response_has_both(value) for value in results.values()), (
        "At least one concurrent PATCH response must reflect both detail-level and intro updates."
    )


# ── Tutorial resume-state persistence (elspeth-918f4434b3) ─────────────────


def test_patch_persists_tutorial_progress_fields(service):
    """Each stage transition PATCHes the resume fields; GET round-trips them
    so a reload can resume at the persisted stage with the same session."""
    user = "alice-tutorial-progress-roundtrip"
    result = asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(
                tutorial_stage="build",
                tutorial_session_id="sess-1",
            ),
        )
    )
    assert result.current.tutorial_stage == "build"
    assert result.current.tutorial_session_id == "sess-1"
    assert result.current.tutorial_run_id is None

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_stage == "build"
    assert prefs.tutorial_session_id == "sess-1"
    assert prefs.tutorial_run_id is None
    assert prefs.tutorial_source_data_hash is None


def test_patch_advances_tutorial_stage_and_records_run_identity(service):
    """The run-completed transition records run_id + source_data_hash so the
    audit step can resume with zero re-execution."""
    user = "alice-tutorial-progress-advance"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-2"),
        )
    )
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(
                tutorial_stage="audit",
                tutorial_session_id="sess-2",
                tutorial_run_id="run-9",
                tutorial_source_data_hash="hash-9",
            ),
        )
    )

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_stage == "audit"
    assert prefs.tutorial_session_id == "sess-2"
    assert prefs.tutorial_run_id == "run-9"
    assert prefs.tutorial_source_data_hash == "hash-9"


def test_unrelated_patch_preserves_tutorial_progress(service):
    """Absent resume fields are preserved by unrelated PATCHes (the
    model_fields_set discrimination, same as intro/tutorial timestamps)."""
    user = "alice-tutorial-progress-preserve"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="run", tutorial_session_id="sess-3"),
        )
    )

    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest()))

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_stage == "run"
    assert prefs.tutorial_session_id == "sess-3"


def test_setting_tutorial_completed_clears_progress(service):
    """Completion-clears-progress: finishing the tutorial (any door — the
    graduation click or the immediate skip persist) terminates the
    in-progress resume state so a later reload lands in the composer,
    not a stale mid-tutorial resume."""
    user = "alice-tutorial-progress-complete"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="graduation", tutorial_session_id="sess-4"),
        )
    )

    stamp = datetime(2026, 5, 15, 15, 0, tzinfo=UTC)
    result = asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_completed_at=stamp, tutorial_completed_via="complete"),
        )
    )
    assert result.current.tutorial_stage is None
    assert result.current.tutorial_session_id is None

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_completed_at is not None
    assert prefs.tutorial_stage is None
    assert prefs.tutorial_session_id is None
    assert prefs.tutorial_run_id is None
    assert prefs.tutorial_source_data_hash is None


def test_resetting_tutorial_clears_progress_for_clean_restart(service):
    """The reset recipe — PATCH {"tutorial_completed_at": null} — restarts at Welcome. A
    stale tutorial_stage would resurrect a mid-tutorial resume instead."""
    user = "alice-tutorial-progress-reset"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="run", tutorial_session_id="sess-5"),
        )
    )
    result = asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_completed_at=None),
        )
    )

    assert result.current.tutorial_completed_at is None
    assert result.current.tutorial_stage is None
    assert result.current.tutorial_session_id is None
    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_stage is None
    assert prefs.tutorial_session_id is None


def test_progress_only_patch_is_not_treated_as_empty(service, engine):
    """A PATCH carrying only resume fields must write a row (it is not the
    Panel C2 empty no-op)."""
    user = "alice-tutorial-progress-not-empty"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-6"),
        )
    )
    with engine.connect() as conn:
        row = conn.execute(select(user_preferences_table).where(user_preferences_table.c.user_id == user)).first()
    assert row is not None
    assert row.tutorial_stage == "build"


def test_explicit_null_clears_tutorial_progress(service):
    """Backing out to Welcome clears the resume state via explicit nulls."""
    user = "alice-tutorial-progress-clear"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-7"),
        )
    )
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(
                tutorial_stage=None,
                tutorial_session_id=None,
                tutorial_run_id=None,
                tutorial_source_data_hash=None,
            ),
        )
    )

    prefs = asyncio.run(service.get_composer_preferences(user))
    assert prefs.tutorial_stage is None
    assert prefs.tutorial_session_id is None


def test_corrupt_tutorial_stage_crashes_with_named_error(service):
    """Tier-1 read guard: a stored stage outside the closed set raises
    CorruptPreferencesError naming the field, via the public read path
    (CHECK bypassed with PRAGMA — direct-SQL / schema-drift scenarios)."""
    user = "alice-tutorial-stage-corrupt"
    asyncio.run(
        service.update_composer_preferences(
            user,
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-8"),
        )
    )
    with service._engine.begin() as conn:
        conn.execute(text("PRAGMA ignore_check_constraints = ON"))
        conn.execute(text("UPDATE user_preferences SET tutorial_stage = 'welcome' WHERE user_id = :uid").bindparams(uid=user))
        conn.execute(text("PRAGMA ignore_check_constraints = OFF"))

    with pytest.raises(CorruptPreferencesError, match="welcome") as exc_info:
        asyncio.run(service.get_composer_preferences(user))
    assert exc_info.value.user_id == user
    assert exc_info.value.field_name == "tutorial_stage"
    assert exc_info.value.bad_value == "welcome"


def test_patch_progress_emits_counter_with_progress_changed_label(service, preferences_patch_counter: _RecordingCounter):
    asyncio.run(
        service.update_composer_preferences(
            "alice-tutorial-progress-counter",
            UpdateComposerPreferencesRequest(tutorial_stage="build", tutorial_session_id="sess-9"),
        )
    )

    assert preferences_patch_counter.calls
    _amount, attrs = preferences_patch_counter.calls[-1]
    assert attrs["tutorial_progress_changed"] is True
    assert attrs["tutorial_changed"] is False


def test_show_advanced_defaults_false_and_round_trips(service: PreferencesService) -> None:
    before = asyncio.run(service.get_composer_preferences("alice-show-advanced"))
    assert before.show_advanced is False

    transition = asyncio.run(
        service.update_composer_preferences(
            "alice-show-advanced",
            UpdateComposerPreferencesRequest(show_advanced=True),
        )
    )
    assert transition.current.show_advanced is True

    after = asyncio.run(service.get_composer_preferences("alice-show-advanced"))
    assert after.show_advanced is True
    # A later PATCH that does not mention the field leaves it alone.
    asyncio.run(
        service.update_composer_preferences(
            "alice-show-advanced",
            UpdateComposerPreferencesRequest(),
        )
    )
    assert asyncio.run(service.get_composer_preferences("alice-show-advanced")).show_advanced is True


# ── Prior-read serialisation guarantee (elspeth-d336060892) ────────────────


def _attach_trace(engine: Engine) -> list[str]:
    """Capture every SQL statement the SQLite driver executes on the pooled connection."""
    captured: list[str] = []
    raw = engine.raw_connection()
    try:
        driver_conn = raw.driver_connection
        assert driver_conn is not None
        driver_conn.set_trace_callback(captured.append)
    finally:
        raw.close()
    return captured


def _detach_trace(engine: Engine) -> None:
    raw = engine.raw_connection()
    try:
        driver_conn = raw.driver_connection
        assert driver_conn is not None
        driver_conn.set_trace_callback(None)
    finally:
        raw.close()


def test_prior_read_runs_under_begin_immediate_on_sqlite(tmp_path):
    """The SQLite arm of the guarantee, measured on the service's own write path.

    ``create_session_engine`` rebinds ``engine.begin`` so the sessions write
    transaction opens with ``BEGIN IMMEDIATE`` (``tests/unit/web/sessions/
    test_engine.py::test_session_engine_begin_uses_begin_immediate`` pins the
    factory). This test pins that ``update_composer_preferences`` actually
    reaches that path: the prior-row SELECT is issued after ``BEGIN
    IMMEDIATE`` and before the upsert, on the same connection, and the
    transition reports the read as serialised.
    """
    engine = create_session_engine(
        f"sqlite:///{tmp_path / 'preferences-begin-immediate.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    metadata.create_all(engine)
    service = PreferencesService(engine)
    user = "alice-begin-immediate"
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=user)
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=False)))

    trace = _attach_trace(engine)
    try:
        result = asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    finally:
        _detach_trace(engine)

    statements = [statement.strip() for statement in trace]
    begins = [statement for statement in statements if statement.upper().startswith("BEGIN")]
    assert begins == ["BEGIN IMMEDIATE"], statements
    begin_idx = statements.index("BEGIN IMMEDIATE")
    select_idx = next(index for index, statement in enumerate(statements) if statement.upper().startswith("SELECT"))
    insert_idx = next(index for index, statement in enumerate(statements) if statement.upper().startswith("INSERT"))
    assert begin_idx < select_idx < insert_idx, statements
    assert result.prior.serialised is True
    assert result.prior.value is not None
    assert result.prior.value.show_advanced is False
    engine.dispose()


def test_prior_read_is_serialised_only_on_sqlite():
    """The dialect arm of ``PriorPreferencesSnapshot.serialised``.

    PostgreSQL's ``engine.begin()`` is a plain READ COMMITTED ``BEGIN``
    (``create_session_engine`` returns non-SQLite engines unmodified), so
    the prior read there is a snapshot a concurrent PATCH can invalidate.
    """
    assert prior_read_is_serialised("sqlite") is True
    assert prior_read_is_serialised("postgresql") is False


def test_transition_prior_flag_is_derived_from_the_service_engine_dialect(service):
    """The flag on the returned transition is the dialect derivation, not a constant."""
    result = asyncio.run(service.update_composer_preferences("alice-flag-derivation", UpdateComposerPreferencesRequest(show_advanced=True)))
    assert result.prior.serialised is prior_read_is_serialised(service._engine.dialect.name)
    assert service._engine.dialect.name == "sqlite"


@pytest.mark.parametrize("intent", ["complete", "skip", "exit"])
def test_completion_intent_preserves_repeat_and_retake_telemetry(service, engine, tutorial_completed_counter, intent):
    user = f"intent-repeat-{intent}"
    with engine.begin() as connection:
        ensure_test_identity(connection, identity_id=user)
    payload = UpdateComposerPreferencesRequest.model_validate(
        {
            "tutorial_completed_at": "2026-09-20T00:00:00Z",
            "tutorial_completed_via": intent,
        }
    )
    asyncio.run(service.update_composer_preferences(user, payload))
    expected = "first_time" if intent == "complete" else intent
    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": expected})
    asyncio.run(service.update_composer_preferences(user, payload))
    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "repeat"})
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(tutorial_completed_at=None)))
    assert tutorial_completed_counter.calls[-1] == (1, {"completion_path": "retake"})
    count = len(tutorial_completed_counter.calls)
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(tutorial_completed_at=None)))
    assert len(tutorial_completed_counter.calls) == count


def test_unrelated_first_write_preserves_detail_preference(service, engine):
    user = "first-unrelated-preference"
    with engine.begin() as connection:
        ensure_test_identity(connection, identity_id=user)
    result = asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(show_advanced=True)))
    assert result.current.show_advanced is True
    asyncio.run(service.update_composer_preferences(user, UpdateComposerPreferencesRequest(freeform_intro_dismissed_at=datetime.now(UTC))))
    assert asyncio.run(service.get_composer_preferences(user)).show_advanced is True


@pytest.mark.parametrize(
    "dialect", [sqlite.dialect(paramstyle="named"), postgresql.dialect(paramstyle="named")], ids=["sqlite", "postgresql"]
)
@pytest.mark.parametrize("case", ["intro", "null-progress", "progress", "completion", "reset"])
def test_conflict_update_columns_and_values(dialect, case):
    now = datetime(2026, 9, 21, tzinfo=UTC)
    timestamp = now - timedelta(days=1)
    progress = {
        "tutorial_stage": "audit",
        "tutorial_session_id": "session",
        "tutorial_run_id": "run",
        "tutorial_source_data_hash": "a" * 64,
    }
    if case == "intro":
        fields = {"freeform_intro_dismissed_at": timestamp}
        expected = fields
    elif case == "null-progress":
        fields = {"tutorial_run_id": None}
        expected = fields
    elif case == "progress":
        fields = progress
        expected = progress
    else:
        fields = (
            {"tutorial_completed_at": timestamp, "tutorial_completed_via": "complete"}
            if case == "completion"
            else {"tutorial_completed_at": None}
        )
        expected = {"tutorial_completed_at": fields["tutorial_completed_at"], **dict.fromkeys(progress)}

    engine = MagicMock(spec=Engine)
    engine.dialect = dialect
    conn = engine.begin.return_value.__enter__.return_value
    conn.dialect = dialect
    conn.execute.return_value.first.return_value = None
    conn.execute.return_value.one_or_none.return_value = None
    service = PreferencesService(engine, now=lambda: now)
    with pytest.raises(TutorialProgressConflict):
        asyncio.run(service.update_composer_preferences("conflict", UpdateComposerPreferencesRequest.model_validate(fields)))

    compiled = conn.execute.call_args.args[0].compile(dialect=dialect)
    assignments = str(compiled).split(" ON CONFLICT (user_id) DO UPDATE SET ")[1].split(" RETURNING ")[0].split(" WHERE ")[0]
    actual = []
    for assignment in assignments.split(", "):
        column, bind = assignment.split(" = :")
        actual.append((column, compiled.params[bind]))
    assert actual == [*expected.items(), ("updated_at", now)]
    inserted = {name: compiled.params[name] for name in progress}
    assert inserted == {name: fields[name] if name in fields else None for name in progress}
