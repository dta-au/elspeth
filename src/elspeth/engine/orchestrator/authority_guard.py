"""Preserve caller ownership refusal across pipeline error wrapping."""

import logging
from collections.abc import Callable

from elspeth.engine._tier_1_chain import raise_keeping_own_links, tier_1_error_in_chain

logger = logging.getLogger(__name__)


class CallerAuthorityGuard:
    """Latch caller refusal separately from processing failures.

    Ownership loss is not evidence that the pipeline failed. The lifecycle
    stops its heartbeat and relinquishes its seat before propagating the
    original refusal, leaving the successor to reconcile durable work.
    """

    def __init__(self, callback: Callable[[], None] | None) -> None:
        self._callback = callback
        self._failure: BaseException | None = None

    def check(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._callback is not None:
            try:
                self._callback()
            except BaseException as exc:
                self._failure = exc
                raise

    @property
    def lost(self) -> bool:
        return self._failure is not None

    def raise_on_loss(self, pending: BaseException) -> None:
        if self._failure is not None:
            integrity_failure = tier_1_error_in_chain(pending)
            raise_keeping_own_links(self._failure if integrity_failure is None else integrity_failure)

    def ask_before_stamp(self, pending: BaseException) -> None:
        """Ask the caller once more before ``pending`` is recorded as the run's ending.

        An error can reach the run on a path that never asked the caller: a
        plugin's own thread, for one. If the caller no longer owns the run,
        that error is not the run's ending, and it takes the ending of a lost
        authority instead. A refusal already latched is not asked again.
        """
        if self._failure is None and self._callback is not None:
            try:
                self._callback()
            except BaseException as exc:
                self._failure = exc
                # The refusal is raised instead of the pending error, and the
                # run's record is no longer this caller's to write. Classes
                # only: an error text may quote row data.
                logger.warning(
                    "The caller took this run back from this process (%s), so the error that was ending it is not recorded: %s",
                    type(exc).__name__,
                    type(pending).__name__,
                )
        self.raise_on_loss(pending)
