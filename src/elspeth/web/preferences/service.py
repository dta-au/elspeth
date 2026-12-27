"""Service layer for the user_preferences table.

Read path: returns the user's row or an unwritten default response.

Write path: upserts the row, touching only fields the caller actually set.
Returns the response model built from the values just written rather than
re-reading.

SQLite and PostgreSQL both use ``ON CONFLICT ... DO UPDATE``, but SQLAlchemy's
upsert construct is dialect-specific. The write path selects the matching
insert builder from the active connection before constructing the statement.

Async/sync bridge: ``run_sync_in_worker`` (``elspeth.web.async_workers``, bounded shared
pool); see ``sessions/service.py`` for the canonical usage pattern.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, NotRequired, TypedDict

from opentelemetry import metrics
from sqlalchemy import Row, Select, String, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import Insert as PostgreSQLInsert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.composer.tutorial_telemetry import record_tutorial_completed_path
from elspeth.web.preferences.models import (
    ComposerPreferences,
    TutorialStage,
    UpdateComposerPreferencesRequest,
)
from elspeth.web.sessions.models import user_preferences_table
from elspeth.web.sessions.time_normalization import restore_utc


@dataclass(frozen=True, slots=True)
class PriorPreferencesSnapshot:
    """The ``user_preferences`` row as read just before an upsert.

    ``value`` is ``None`` when no row existed (never a synthesised
    default: that would fabricate state the system never wrote).
    ``serialised`` is derived from the engine dialect at call time and
    says whether that read was serialised against concurrent writers of
    the same row. SQLite: ``True``; ``create_session_engine`` opens every
    ``engine.begin()`` with ``BEGIN IMMEDIATE`` and the
    ``contract_invariants.session_engine_factory`` lint forbids any other
    sessions engine. PostgreSQL: ``False``; the transaction is a plain
    READ COMMITTED ``BEGIN`` with no advisory lock, so a concurrent PATCH
    for the same user can commit between this read and the upsert and
    the losing writer's ``value`` is a stale snapshot. The durable row is
    still correct on both dialects (the upsert itself is atomic). A
    snapshot with ``serialised=False`` MUST NOT be promoted into a
    Landscape or audit emit without a user-keyed lock;
    tests/unit/web/preferences/test_prior_snapshot_inventory.py pins that
    no consumer reads ``prior`` at all today.
    """

    value: ComposerPreferences | None
    serialised: bool


@dataclass(frozen=True, slots=True)
class ComposerPreferencesTransition:
    """Result of an account-level composer-preferences PATCH: ``current``
    is built from the values just written; ``prior`` is the pre-write read
    whose per-dialect guarantee ``PriorPreferencesSnapshot`` states.
    """

    prior: PriorPreferencesSnapshot
    current: ComposerPreferences


class CorruptPreferencesError(RuntimeError):
    """Raised when the sessions DB returns a preferences row that violates
    a closed-list invariant (Tier-1 read guard).

    Carrying a named type rather than bare ``RuntimeError`` lets the
    application's exception handlers (``app.py``) match this specific
    failure mode for incident response without string-grepping the
    message. Subclasses ``RuntimeError`` so existing
    ``except RuntimeError`` callers continue to catch it during the
    transition — there are no such callers today; this is forward-fit
    headroom for the explain/diagnose surface in mcp/.

    Attributes:
      user_id: the row's primary key, included so the operator can
        locate it.
      field_name: the closed/typed field that failed its Tier-1 guard.
      bad_value: the offending value, named exactly as stored, so the
        operator can confirm the corruption rather than re-derive it.
    """

    def __init__(self, user_id: str, bad_value: object, *, field_name: str) -> None:
        super().__init__(f"user_preferences row for {user_id!r} has invalid {field_name}={bad_value!r}")
        self.user_id = user_id
        self.field_name = field_name
        self.bad_value = bad_value


# ── Telemetry (Panel S1): operational signal only. Preferences are user
# state, not a pipeline decision boundary, so there is NO Landscape emit;
# the counter is the explicit "nothing to send" acknowledgement. A future
# promotion needs a serialised ``prior`` (see ``PriorPreferencesSnapshot``).
_meter = metrics.get_meter(__name__)
_PREFERENCES_PATCH_COUNTER = _meter.create_counter(
    "composer.preferences.patch_total",
    description=(
        "Composer-preferences PATCH operations. Attributes: tutorial_changed (bool), tutorial_progress_changed (bool), wrote_row (bool)."
    ),
)

# Tier-1 read-guard set for ``tutorial_stage``; lockstep with the
# ``TutorialStage`` Literal (models.py) and the
# ``ck_user_preferences_tutorial_stage`` CHECK (sessions/models.py).
_VALID_TUTORIAL_STAGES: frozenset[TutorialStage] = frozenset({"build", "run", "audit", "graduation"})


def _utcnow() -> datetime:
    return datetime.now(UTC)


def prior_read_is_serialised(dialect_name: str) -> bool:
    """Whether a pre-upsert read under ``engine.begin()`` is serialised on this dialect.

    SQLite: ``create_session_engine`` opens the transaction with ``BEGIN
    IMMEDIATE``, so no concurrent writer can interpose. Every other dialect
    (PostgreSQL in production) opens a plain READ COMMITTED ``BEGIN``.
    """
    return dialect_name == "sqlite"


type PreferencesColumns = tuple[datetime | None, str | None, str | None, str | None, str | None, str | None, bool, datetime]


def _select_preferences_for_user(user_id: str) -> Select[PreferencesColumns]:
    """Select preferences with tutorial timestamp kept as raw text.

    SQLAlchemy's SQLite DateTime result processor raises before the
    service can name the corrupt field if a direct SQL write stores a
    non-datetime string. The tutorial column is new and has an explicit
    Tier-1 guard, so select it as text and parse it in `_row_to_prefs`.
    """
    return select(
        user_preferences_table.c.freeform_intro_dismissed_at,
        sql_cast(user_preferences_table.c.tutorial_completed_at, String).label("tutorial_completed_at"),
        user_preferences_table.c.tutorial_stage,
        user_preferences_table.c.tutorial_session_id,
        user_preferences_table.c.tutorial_run_id,
        user_preferences_table.c.tutorial_source_data_hash,
        user_preferences_table.c.show_advanced,
        user_preferences_table.c.updated_at,
    ).where(user_preferences_table.c.user_id == user_id)


def _decode_tutorial_completed_at(user_id: str, raw_value: object) -> datetime | None:
    if raw_value is None:
        return None
    if type(raw_value) is datetime:
        return restore_utc(raw_value)
    if type(raw_value) is str:
        try:
            return restore_utc(datetime.fromisoformat(raw_value.removesuffix("Z") + "+00:00" if raw_value.endswith("Z") else raw_value))
        except ValueError as exc:
            raise CorruptPreferencesError(
                user_id,
                {"tutorial_completed_at": raw_value},
                field_name="tutorial_completed_at",
            ) from exc
    raise CorruptPreferencesError(
        user_id,
        {"tutorial_completed_at": raw_value},
        field_name="tutorial_completed_at",
    )


class TutorialProgressConflict(RuntimeError):
    """A late resume-state write tried to repopulate a completed tutorial."""


type _ProgressField = Literal["tutorial_stage", "tutorial_session_id", "tutorial_run_id", "tutorial_source_data_hash"]


class _PreferencesColumns(TypedDict):
    user_id: str
    freeform_intro_dismissed_at: datetime | None
    tutorial_completed_at: datetime | None
    show_advanced: bool
    updated_at: datetime
    tutorial_stage: str | None
    tutorial_session_id: str | None
    tutorial_run_id: str | None
    tutorial_source_data_hash: str | None


class _PreferencesUpdate(TypedDict):
    updated_at: datetime
    freeform_intro_dismissed_at: NotRequired[datetime | None]
    tutorial_completed_at: NotRequired[datetime | None]
    show_advanced: NotRequired[bool]
    tutorial_stage: NotRequired[str | None]
    tutorial_session_id: NotRequired[str | None]
    tutorial_run_id: NotRequired[str | None]
    tutorial_source_data_hash: NotRequired[str | None]


class PreferencesService:
    """Reads and writes per-user composer preferences."""

    def __init__(self, engine: Engine, *, now: Callable[[], datetime] = _utcnow) -> None:
        self._engine = engine
        self._now = now

    async def get_composer_preferences(self, user_id: str) -> ComposerPreferences:
        """Return the user's preferences or the unwritten defaults.

        Default policy:
          - No row => no write event or timestamp is fabricated.
          - Row exists => decode and validate stored tutorial state.
        """

        def _sync() -> ComposerPreferences:
            with self._engine.connect() as conn:
                row = conn.execute(_select_preferences_for_user(user_id)).first()
                if row is not None:
                    return self._row_to_prefs(row, user_id)

            # No row: return the unwritten defaults. We do not write
            # a row here (lazy — avoid write traffic for users who never
            # touch preferences). Panel U1: updated_at=None because no
            # write event exists to associate a timestamp with;
            # fabricating self._now() would put a value the system never
            # actually wrote into an audit-visible field.
            return ComposerPreferences(
                freeform_intro_dismissed_at=None,
                tutorial_completed_at=None,
                tutorial_stage=None,
                tutorial_session_id=None,
                tutorial_run_id=None,
                tutorial_source_data_hash=None,
                show_advanced=False,
                updated_at=None,
            )

        return await run_sync_in_worker(_sync)

    def _row_to_prefs(self, row: Row[PreferencesColumns], user_id: str) -> ComposerPreferences:
        """Convert a DB row to the response model with a Tier-1 read guard.

        A stored tutorial stage outside the validated set is a fault we
        caused (bug, tampering, or DB corruption).
        """
        tutorial_completed_at = _decode_tutorial_completed_at(user_id, row.tutorial_completed_at)
        stage = row.tutorial_stage
        if stage is not None and stage not in _VALID_TUTORIAL_STAGES:
            raise CorruptPreferencesError(user_id, stage, field_name="tutorial_stage")
        return ComposerPreferences(
            freeform_intro_dismissed_at=(None if row.freeform_intro_dismissed_at is None else restore_utc(row.freeform_intro_dismissed_at)),
            tutorial_completed_at=tutorial_completed_at,
            tutorial_stage=stage,
            tutorial_session_id=row.tutorial_session_id,
            tutorial_run_id=row.tutorial_run_id,
            tutorial_source_data_hash=row.tutorial_source_data_hash,
            show_advanced=bool(row.show_advanced),
            updated_at=restore_utc(row.updated_at),
        )

    async def update_composer_preferences(self, user_id: str, payload: UpdateComposerPreferencesRequest) -> ComposerPreferencesTransition:
        """Upsert the preferences row, touching only fields in ``payload``.

        Empty payloads are accepted as no-ops (the request succeeds; if a row already exists,
        only ``updated_at`` advances). An empty PATCH against a user with no row inserts
        nothing (Panel C2), so the GET side's lazy-write contract holds.

        Returns a ``ComposerPreferencesTransition``. ``current`` is built directly from the
        written values, never re-read, after validating the request at the
        Tier-3 boundary.

        Concurrency guarantee, per dialect (elspeth-d336060892):

        - Durable row state is correct on BOTH dialects. The write is one
          ``INSERT ... ON CONFLICT (user_id) DO UPDATE`` whose update clause carries
          only the fields the caller set, so two concurrent PATCHes for one user
          never lose each other's fields and never raise a unique violation.
        - ``prior`` is read inside the same transaction as the upsert. On SQLite
          ``create_session_engine`` opens that transaction with ``BEGIN IMMEDIATE``,
          so the read is serialised against every other writer. On PostgreSQL the
          transaction is a plain READ COMMITTED ``BEGIN`` with no advisory lock and
          no ``SELECT ... FOR UPDATE``, so a concurrent PATCH can commit between the
          read and the upsert and the losing writer's ``prior`` is a stale snapshot
          of a row it did not conflict with. The empty-PATCH no-row guard can race
          the same way; both writers then skip, which is harmless because neither
          intended a write.
        - ``transition.prior.serialised`` carries that fact, derived from the engine
          dialect at call time. ``prior`` MUST NOT be promoted into a Landscape or
          audit emit while it can be unserialised; the route discards it and the
          inventory test pins that.

        telemetry: increments ``composer.preferences.patch_total`` with attributes naming which
        fields were touched and whether a row was written (the empty-PATCH-no-row guard reports
        ``wrote_row=False``). Operational signal only: no Landscape emit.

        A populated resume-state write conflicts with a completed tutorial.
        The upsert evaluates this condition against the locked conflict row,
        so a stale PostgreSQL pre-read cannot resurrect progress after completion.
        Explicit completion resets and all-null progress clears remain supported.
        """
        now = self._now()
        tutorial_in_payload = "tutorial_completed_at" in payload.model_fields_set
        intro_in_payload = "freeform_intro_dismissed_at" in payload.model_fields_set
        advanced_in_payload = "show_advanced" in payload.model_fields_set
        # Tutorial resume fields (elspeth-918f4434b3) — each carries the same
        # absent-vs-explicit-null discrimination as the tutorial
        # timestamps. See the completion-clears-progress rule below.
        progress_fields: tuple[_ProgressField, ...] = (
            "tutorial_stage",
            "tutorial_session_id",
            "tutorial_run_id",
            "tutorial_source_data_hash",
        )
        progress_in_payload = {name: name in payload.model_fields_set for name in progress_fields}
        any_progress_in_payload = any(progress_in_payload.values())
        populates_progress = any(
            value is not None
            for value in (payload.tutorial_stage, payload.tutorial_session_id, payload.tutorial_run_id, payload.tutorial_source_data_hash)
        )
        payload_is_empty = not intro_in_payload and not tutorial_in_payload and not any_progress_in_payload and not advanced_in_payload

        def _sync() -> tuple[ComposerPreferences, bool, ComposerPreferences | None]:
            """Returns (current_prefs, wrote, prior_prefs)."""
            with self._engine.begin() as conn:
                # Load the prior row inside the same transaction as the
                # upsert. ``None`` when no row exists: synthesising a
                # default here would fabricate state the system never
                # wrote (see PriorPreferencesSnapshot). Whether this read
                # is serialised against a concurrent PATCH depends on the
                # dialect; the method docstring states the guarantee.
                prior_row = conn.execute(_select_preferences_for_user(user_id)).first()
                prior_prefs: ComposerPreferences | None
                if prior_row is None:
                    prior_prefs = None
                else:
                    prior_prefs = self._row_to_prefs(prior_row, user_id)

                # Panel C2 guard: empty PATCH against a no-row user is a
                # no-write no-op, so skip the INSERT entirely. On SQLite
                # the prior-load above ran under BEGIN IMMEDIATE and no
                # writer can interpose; on PostgreSQL (READ COMMITTED,
                # no lock) a concurrent PATCH can insert the row between
                # this check and commit. Both writers then skip, which
                # is harmless: neither intended a write.
                if payload_is_empty and prior_row is None:
                    return (
                        ComposerPreferences(
                            freeform_intro_dismissed_at=None,
                            tutorial_completed_at=None,
                            tutorial_stage=None,
                            tutorial_session_id=None,
                            tutorial_run_id=None,
                            tutorial_source_data_hash=None,
                            show_advanced=False,
                            updated_at=None,
                        ),
                        False,
                        prior_prefs,
                    )

                if intro_in_payload:
                    resolved_intro: datetime | None = payload.freeform_intro_dismissed_at
                elif prior_prefs is not None:
                    resolved_intro = prior_prefs.freeform_intro_dismissed_at
                else:
                    resolved_intro = None

                if advanced_in_payload:
                    resolved_advanced: bool = bool(payload.show_advanced)
                elif prior_prefs is not None:
                    resolved_advanced = prior_prefs.show_advanced
                else:
                    resolved_advanced = False

                if tutorial_in_payload:
                    resolved_tutorial: datetime | None = payload.tutorial_completed_at
                elif prior_prefs is not None:
                    resolved_tutorial = prior_prefs.tutorial_completed_at
                else:
                    resolved_tutorial = None

                # Tutorial resume fields. Completion-clears-progress rule:
                # a PATCH that sets OR clears ``tutorial_completed_at`` also
                # clears any resume field it does not itself supply, because
                # completing the tutorial (any door: finish, skip) and
                # resetting it for a retake (the e2e harness recipe —
                # ``PATCH {"tutorial_completed_at": null}``) both terminate
                # any in-progress tutorial. Without this rule a stale
                # ``tutorial_stage`` would resurrect a mid-tutorial resume
                # after a reset, breaking the restart-cleanly contract.
                def _resolve_progress(name: _ProgressField) -> str | None:
                    if progress_in_payload[name]:
                        value: str | None = getattr(payload, name)
                        return value
                    if tutorial_in_payload:
                        return None
                    if prior_prefs is not None:
                        prior_value: str | None = getattr(prior_prefs, name)
                        return prior_value
                    return None

                resolved_progress = {name: _resolve_progress(name) for name in progress_fields}

                values: _PreferencesColumns = {
                    "user_id": user_id,
                    "freeform_intro_dismissed_at": resolved_intro,
                    "tutorial_completed_at": resolved_tutorial,
                    "show_advanced": resolved_advanced,
                    "updated_at": now,
                    "tutorial_stage": resolved_progress["tutorial_stage"],
                    "tutorial_session_id": resolved_progress["tutorial_session_id"],
                    "tutorial_run_id": resolved_progress["tutorial_run_id"],
                    "tutorial_source_data_hash": resolved_progress["tutorial_source_data_hash"],
                }
                dialect = conn.dialect.name
                stmt: SQLiteInsert | PostgreSQLInsert
                if dialect == "sqlite":
                    stmt = sqlite_insert(user_preferences_table).values(**values)
                elif dialect == "postgresql":
                    stmt = postgresql_insert(user_preferences_table).values(**values)
                else:
                    raise NotImplementedError(
                        "PreferencesService requires an atomic upsert for session database "
                        f"dialect {dialect!r}; supported dialects: sqlite, postgresql"
                    )
                update_clause: _PreferencesUpdate = {"updated_at": now}
                if intro_in_payload:
                    update_clause["freeform_intro_dismissed_at"] = payload.freeform_intro_dismissed_at
                if tutorial_in_payload:
                    update_clause["tutorial_completed_at"] = payload.tutorial_completed_at
                if advanced_in_payload:
                    update_clause["show_advanced"] = resolved_advanced
                for name in progress_fields:
                    # Written when the caller supplied the field OR the
                    # completion-clears-progress rule applies.
                    if progress_in_payload[name] or tutorial_in_payload:
                        update_clause[name] = resolved_progress[name]
                # Evaluate the completion gate against the conflict row under
                # the upsert's row lock. The earlier PostgreSQL snapshot may
                # predate a concurrently committed completion.
                progress_allowed = user_preferences_table.c.tutorial_completed_at.is_(None) if populates_progress else None
                stmt = stmt.on_conflict_do_update(index_elements=["user_id"], set_=update_clause, where=progress_allowed)
                row = conn.execute(
                    stmt.returning(
                        user_preferences_table.c.freeform_intro_dismissed_at,
                        sql_cast(user_preferences_table.c.tutorial_completed_at, String).label("tutorial_completed_at"),
                        user_preferences_table.c.tutorial_stage,
                        user_preferences_table.c.tutorial_session_id,
                        user_preferences_table.c.tutorial_run_id,
                        user_preferences_table.c.tutorial_source_data_hash,
                        user_preferences_table.c.show_advanced,
                        user_preferences_table.c.updated_at,
                    )
                ).one_or_none()
                if row is None:
                    raise TutorialProgressConflict("Tutorial already completed; reload preferences or explicitly reset it before a retake.")

            returned = self._row_to_prefs(row, user_id)
            current = ComposerPreferences(
                freeform_intro_dismissed_at=(
                    payload.freeform_intro_dismissed_at if intro_in_payload else returned.freeform_intro_dismissed_at
                ),
                tutorial_completed_at=payload.tutorial_completed_at if tutorial_in_payload else returned.tutorial_completed_at,
                # The RETURNING row carries the post-write resolved values
                # (including the completion-clears-progress rule), so the
                # resume fields read straight off ``returned``.
                tutorial_stage=returned.tutorial_stage,
                tutorial_session_id=returned.tutorial_session_id,
                tutorial_run_id=returned.tutorial_run_id,
                tutorial_source_data_hash=returned.tutorial_source_data_hash,
                show_advanced=returned.show_advanced,
                updated_at=now,
            )
            return current, True, prior_prefs

        current, wrote, prior_prefs = await run_sync_in_worker(_sync)
        # Panel S1: operational telemetry only — no Landscape (user state,
        # not pipeline decision boundary). See module-level comment for
        # the no-Landscape rationale and the future-promote criterion.
        _PREFERENCES_PATCH_COUNTER.add(
            1,
            attributes={
                "freeform_intro_dismissed": payload.freeform_intro_dismissed_at is not None,
                "tutorial_changed": tutorial_in_payload,
                "tutorial_progress_changed": any_progress_in_payload,
                "wrote_row": wrote,
            },
        )
        if tutorial_in_payload:
            prior_tutorial = prior_prefs.tutorial_completed_at if prior_prefs is not None else None
            if payload.tutorial_completed_at is None:
                if prior_tutorial is not None:
                    record_tutorial_completed_path("retake")
            elif prior_tutorial is not None:
                record_tutorial_completed_path("repeat")
            elif payload.tutorial_completed_via == "complete":
                record_tutorial_completed_path("first_time")
            elif payload.tutorial_completed_via == "skip":
                record_tutorial_completed_path("skip")
            elif payload.tutorial_completed_via == "exit":
                record_tutorial_completed_path("exit")
        # Derived from the engine dialect at call time, outside ``_sync`` so
        # the writer's transaction body stays exactly what the session-DB
        # mutation-authority manifest fingerprints.
        prior = PriorPreferencesSnapshot(
            value=prior_prefs,
            serialised=prior_read_is_serialised(self._engine.dialect.name),
        )
        return ComposerPreferencesTransition(prior=prior, current=current)
