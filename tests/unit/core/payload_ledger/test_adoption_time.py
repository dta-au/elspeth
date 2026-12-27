"""The end of a source pin or a RUN reservation says when a purge may release it, never when its owner must stop."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import ColumnElement, Connection, Table, event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import (
    PayloadAuthorityError,
    PayloadBinding,
    PayloadHolderKind,
    PayloadLedgerError,
    PayloadPinError,
    PayloadPublicationError,
    UsePin,
)
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.held_locks import LockWaitStopped, RunLockWaits
from elspeth.core.landscape.schema import PayloadClaimState, PayloadHolderState
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_claims_table as claims
from elspeth.core.landscape.schema import payload_digests_table as digests
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pin_members_table as pin_members
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger import arbitration, bulk_rows, cleanup, files, inheritance, publication
from elspeth.core.payload_ledger import store as ledger_store
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, PayloadContentionError, PayloadDeadlineError, arbitrate
from elspeth.core.payload_ledger.authority import PREPARATION_RELEASED, renew_staging_on, reserve_holder_on
from elspeth.core.payload_ledger.discovery import PurgeCursor, preview_purge
from elspeth.core.payload_ledger.grants import ShareGrants
from elspeth.core.payload_ledger.inheritance import prepare_source_pin, release_source_pin
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.pins import PinDraft, lock_pin_holder_on, release_pin_on, require_source_pin_page_on
from elspeth.core.payload_ledger.provisioning import provision_payload_root, provision_share_root
from elspeth.core.payload_ledger.runtime import RunPayloadContext, _adoption_pages, _header_receipt
from elspeth.core.payload_ledger.store import LedgerStore
from tests.unit.core.payload_ledger import test_runtime
from tests.unit.core.payload_ledger.test_arbitration import limits, purge
from tests.unit.core.payload_ledger.test_executor import _cutoff, _pass
from tests.unit.core.payload_ledger.test_grants import _FILES, _SNAPSHOT
from tests.unit.core.payload_ledger.test_inline import _another_process
from tests.unit.core.payload_ledger.test_phase_retry import hold_database
from tests.unit.core.payload_ledger.test_publication import _Writer
from tests.unit.core.payload_ledger.test_retirement import _finish
from tests.unit.core.payload_ledger.test_runtime import promoted, staged

# The source runs store pages of four. A replay takes them over in 4, 8, 16 and 12, and in smaller pages when each takes long.
_PAGES = 10
_STEP = timedelta(minutes=2)


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


@dataclass
class _Clock:
    """The database time and the process time of the payload ledger, moved ahead together."""

    ahead: timedelta = field(default_factory=timedelta)

    def database(self, conn: Connection) -> datetime:
        return read_landscape_decision_time(conn) + self.ahead

    def process(self) -> float:
        return monotonic() + self.ahead.total_seconds()


@contextmanager
def moved_clock() -> Iterator[_Clock]:
    moved = _Clock()
    with ExitStack() as patches:
        for name, module in tuple(sys.modules.items()):
            if name.startswith("elspeth.core.payload_ledger.") or name == "elspeth.contracts.payload_policy":
                if vars(module).get("read_landscape_decision_time") is read_landscape_decision_time:
                    patches.enter_context(patch.object(module, "read_landscape_decision_time", moved.database))
                if vars(module).get("monotonic") is monotonic:
                    patches.enter_context(patch.object(module, "monotonic", moved.process))
        yield moved


@pytest.fixture
def clock() -> Iterator[_Clock]:
    with moved_clock() as moved:
        yield moved


def _completed(
    db: LandscapeDB, path: Path, *, payloads: int = 4 * _PAGES, run_id: str = "origin", grade: Grade = Grade.REPLAY_REPRODUCIBLE
) -> None:
    source = staged(db, path, run_id=run_id)
    for number in range(payloads):
        source.store.store_as(f"source payload {number}".encode(), field_name=f"input_{number}", critical=True)
    token = promoted(source)
    _finish(_Writer(db, source.store.binding, source.activate(token=token).authority), grade=grade)


def _begin(
    db: LandscapeDB, path: Path, *, run_id: str = "target", mode: RunMode = RunMode.REPLAY, policy: RunPayloadPolicy | None = None
) -> tuple[RunPayloadContext, UsePin]:
    context = RunPayloadContext.stage(db, root=path / "payload", run_id=run_id, policy=policy)
    pin = prepare_source_pin(db, admission=context.admission, source_run_id="origin", mode=mode)
    assert pin is not None
    return context, pin


def _taken_over(db: LandscapeDB, context: RunPayloadContext, pin: UsePin) -> tuple[list[SealedAttempt], list[SealedAttempt]]:
    """Take over the source and start the run. Return the pages of both steps."""
    pages: list[SealedAttempt] = []
    original = LedgerStore.acquire_many

    def acquire_many(store: LedgerStore, **arguments: Any) -> SealedAttempt:
        pages.append(original(store, **arguments))
        return pages[-1]

    with patch.object(LedgerStore, "acquire_many", acquire_many):
        adopted = context.inherit(pin)
        taken = pages.copy()
        adopted.activate(token=promoted(adopted))
    release_source_pin(db, admission=adopted.admission, pin=pin)
    return taken, pages[len(taken) :]


def _shares(db: LandscapeDB, path: Path) -> ShareGrants:
    return ShareGrants(db, provision_share_root(db, provision_payload_root(db, path / "payload")))


def _after_each_page(action: Callable[[int], None]) -> ExitStack:
    """Run ``action`` after the payloads of each page are held, before the next page starts."""
    done = 0
    original = LedgerStore.acquire_many

    def acquire_many(store: LedgerStore, **arguments: Any) -> SealedAttempt:
        nonlocal done
        sealed = original(store, **arguments)
        done += 1
        action(done)
        return sealed

    stack = ExitStack()
    stack.enter_context(patch.object(LedgerStore, "acquire_many", acquire_many))
    return stack


@dataclass
class _Sent:
    statements: int = 0
    many: bool = False


@contextmanager
def _longest_writer(db: LandscapeDB) -> Iterator[_Sent]:
    """Count what the write transaction with the most statements sends. Reads before or after it make nobody wait."""
    longest, current = _Sent(), _Sent()

    def begin(conn: Connection) -> None:
        nonlocal current
        current = _Sent()

    def sent(conn: Connection, _cursor: Any, _statement: str, _parameters: Any, _context: Any, many: bool) -> None:
        options = conn.get_execution_options()
        if options.get(WRITE_INTENT_OPTION) is True:
            current.statements += 1
            current.many |= many
            if current.statements > longest.statements:
                longest.statements = current.statements
            longest.many |= many

    hooks = (("begin", begin), ("before_cursor_execute", sent))
    for name, hook in hooks:
        event.listen(db.engine, name, hook)
    try:
        yield longest
    finally:
        for name, hook in hooks:
            event.remove(db.engine, name, hook)


def _state(db: LandscapeDB, run_id: str = "target") -> str | None:
    with db.read_only_connection() as conn:
        return conn.scalar(select(holders.c.state).where(holders.c.holder_id == run_id))


def _open_pins(db: LandscapeDB) -> tuple[int, int]:
    with db.read_only_connection() as conn:
        return (
            conn.scalar(select(func.count()).select_from(pins).where(pins.c.released_at.is_(None))) or 0,
            conn.scalar(select(func.count()).select_from(pin_members).where(pin_members.c.released_at.is_(None))) or 0,
        )


@contextmanager
def _purging(db: LandscapeDB, context: RunPayloadContext, clock: _Clock) -> Iterator[ArbitrationScope]:
    patient = replace(limits(), lock_timeout_ms=5_000, statement_timeout_ms=10_000)
    with arbitrate(
        db, context.store.binding, LockMode.EXCLUSIVE, limits=patient, deadline=clock.process() + 10, owner_id="purger"
    ) as scope:
        yield scope


def _clean(db: LandscapeDB, context: RunPayloadContext, clock: _Clock) -> tuple[int, int]:
    with _purging(db, context, clock) as scope:
        return cleanup.expire_source_pins(scope, limit=10), cleanup.expire_staging(scope, limit=10)


def _clean_one(db: LandscapeDB, context: RunPayloadContext, clock: _Clock, hold: str) -> int:
    """Only the step for one kind of hold. The writer that holds the namespace would stop the other step first."""
    with _purging(db, context, clock) as scope:
        return (cleanup.expire_source_pins if hold == "pin" else cleanup.expire_staging)(scope, limit=10)


def _previewed(db: LandscapeDB, context: RunPayloadContext) -> int:
    cutoff = datetime(2020, 1, 1, tzinfo=UTC)
    return preview_purge(db, context.store.binding, cutoff=cutoff, cursor=PurgeCursor(), limit=10).expired_source_pins


def _go_on(conn: Connection, context: RunPayloadContext, pin: UsePin, hold: str) -> None:
    binding, owner = context.store.binding, context.store.authority
    if hold == "pin":
        require_source_pin_page_on(conn, binding, pin, owner_id=pin.owner_id, page=pin.members)
    else:
        renew_staging_on(conn, binding, owner)


@contextmanager
def _signalled(module: ModuleType, name: str, reached: Event) -> Iterator[None]:
    """Set ``reached`` before each call of ``name``. The purge has then nominated, and has no lock yet."""
    original = vars(module)[name]

    def signal(*args: Any, **options: Any) -> Any:
        reached.set()
        return original(*args, **options)

    with patch.object(module, name, signal):
        yield


def _wait_until_blocked(db: LandscapeDB) -> None:
    """Return once a session of this database waits for a row lock on PostgreSQL."""
    until = monotonic() + 20
    blocked = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
    while monotonic() < until:
        with db.engine.connect() as conn:
            if conn.scalar(blocked):
                return
        sleep(0.05)
    pytest.fail("Nobody waits for the lock")


def _stored(db: LandscapeDB, run_id: str) -> dict[str, int]:
    """What the start of ``run_id`` has left: its pin on the source, the rows of its header and the header itself."""
    own = (publications, obligations, associations)
    with db.read_only_connection() as conn:
        counts = {
            "pins": conn.scalar(select(func.count()).select_from(pins)),
            "pin members": conn.scalar(select(func.count()).select_from(pin_members)),
            "runs": conn.scalar(select(func.count()).select_from(runs).where(runs.c.run_id == run_id)),
        }
        named = select(publications.c.publication_id).where(publications.c.holder_id == run_id)
        for table in own:
            counts[table.name] = conn.scalar(select(func.count()).select_from(table).where(table.c.publication_id.in_(named)))
    return {name: count for name, count in counts.items() if count}


class AdoptionTimeCases:
    @pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
    def test_an_adoption_several_times_longer_than_every_limit_finishes(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, mode: RunMode
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path, mode=mode)

        def slow(_: int) -> None:
            clock.ahead += _STEP

        with _after_each_page(slow):
            adopted = context.inherit(pin)
        assert clock.ahead >= _PAGES * _STEP > timedelta(minutes=15)
        # Preflight reads the source payloads one after the other, before the run exists.
        for member in pin.members[:8]:
            clock.ahead += _STEP
            adopted.store.retrieve(member.sha256)
        token = promoted(adopted)
        with _after_each_page(slow):
            active = adopted.activate(token=token)
        assert active.retrieve(pin.members[0].sha256).startswith(b"source payload ")
        # The pin still names the end it was issued with. The stored end is later.
        release_source_pin(ledger_db, admission=context.admission, pin=pin)
        assert _open_pins(ledger_db) == (0, 0)
        assert _state(ledger_db) == PayloadHolderState.ACTIVE

    @pytest.mark.parametrize("pause", [timedelta(minutes=6), timedelta(minutes=11), timedelta(days=2)])
    def test_an_owner_that_stood_still_goes_on_while_no_purge_released_its_hold(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, pause: timedelta
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)

        def stall(page: int) -> None:
            if page == 3:
                clock.ahead += pause

        with _after_each_page(stall):
            adopted = context.inherit(pin)
        # Between the adoption and the start of the run, and while the run is being started.
        clock.ahead += pause
        assert sha256(adopted.store.retrieve(pin.members[0].sha256)).hexdigest() == pin.members[0].sha256
        clock.ahead += pause
        token = promoted(adopted)
        with _after_each_page(stall):
            active = adopted.activate(token=token)
        assert {active.retrieve(member.sha256) for member in pin.members} == {f"source payload {n}".encode() for n in range(4 * _PAGES)}
        assert _clean(ledger_db, context, clock) == (1, 0)

    def test_retention_releases_what_a_killed_start_left_and_says_so_to_a_late_owner(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)

        def end(page: int) -> None:
            if page == 3:
                raise KeyboardInterrupt

        with _after_each_page(end), pytest.raises(KeyboardInterrupt):
            context.inherit(pin)
        clock.ahead += timedelta(minutes=4)
        assert _previewed(ledger_db, context) == 0
        assert _clean(ledger_db, context, clock) == (0, 0)
        assert _open_pins(ledger_db) == (1, len(pin.members))
        clock.ahead += timedelta(minutes=2)
        # The preview names what the purge then does.
        assert _previewed(ledger_db, context) == 1
        assert _clean(ledger_db, context, clock) == (1, 0)
        assert _previewed(ledger_db, context) == 0
        assert _open_pins(ledger_db) == (0, 0)
        # A process that was only suspended finds its pin gone, and the reason.
        with pytest.raises(PayloadPinError) as refused:
            context.inherit(pin)
        assert str(refused.value) == PREPARATION_RELEASED
        clock.ahead += timedelta(minutes=11)
        assert _clean(ledger_db, context, clock) == (0, 1)
        assert _state(ledger_db) == PayloadHolderState.RETIRED
        with pytest.raises(PayloadAuthorityError) as retired:
            context.store.store(b"one more")
        assert str(retired.value) == PREPARATION_RELEASED
        assert _clean(ledger_db, context, clock) == (0, 0)
        # The same command starts again.
        again, pin = _begin(ledger_db, tmp_path, run_id="again")
        promoted(again.inherit(pin))

    @pytest.mark.parametrize("hold", ["pin", "reservation"])
    def test_a_purge_that_waits_for_an_owner_that_goes_on_releases_nothing(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, hold: str
    ) -> None:
        """The end has passed for the purge when it nominates. The owner has moved it, and commits while the purge waits."""
        _completed(ledger_db, tmp_path, payloads=4)
        context, pin = _begin(ledger_db, tmp_path)
        clock.ahead += timedelta(minutes=11)
        nominated = Event()
        step = "lock_pin_holder_on" if hold == "pin" else "lock_run_admission_on"
        with _signalled(cleanup, step, nominated), _another_process(ledger_db) as other, ThreadPoolExecutor(1) as purger:
            with ledger_db.write_connection() as conn:
                _go_on(conn, context, pin, hold)
                cleaned = purger.submit(_clean_one, other, context, clock, hold)
                if conn.dialect.name == "postgresql":
                    assert nominated.wait(20)
                    _wait_until_blocked(ledger_db)
                else:
                    # SQLite locks the whole database, so the purge waits before it reads the end again.
                    sleep(0.3)
            assert cleaned.result(timeout=60) == 0
        # The other hold had no owner that went on. It is released.
        assert _clean(ledger_db, context, clock) == ((0, 1) if hold == "pin" else (1, 0))
        assert _open_pins(ledger_db) == ((1, 4) if hold == "pin" else (0, 0))
        assert _state(ledger_db) == (PayloadHolderState.RETIRED if hold == "pin" else PayloadHolderState.STAGING)

    @pytest.mark.parametrize("hold", ["pin", "reservation"])
    def test_an_owner_that_waits_for_a_purge_sees_that_its_hold_was_released(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock, hold: str
    ) -> None:
        """The purge has released the hold, and commits while the owner that goes on waits for its lock."""
        _completed(ledger_db, tmp_path, payloads=4)
        context, pin = _begin(ledger_db, tmp_path)
        clock.ahead += timedelta(minutes=11)

        def go_on(other: LandscapeDB) -> None:
            with other.write_connection() as conn:
                _go_on(conn, context, pin, hold)

        name = "expire_pin_on" if hold == "pin" else "retire_staging_on"
        release = vars(cleanup)[name]
        with _another_process(ledger_db) as other, ThreadPoolExecutor(1) as owner:
            waiting: list[Future[None]] = []

            def released(conn: Connection, *args: Any, **options: Any) -> None:
                release(conn, *args, **options)
                waiting.append(owner.submit(go_on, other))
                if conn.dialect.name == "postgresql":
                    _wait_until_blocked(ledger_db)

            with patch.object(cleanup, name, released):
                cleaned = _clean(ledger_db, context, clock)
            assert cleaned == (1, 1)
            with pytest.raises(PayloadLedgerError) as refused:
                waiting[0].result(timeout=60)
        assert str(refused.value) == PREPARATION_RELEASED

    def test_retention_between_two_pages_never_takes_a_living_owners_pin(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)
        cleaned: list[tuple[int, int]] = []

        def retention(_: int) -> None:
            clock.ahead += timedelta(minutes=4)
            cleaned.append(_clean(ledger_db, context, clock))

        with _after_each_page(retention):
            adopted = context.inherit(pin)
        assert cleaned == [(0, 0)] * len(cleaned)
        assert len(cleaned) >= _PAGES
        assert _open_pins(ledger_db) == (1, len(pin.members))
        promoted(adopted)

    def test_a_removal_beside_the_adoption_takes_only_what_the_source_does_not_hold(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        # The purge may take the payloads of either run. Only the pin of the adoption keeps the shared ones.
        _completed(ledger_db, tmp_path, grade=Grade.ATTRIBUTABLE_ONLY)
        _completed(ledger_db, tmp_path, payloads=4 * _PAGES + 3, run_id="twin", grade=Grade.ATTRIBUTABLE_ONLY)
        context, pin = _begin(ledger_db, tmp_path)
        removed: list[int] = []

        def purge_the_twin(_: int) -> None:
            purged = _pass(ledger_db, context.store.binding, cutoff=_cutoff(ledger_db), page_size=10)
            removed.append(sum(batch.physical_removals for batch in purged.batches))

        with _after_each_page(purge_the_twin):
            adopted = context.inherit(pin)
        assert sum(removed) == 3
        token = promoted(adopted)
        active = adopted.activate(token=token)
        assert {active.retrieve(member.sha256) for member in pin.members} == {f"source payload {n}".encode() for n in range(4 * _PAGES)}

    def test_a_nomination_alone_cannot_release_a_renewed_pin(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _completed(ledger_db, tmp_path, payloads=4)
        context, pin = _begin(ledger_db, tmp_path)
        monkeypatch.setattr(cleanup, "read_landscape_decision_time", lambda conn: read_landscape_decision_time(conn) + timedelta(hours=1))
        with purge(ledger_db, context.store.binding) as scope, pytest.raises(PayloadPinError, match="cannot be settled yet"):
            cleanup.expire_source_pins(scope, limit=1)
        assert _open_pins(ledger_db) == (1, 4)

        # A pin that its owner released after the nomination is left as it is.
        def released_first(conn: Connection, **holder: Any) -> None:
            lock_pin_holder_on(conn, **holder)
            release_pin_on(conn, context.store.binding, pin)

        with purge(ledger_db, context.store.binding) as scope, patch.object(cleanup, "lock_pin_holder_on", released_first):
            assert cleanup.expire_source_pins(scope, limit=1) == 0

    def test_two_adoptions_of_the_same_payloads_do_not_disturb_each_other(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        _completed(ledger_db, tmp_path)
        first, first_pin = _begin(ledger_db, tmp_path, run_id="first")
        second, second_pin = _begin(ledger_db, tmp_path, run_id="second", mode=RunMode.VERIFY)
        finished: list[RunPayloadContext] = []

        def between(page: int) -> None:
            if page == 2:
                finished.append(second.inherit(second_pin))
            elif finished:
                clock.ahead += timedelta(minutes=3)

        with _after_each_page(between):
            finished.append(first.inherit(first_pin))
        assert clock.ahead > timedelta(minutes=5)
        promoted(finished[1])
        release_source_pin(ledger_db, admission=first.admission, pin=first_pin)
        # The end of one leaves the pin of the other as it is.
        assert _open_pins(ledger_db) == (1, len(second_pin.members))
        assert sha256(finished[0].store.retrieve(second_pin.members[0].sha256)).hexdigest() == second_pin.members[0].sha256

    def test_a_share_that_is_read_slowly_stays_held_until_its_grant_ends(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        service = _shares(ledger_db, tmp_path)
        with ledger_db.connection() as conn:
            until = read_landscape_decision_time(conn) + timedelta(minutes=20)
        grant = service.create(grant_id="shared", scope="import", expires_at=until, snapshot=_SNAPSHOT, files=_FILES)
        with service.hold(grant, owner_id="reader") as held:
            for digest in held.file_sha256s:
                clock.ahead += timedelta(minutes=3)
                held.retrieve(digest)
            assert clock.ahead == timedelta(minutes=18)
            with ledger_db.read_only_connection() as conn:
                end = conn.scalar(select(pins.c.expires_at))
                assert end is not None and end.replace(tzinfo=until.tzinfo) == until
            clock.ahead += timedelta(minutes=3)
            with pytest.raises(PayloadPinError):
                held.retrieve(held.file_sha256s[0])

    def test_the_database_lets_an_end_move_later_only_for_an_open_pin_and_a_staged_run(
        self, ledger_db: LandscapeDB, tmp_path: Path
    ) -> None:
        _completed(ledger_db, tmp_path, payloads=4)
        context, pin = _begin(ledger_db, tmp_path)
        service = _shares(ledger_db, tmp_path)
        with ledger_db.write_connection() as conn:
            soon = read_landscape_decision_time(conn) + timedelta(minutes=1)
            reserve_holder_on(
                conn,
                service.binding,
                kind=PayloadHolderKind.SHARE,
                holder_id="share",
                owner_id="issuer",
                request_id="share",
                expires_at=soon,
            )
        later, earlier = timedelta(seconds=1), timedelta(seconds=-1)
        pinned = pins.c.pin_id == pin.pin_id
        staging = holders.c.holder_id == "target"

        def moved(table: Table, match: ColumnElement[bool], by: timedelta, **values: Any) -> None:
            with ledger_db.write_connection() as conn:
                end = conn.scalar(select(table.c.expires_at).where(match))
                assert end is not None
                assert conn.execute(table.update().where(match).values(expires_at=end + by, **values)).rowcount == 1

        moved(pins, pinned, later)
        moved(holders, staging, later)
        with ledger_db.read_only_connection() as conn:
            now = read_landscape_decision_time(conn)
        refused: tuple[tuple[Table, ColumnElement[bool], timedelta, dict[str, Any]], ...] = (
            (pins, pinned, earlier, {}),
            (pins, pinned, later, {"released_at": now}),
            (pins, pinned, later, {"owner_id": "other"}),
            (holders, staging, earlier, {}),
            (holders, staging, later, {"owner_id": "other"}),
            (holders, staging, later, {"reserved_until": now + timedelta(days=1)}),
            (holders, holders.c.holder_id == "share", later, {}),
        )
        for table, match, by, values in refused:
            with pytest.raises(IntegrityError):
                moved(table, match, by, **values)
        release_source_pin(ledger_db, admission=context.admission, pin=pin)
        context.retire_staging()
        for table, match in ((pins, pinned), (holders, staging)):
            with pytest.raises(IntegrityError):
                moved(table, match, later)

    def test_a_large_publication_is_compared_in_ranges_that_leave_no_gap(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)
        adopted = context.inherit(pin)
        promoted(adopted)
        receipt = _header_receipt(adopted.admission, adopted.associations)
        monkeypatch.setattr(publication, "_COMPARED_ROWS", 7)
        # The header already holds the count and a hash of all members. Compare the rows alone.
        monkeypatch.setattr(publication, "_same_header", lambda *_: True)
        statements: list[int] = []

        def rows(_conn: Connection, cursor: Any, statement: str, parameters: Any, *_: object) -> None:
            if "payload_" in statement:
                statements.append(len(parameters))

        with ledger_db.read_only_connection() as conn:
            event.listen(conn, "before_cursor_execute", rows)
            assert publication.matches_publication_on(conn, receipt)
            # 40 members and 40 fields in ranges of 7: a list, a check of its claims, and the fields.
            assert len(statements) >= 3 * 6
            for index in (0, 6, 7, 20, 39):
                member = receipt.obligations[index]
                rest = tuple(kept for kept in receipt.obligations if kept != member)
                fields = tuple(role for role in receipt.associations if role.sha256 != member.sha256)
                assert not publication.matches_publication_on(conn, replace(receipt, obligations=rest, associations=fields))
                assert not publication.matches_publication_on(conn, replace(receipt, associations=fields))
                other = replace(member, attempt_id="0" * 32)
                changed = tuple(other if kept == member else kept for kept in receipt.obligations)
                assert not publication.matches_publication_on(conn, replace(receipt, obligations=changed))

    @pytest.mark.parametrize(("payloads", "expected"), [(32, [4, 8, 10, 10]), (35, [4, 8, 10, 10, 3])], ids=["full", "rest"])
    def test_the_pages_of_a_takeover_grow_to_their_size_and_leave_nothing_out(
        self, ledger_db: LandscapeDB, tmp_path: Path, payloads: int, expected: list[int]
    ) -> None:
        _completed(ledger_db, tmp_path, payloads=payloads)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(adopt_members=10))
        taken, running = _taken_over(ledger_db, context, pin)
        assert [len(sealed.members) for sealed in taken] == expected
        assert [len(sealed.members) for sealed in running] == expected
        for pages in (taken, running):
            assert sorted(member.sha256 for sealed in pages for member in sealed.members) == [member.sha256 for member in pin.members]

    def test_a_larger_page_sends_no_more_statements(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path, payloads=4 + 8 + 16 + 32)
        context, pin = _begin(ledger_db, tmp_path)
        sent, marks = [0], []

        def count(*_: object) -> None:
            sent[0] += 1

        event.listen(ledger_db.engine, "before_cursor_execute", count)
        try:
            with _after_each_page(lambda _: marks.append(sent[0])):
                adopted = context.inherit(pin)
                token = promoted(adopted)
                started = sent[0]
                adopted.activate(token=token)
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", count)
        taken, running = marks[:4], marks[4:]
        # The first page also has the statements that come before it. The page of 32 has as many as the page of 8.
        assert taken[1] - taken[0] == taken[3] - taken[2]
        assert running[1] - running[0] == running[3] - running[2]
        assert started < running[0]
        # A payload in pages of 50 costs two of each. Pages of 4 cost it more than 20.
        assert taken[3] - taken[2] <= 110
        assert running[3] - running[2] <= 110

    def test_a_disk_that_turns_slow_makes_the_pages_smaller_and_ends_no_start(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        _completed(ledger_db, tmp_path, payloads=4 + 8 + 16 + 8 + 4)
        context, pin = _begin(ledger_db, tmp_path)
        read, verified = files._verify_bytes, 0

        def slow_after_two_pages(*arguments: Any, **options: Any) -> bytes | None:
            nonlocal verified
            verified += 1
            if verified > 4 + 8:
                # Several megabytes at a megabyte a second. The third page takes longer than one operation may.
                clock.ahead += timedelta(seconds=3)
            return read(*arguments, **options)

        with patch.object(files, "_verify_bytes", slow_after_two_pages):
            taken, running = _taken_over(ledger_db, context, pin)
        assert [len(sealed.members) for sealed in taken] == [4, 8, 16, 8, 4]
        # The activation starts again with a small page. Each took a quarter of its time or more.
        assert [len(sealed.members) for sealed in running] == [4, 2] * 6 + [4]

    def test_a_page_of_a_takeover_reads_a_bounded_number_of_bytes(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        source = staged(ledger_db, tmp_path, run_id="origin")
        for number in range(12):
            source.store.store_as(f"{number:02}".encode() * 512 * 1024, field_name=f"input_{number}", critical=True)
        _finish(_Writer(ledger_db, source.store.binding, source.activate(token=promoted(source)).authority))
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(adopt_bytes=3 * 1024 * 1024 + 1))
        taken, running = _taken_over(ledger_db, context, pin)
        assert [len(sealed.members) for sealed in taken] == [len(sealed.members) for sealed in running] == [3, 3, 3, 3]
        # A payload that is larger than a page may read is a page of its own.
        again, pin = _begin(ledger_db, tmp_path, run_id="again", policy=RunPayloadPolicy(adopt_bytes=1024))
        assert [len(sealed.members) for sealed in _taken_over(ledger_db, again, pin)[0]] == [1] * 12

    def test_a_start_killed_inside_a_page_is_settled_with_its_reservation(
        self, ledger_db: LandscapeDB, tmp_path: Path, clock: _Clock
    ) -> None:
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)
        read, verified = files._verify_bytes, 0

        def killed_in_the_third_page(*arguments: Any, **options: Any) -> bytes | None:
            nonlocal verified
            verified += 1
            if verified == 4 + 8 + 5:
                raise KeyboardInterrupt
            return read(*arguments, **options)

        def left(state: PayloadClaimState) -> int:
            with ledger_db.read_only_connection() as conn:
                match = (claims.c.holder_id == "target") & (claims.c.state == state) & claims.c.protection_ended_by.is_(None)
                return conn.scalar(select(func.count()).select_from(claims).where(match)) or 0

        with patch.object(files, "_verify_bytes", killed_in_the_third_page), pytest.raises(KeyboardInterrupt):
            context.inherit(pin)
        assert (left(PayloadClaimState.SEALED), left(PayloadClaimState.PENDING)) == (4 + 8, 16)
        clock.ahead += timedelta(minutes=11)
        assert _clean(ledger_db, context, clock) == (1, 1)
        assert (left(PayloadClaimState.SEALED), left(PayloadClaimState.PENDING)) == (0, 0)
        # The same command starts again.
        again, pin = _begin(ledger_db, tmp_path, run_id="again")
        _taken_over(ledger_db, again, pin)

    def test_the_pages_of_a_large_takeover_reach_fifty(self, tmp_path: Path) -> None:
        policy, binding = RunPayloadPolicy(), PayloadBinding(namespace="0" * 32, store_id="s", root_id="r", root=tmp_path)
        missing = tuple(f"{number:064x}" for number in range(400))
        pages = tuple(_adoption_pages(missing, binding, policy))
        assert [part.stop - part.start for part in pages] == [4, 8, 16, 32, 50, 50, 50, 50, 50, 50, 40]
        assert tuple(key for part in pages for key in missing[part]) == missing
        # Each page has at least the time that pages of four had for the same payloads.
        assert policy.adoption_deadline(50) - monotonic() == pytest.approx(30 * 13, abs=5)

    def test_the_time_of_a_whole_check_follows_its_members(self) -> None:
        policy = RunPayloadPolicy()
        for members, operations in ((0, 1), (1, 1), (100, 1), (101, 2), (320_000, 3200)):
            assert policy.deadline(members=members) - monotonic() == pytest.approx(30 * operations, abs=5)

    def test_the_admission_checks_pages_and_not_single_seals(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path, payloads=4 * 30)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(adopt_members=4))
        adopted = context.inherit(pin)
        assert len(adopted.admission.sealed) == 30
        statements = 0

        def count(*_: object) -> None:
            nonlocal statements
            statements += 1

        event.listen(ledger_db.engine, "before_cursor_execute", count)
        try:
            promoted(adopted)
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", count)
        # One page of 100 seals each time. Single checks took more than 13 statements for each of the 30.
        assert statements < 200

    def test_what_others_wait_for_sends_no_more_statements_for_more_payloads(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """Pin, header and release hold the lock of every payload writer. None of them may work through the payloads one by one."""
        sent: list[int] = []
        for payloads in (4 * 3, 4 * 40):
            source, target = f"source-{payloads}", f"target-{payloads}"
            _completed(ledger_db, tmp_path, payloads=payloads, run_id=source)
            context = staged(ledger_db, tmp_path, run_id=target)
            with _longest_writer(ledger_db) as pinned:
                pin = prepare_source_pin(ledger_db, admission=context.admission, source_run_id=source, mode=RunMode.REPLAY)
            assert pin is not None
            adopted = context.inherit(pin)
            with _longest_writer(ledger_db) as admitted:
                token = promoted(adopted)
            adopted.activate(token=token)
            with _longest_writer(ledger_db) as released:
                release_source_pin(ledger_db, admission=adopted.admission, pin=pin)
            sent += [writer.statements for writer in (pinned, admitted, released)]
            assert not any(writer.many for writer in (pinned, admitted, released))
        assert sent[:3] == sent[3:]
        # The header on PostgreSQL sends the most: 64.
        assert max(sent) <= 64

    def test_a_large_takeover_is_written_and_released_in_several_documents(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bulk_rows, "ROWS_PER_STATEMENT", 7)
        _completed(ledger_db, tmp_path, payloads=30)
        context, pin = _begin(ledger_db, tmp_path)
        adopted = context.inherit(pin)
        adopted.activate(token=promoted(adopted))
        release_source_pin(ledger_db, admission=adopted.admission, pin=pin)
        header = _header_receipt(adopted.admission, adopted.associations)
        with ledger_db.read_only_connection() as conn:
            assert publication.matches_publication_on(conn, header)
            assert conn.scalar(select(func.count()).select_from(pin_members).where(pin_members.c.released_at.is_not(None))) == 30

    def test_a_pin_is_refused_when_the_source_gave_up_a_payload_since_it_was_read(
        self, ledger_db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _completed(ledger_db, tmp_path)
        context = staged(ledger_db, tmp_path, run_id="target")
        draft = inheritance.draft_source_pin

        def given_up(binding: PayloadBinding, **request: Any) -> PinDraft:
            drafted = draft(binding, **request)
            with ledger_db.write_connection() as conn:
                digest = drafted.pin.members[-1].sha256
                changed = conn.execute(digests.update().where(digests.c.sha256 == digest).values(protection_hint=0))
                assert changed.rowcount == 1
            return drafted

        monkeypatch.setattr(inheritance, "draft_source_pin", given_up)
        with pytest.raises(PayloadPinError, match="Incomplete live publication"):
            prepare_source_pin(ledger_db, admission=context.admission, source_run_id="origin", mode=RunMode.REPLAY)
        assert _stored(ledger_db, "target") == {}

    def test_a_header_is_refused_when_a_payload_was_given_up_since_it_was_checked(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """The rows are stored before the deciding count. A refusal takes all of them back, and the run was never recorded."""
        _completed(ledger_db, tmp_path)
        context, pin = _begin(ledger_db, tmp_path)
        adopted = context.inherit(pin)
        before = _stored(ledger_db, "target")
        store, stored = test_runtime.header_rows_on, []

        @contextmanager
        def given_up(conn: Connection, *arguments: Any) -> Iterator[None]:
            with store(conn, *arguments):
                # The rows are there, and the content is no longer protected when the admission counts.
                stored.append(conn.scalar(select(func.count()).select_from(obligations).where(obligations.c.holder_id == "target")))
                changed = conn.execute(digests.update().where(digests.c.sha256 == pin.members[-1].sha256).values(protection_hint=0))
                assert changed.rowcount == 1
                yield

        with patch.object(test_runtime, "header_rows_on", given_up), pytest.raises(PayloadLedgerError):
            promoted(adopted)
        assert stored == [len(pin.members)]
        assert _stored(ledger_db, "target") == before
        # The reservation is as it was, so the same start succeeds.
        adopted.activate(token=promoted(adopted))

    def test_another_run_writes_and_starts_while_a_replay_takes_over(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path)
        over = Event()

        def beside() -> int:
            done = 0
            with _another_process(ledger_db) as other:
                while not over.is_set() or not done:
                    run = staged(other, tmp_path, run_id=f"beside-{done}")
                    run.store.store_as(f"beside {done}".encode(), field_name="input", critical=True)
                    run.activate(token=promoted(run)).store(f"beside {done}, active".encode())
                    done += 1
            return done

        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(beside)
            try:
                context, pin = _begin(ledger_db, tmp_path)
                adopted = context.inherit(pin)
                adopted.activate(token=promoted(adopted))
                release_source_pin(ledger_db, admission=adopted.admission, pin=pin)
            finally:
                over.set()
            assert running.result() > 0

    @contextmanager
    def _held_at_the_second_page(self, db: LandscapeDB, *, seconds: float, then: Callable[[], object]) -> Iterator[None]:
        """Another writer takes the lock after the first page and keeps it until ``then`` has run, or to the end."""
        release = Event()
        with ExitStack() as held, ThreadPoolExecutor(1) as pool:

            def hold(page: int) -> None:
                if page == 1:
                    held.enter_context(hold_database(db, release))
                    pool.submit(lambda: (sleep(seconds), then(), release.set()))

            with _after_each_page(hold):
                yield

    def test_a_page_of_a_takeover_does_not_count_the_wait_for_a_held_lock(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path, payloads=8)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(limits=limits(), operation_seconds=1.0, adopt_members=4))
        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(),
            self._held_at_the_second_page(ledger_db, seconds=2.5, then=lambda: None),
        ):
            start = monotonic()
            adopted = context.inherit(pin)
            assert monotonic() - start >= 2.5
        assert len(adopted.store._receipts.by_digest) == 8

    def test_a_stop_ends_the_wait_inside_a_page_of_a_takeover(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path, payloads=8)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(limits=limits(), operation_seconds=1.0, adopt_members=4))
        stop, seen = Event(), Event()

        def ask() -> None:
            stop.set()
            # The lock is still held when the wait ends.
            assert seen.wait(20)

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=stop).at_work(),
            self._held_at_the_second_page(ledger_db, seconds=2.0, then=ask),
        ):
            start = monotonic()
            with pytest.raises(LockWaitStopped):
                context.inherit(pin)
            assert 2.0 <= monotonic() - start < 6
            seen.set()

    def test_a_page_of_a_takeover_still_ends_when_the_time_that_counts_is_used_up(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        """After a wait that did not count, a database that answers nothing any more ends the page at its own limit."""
        _completed(ledger_db, tmp_path, payloads=8)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(limits=limits(), operation_seconds=1.0, adopt_members=4))
        reason, claim_on = arbitration.transient_reason, ledger_store.claim_on
        released, refused = Event(), 0

        def told(exc: BaseException, engine: Any) -> str | None:
            return "connect" if isinstance(exc, OperationalError) and str(exc.orig) == "no session" else reason(exc, engine)

        def claim(conn: Connection, *arguments: Any, **options: Any) -> Any:
            nonlocal refused
            if not released.is_set():
                return claim_on(conn, *arguments, **options)
            refused += 1
            raise OperationalError("SELECT 1", None, ConnectionResetError("no session"))

        with (
            RunLockWaits(ledger_db.engine, run_id="a-run", stop=Event()).at_work(),
            patch.object(arbitration, "transient_reason", told),
            patch.object(ledger_store, "claim_on", claim),
            self._held_at_the_second_page(ledger_db, seconds=2.0, then=released.set),
        ):
            start = monotonic()
            with pytest.raises(OperationalError, match="no session"):
                context.inherit(pin)
            assert 2.0 + 0.7 <= monotonic() - start < 8
        assert refused >= 2

    def test_a_page_outside_a_run_at_work_ends_at_its_limit_beside_a_held_lock(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _completed(ledger_db, tmp_path, payloads=8)
        context, pin = _begin(ledger_db, tmp_path, policy=RunPayloadPolicy(limits=limits(), operation_seconds=1.0, adopt_members=4))
        done = Event()
        with self._held_at_the_second_page(ledger_db, seconds=0, then=lambda: done.wait(20)):
            start = monotonic()
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)):
                context.inherit(pin)
            assert monotonic() - start < 6
            done.set()


class TestAdoptionTime(AdoptionTimeCases):
    """SQLite. PostgreSQL runs the same cases."""

    @pytest.mark.parametrize(
        ("table", "refusal"),
        [
            ("payload_pin_members", "Expected all pin members"),
            ("payload_obligations", "Incomplete payload obligations of a RUN header"),
            ("payload_associations", "Incomplete payload associations of a RUN header"),
        ],
    )
    def test_a_row_that_the_database_did_not_store_refuses_the_whole_step(
        self, ledger_db: LandscapeDB, tmp_path: Path, table: str, refusal: str
    ) -> None:
        _completed(ledger_db, tmp_path)
        key = sha256(b"source payload 7").hexdigest()

        def lose_one_row() -> None:
            with ledger_db.write_connection() as conn:
                conn.exec_driver_sql(
                    f"CREATE TRIGGER lose_one BEFORE INSERT ON {table} WHEN NEW.sha256 = '{key}' BEGIN SELECT RAISE(IGNORE); END"
                )

        if table == "payload_pin_members":
            lose_one_row()
            with pytest.raises(PayloadPinError, match=refusal):
                _begin(ledger_db, tmp_path)
            assert _open_pins(ledger_db) == (0, 0)
            return
        context, pin = _begin(ledger_db, tmp_path)
        adopted = context.inherit(pin)
        lose_one_row()
        with pytest.raises(PayloadPublicationError, match=refusal):
            promoted(adopted)
        assert _state(ledger_db) == PayloadHolderState.STAGING
