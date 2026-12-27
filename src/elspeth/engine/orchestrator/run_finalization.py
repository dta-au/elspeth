"""Track the terminal transaction and heartbeat for one leader invocation."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import elspeth.contracts.errors as contract_errors
from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.held_locks import LockWaitStopped
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine._best_effort import best_effort

if TYPE_CHECKING:
    from elspeth.contracts.coordination import CoordinationToken
    from elspeth.core.landscape.factory import RecorderFactory
    from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread

logger = logging.getLogger(__name__)


def settle_staged_payloads(factory: RecorderFactory, *, run_id: str) -> None:
    """Register the payloads this process staged for the run and never recorded, while its authority holds.

    A row whose transaction never ran (a retried or cancelled call, a failed plugin) leaves such a
    payload. A failure here is logged and never replaces the error or the status in flight.
    """
    store = factory.payload_store
    if isinstance(store, RunPayloadStore):
        with best_effort("Register staged payloads at an orderly end", run_id=run_id):
            store.settle_staged()


@contextmanager
def cleanup_after_the_end(run_id: str) -> Iterator[None]:
    """A step after the run's end is recorded. A stop that ends its wait for a lock leaves it out and changes no outcome."""
    try:
        yield
    except LockWaitStopped as stopped:
        logger.warning("Run %s has ended. One step of its clean-up is left out, because the process was asked to stop: %s", run_id, stopped)


class RunFinalization:
    def __init__(self) -> None:
        self.status: RunStatus | None = RunStatus.RUNNING
        #: The stop that ended the wait of the run's last write. The record of the run stays open then.
        self.left_open_by: LockWaitStopped | None = None
        self.release_attempted = False
        self._stop_attempted = False
        self._heartbeat_stopped = True

    def finalize(self, factory: RecorderFactory, status: RunStatus, *, coordination_token: CoordinationToken) -> None:
        settle_staged_payloads(factory, run_id=coordination_token.run_id)
        try:
            factory.run_lifecycle.finalize_run(status, coordination_token=coordination_token)
            self.status = status
        except BaseException as failure:
            # The transaction may already have committed when its readback is
            # interrupted. Only a confirmed RUNNING record permits a failure stamp.
            self.status = None
            with best_effort("Read terminal status after finalize failure", run_id=coordination_token.run_id):
                record = factory.run_lifecycle.get_run(coordination_token.run_id)
                if record is not None:
                    self.status = record.status
            if self.status is not status or not isinstance(failure, LockWaitStopped):
                raise
            # The stop came after the end was recorded, so it ended nothing.

    @contextmanager
    def may_be_left_open(self, run_id: str) -> Iterator[None]:
        """The record of an interrupted run. If a stop ends its wait for a lock, the caller of the run learns of it."""
        try:
            yield
        except LockWaitStopped as stopped:
            self.left_open_by = stopped
            logger.warning("Run %s was stopped, and its record stays open: %s", run_id, stopped)

    def stop_heartbeat(self, heartbeat: RunHeartbeatThread | None) -> None:
        if heartbeat is not None and not self._stop_attempted:
            self._heartbeat_stopped = False
            try:
                heartbeat.stop()
                self._heartbeat_stopped = True
            except TimeoutError:
                # A join exhausted its budget. Retain the seat even if the
                # worker later quiesces, and avoid a second blocking join.
                self._stop_attempted = True
                raise
            self._stop_attempted = True

    @staticmethod
    def heartbeat_failure(heartbeat: RunHeartbeatThread | None) -> BaseException | None:
        """The fatal error that the beat thread stored and nobody has raised yet, if any.

        It is on no error chain of the run's own thread, so an ending that
        depends on what went wrong has to ask for it.
        """
        return None if heartbeat is None else heartbeat.fatal_failure()

    @staticmethod
    def check_final_heartbeat(heartbeat: RunHeartbeatThread | None) -> None:
        if heartbeat is None:
            return
        pending = sys.exception()
        if isinstance(pending, (*contract_errors.TIER_1_ERRORS, KeyboardInterrupt, SystemExit)):
            with best_effort("Check final heartbeat during exception propagation"):
                heartbeat.raise_fatal_failure()
        else:
            heartbeat.raise_fatal_failure()

    def release(
        self,
        factory: RecorderFactory,
        *,
        coordination_token: CoordinationToken,
        authority_lost: bool = False,
        left_for_successor: bool = False,
    ) -> None:
        """Release at most once, after heartbeat quiescence and one of three endings.

        A durable terminal status; a caller that no longer owns the run
        (``authority_lost``); or a run that this leader leaves RUNNING for a
        successor because the audit database gave no answer
        (``left_for_successor``). The last two record no status: the seat is
        vacated so that the successor need not wait for it to lapse.
        """
        if self.release_attempted or not self._heartbeat_stopped:
            return
        if not (authority_lost or left_for_successor) and (self.status is None or self.status is RunStatus.RUNNING):
            return
        with (
            cleanup_after_the_end(coordination_token.run_id),
            best_effort("Release run leader seat", run_id=coordination_token.run_id),
        ):
            self.release_attempted = True
            factory.run_coordination.release_seat(token=coordination_token)
