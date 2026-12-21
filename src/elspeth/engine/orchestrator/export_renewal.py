"""Independent seat renewal for a terminal audit export re-drive."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Condition, Thread

from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import SingletonThreadPool, StaticPool

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.coordination import DEFAULT_RUN_HEARTBEAT_SECONDS, DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository

_CAPACITY = "Audit export re-drive requires independent snapshot and renewal connections"
_PARTIAL = "Audit export authority lost or unconfirmed. External publication may be partial. Reconcile before retrying."


class ExportAuthorityLost(RuntimeError):
    """No further effects or registration may use this re-drive's authority."""

    def __init__(self) -> None:
        super().__init__(_PARTIAL)


def _failure_priority(error: BaseException) -> int:
    if not isinstance(error, Exception):
        return 2
    return 1 if isinstance(error, contract_errors.TIER_1_ERRORS) else 0


class ExportRenewal:
    """One worker holds a connection, with no open transaction between beats.

    Effect checks request a fresh committed renewal on the same worker. A
    periodic beat already in flight when a request arrives cannot satisfy it.
    """

    def __init__(self, db: LandscapeDB, repository: RunCoordinationRepository) -> None:
        self._db = db
        self._repository = repository
        self._condition = Condition()
        self._token: CoordinationToken | None = None
        self._failure: BaseException | None = None
        self._stopping = False
        self._ready = False
        self._requested = 0
        self._confirmed = 0

    @contextmanager
    def reserve(self) -> Iterator[None]:
        """Prove two physical connections before the seat grant. Join before release."""
        if isinstance(self._db.engine.pool, (StaticPool, SingletonThreadPool)):
            raise RuntimeError(_CAPACITY)
        thread: Thread | None = None
        body_error: BaseException | None = None
        try:
            try:
                with self._db.engine.connect() as snapshot:
                    worker = Thread(target=self._run, args=(snapshot.connection.driver_connection,), name="audit-export-renewal")
                    worker.start()
                    thread = worker
                    with self._condition:
                        self._condition.wait_for(lambda: self._ready or self._failure is not None)
                        if self._failure is not None:
                            raise self._failure
            except PoolTimeout as exc:
                raise RuntimeError(_CAPACITY) from exc
            try:
                yield
            except BaseException as exc:
                body_error = exc
                raise
        finally:
            if thread is not None:
                with self._condition:
                    self._stopping = True
                    self._condition.notify_all()
                thread.join()
            # A periodic beat may fail independently while the body unwinds.
            # check() already forwards the same failure directly or as its cause.
            failure = self._failure
            if body_error is not None and failure is not None and failure is not body_error and failure is not body_error.__cause__:
                primary, secondary = body_error, failure
                if _failure_priority(failure) > _failure_priority(body_error):
                    primary, secondary = failure, body_error
                if primary.__cause__ is not None:
                    raise primary from BaseExceptionGroup("Concurrent export failures", [primary.__cause__, secondary])
                raise primary from secondary
        self._raise_failure()

    def activate(self, token: CoordinationToken) -> None:
        with self._condition:
            self._token = token
        self.check()

    def check(self) -> None:
        """Fail closed on any missed or unconfirmed renewal."""
        with self._condition:
            if self._stopping or self._token is None:
                raise ExportAuthorityLost()
            self._requested += 1
            request = self._requested
            self._condition.notify_all()
            self._condition.wait_for(lambda: self._confirmed >= request or self._failure is not None or self._stopping)
            self._raise_failure()
            if self._stopping:
                raise ExportAuthorityLost()

    def _raise_failure(self) -> None:
        failure = self._failure
        if failure is None:
            return
        if _failure_priority(failure):
            raise failure
        raise ExportAuthorityLost() from failure

    def _run(self, snapshot_driver: object) -> None:
        try:
            with self._db.engine.connect() as reserved:
                if reserved.connection.driver_connection is snapshot_driver:
                    raise RuntimeError(_CAPACITY)
                with self._condition:
                    self._ready = True
                    self._condition.notify_all()
                    self._condition.wait_for(lambda: self._token is not None or self._stopping)
                while True:
                    with self._condition:
                        self._condition.wait_for(
                            lambda: self._stopping or self._requested > self._confirmed, timeout=DEFAULT_RUN_HEARTBEAT_SECONDS
                        )
                        if self._stopping:
                            return
                        request = self._requested
                        token = self._token
                    assert token is not None
                    self._repository.renew_export_leadership(
                        token=token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, reserved=reserved
                    )
                    with self._condition:
                        self._confirmed = request
                        self._condition.notify_all()
        except BaseException as exc:
            # Ferry even process-control exceptions back to the driving thread.
            with self._condition:
                self._failure = exc
                self._condition.notify_all()
