"""Preserve caller ownership refusal across pipeline error wrapping."""

from collections.abc import Callable

from elspeth.engine._tier_1_chain import raise_keeping_own_links, tier_1_error_in_chain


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
