"""Requests for a run recovery pass ahead of the periodic one."""

from __future__ import annotations

import asyncio


class EarlyRecoveryPasses:
    """Asks the periodic recovery task for a pass now, for runs their workers left to recovery.

    A request is made on the event loop after the worker's session lease is
    released, so the pass can take the run at once. Requests are not queued:
    all the runs named before the task wakes are answered by one pass. Used on
    the event loop only.

    ``retry_at`` holds, by run, when a run that an early pass could not decide
    is looked at once more, on the loop's clock. It is kept here because that
    moment can lie after the next periodic pass. Under ``None`` it holds when
    the pass at start-up is made once more, for whatever runs there are then.
    """

    def __init__(self) -> None:
        self._requested = asyncio.Event()
        self._run_ids: set[str] = set()
        self.retry_at: dict[str | None, float] = {}

    def request(self, run_id: str) -> None:
        """Ask for a pass for ``run_id``."""
        self._run_ids.add(run_id)
        self._requested.set()

    async def wait(self, seconds: float) -> frozenset[str]:
        """Wait up to ``seconds`` for a request; return the runs named, or an empty set when none came."""
        try:
            async with asyncio.timeout(seconds):
                await self._requested.wait()
        except TimeoutError:
            return frozenset()
        self._requested.clear()
        named = frozenset(self._run_ids)
        self._run_ids.clear()
        return named
