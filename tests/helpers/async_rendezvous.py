"""Wait for a test rendezvous without hiding the task that is meant to reach it."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from typing import Any, Never

import httpx
import pytest

# A hang guard, not a performance budget. The rendezvous points these tests
# wait for sit behind real SQLite work on the shared worker pool: every
# statement may wait up to the 5 s busy_timeout and every worker hop up to 1 s
# for admission, so a loaded host can take several seconds and still be
# correct. 30 s sits above those bounds; reaching it means the producer is
# stuck, not slow.
RENDEZVOUS_HANG_GUARD_SECONDS = 30.0


def _retrieve_exception[T](future: asyncio.Future[T]) -> None:
    """Observe a private future even if it finishes after the drain returns."""
    if not future.cancelled():
        future.exception()


async def drain_after_failure[T](
    task: asyncio.Future[T] | Future[T],
    failure: BaseException,
    *,
    label: str,
    timeout: float = RENDEZVOUS_HANG_GUARD_SECONDS,
    waiter: asyncio.Task[None] | None = None,
) -> Never:
    """Cancel the worker and optional entry waiter, then observe both under one deadline.

    Propagate caller cancellation only after recording the drain outcome and the original failure.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    # Cancel the physical Future first. Cancelling its wrapper would hide a still-running thread.
    task.cancel()
    watched: set[asyncio.Future[Any]] = set()
    if isinstance(task, Future):
        wrapper = asyncio.wrap_future(task)
        wrapper.add_done_callback(_retrieve_exception)
        watched.add(wrapper)
    else:
        watched.add(task)
    if waiter is not None:
        waiter.cancel()
        watched.add(waiter)

    interrupted = None
    while (remaining := deadline - loop.time()) > 0:
        try:
            await asyncio.wait(watched, timeout=remaining)
            break
        except asyncio.CancelledError as cancellation:
            interrupted = cancellation

    waiter_error = None
    waiter_timeout = None
    if waiter is not None:
        if not waiter.done():
            waiter.add_done_callback(_retrieve_exception)
            waiter_timeout = f"Waiter for {label} did not settle within {timeout:g}s of cancellation"
        elif not waiter.cancelled():
            waiter_error = waiter.exception()

    try:
        # A physical Future publishes its outcome before the wrapper callback can copy it.
        if not task.done():
            raise AssertionError(f"Task for {label} did not settle within {timeout:g}s of cancellation") from failure
        worker_error = None if task.cancelled() else task.exception()
        if worker_error is not None and worker_error is not failure:
            if waiter_timeout is not None:
                worker_error.add_note(waiter_timeout)
            raise worker_error from failure
        if waiter_timeout is not None:
            raise AssertionError(waiter_timeout) from failure
        # The worker still wins if both failed in the same loop turn.
        if worker_error is None and waiter_error is not None and waiter_error is not failure:
            raise waiter_error from failure
        raise failure
    except BaseException as outcome:
        if interrupted is not None:
            raise interrupted from outcome
        raise


@asynccontextmanager
async def at_worker_gate(
    task: asyncio.Task[object],
    entered: asyncio.Event | threading.Event,
    release: Callable[[], None],
    *,
    label: str,
    timeout: float = RENDEZVOUS_HANG_GUARD_SECONDS,
) -> AsyncIterator[None]:
    """Wait up to timeout for entry, surface an early task outcome and always release on exit.
    The caller joins on success. On failure, cancel and drain within the same bound, chaining any distinct drain failure.
    """

    async def wait_for_entry() -> None:
        if isinstance(entered, asyncio.Event):
            await entered.wait()
        else:
            # A cancelled to_thread(event.wait) would leave a pool thread waiting.
            while not entered.is_set():
                await asyncio.sleep(0.01)

    waiter = asyncio.create_task(wait_for_entry())
    try:
        try:
            done, _ = await asyncio.wait({task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                task.result()
                pytest.fail(f"Task finished before {label}")
            assert waiter in done, f"Timed out after {timeout:g}s waiting for {label}"
            waiter.result()
            yield
        finally:
            release()
    except BaseException as failure:
        await drain_after_failure(task, failure, label=label, timeout=timeout, waiter=waiter)


async def wait_for_event_or_producer[T](
    event: asyncio.Event,
    producer: asyncio.Future[T],
    *,
    waiting_for: str,
    explain: Callable[[], Awaitable[str]] | None = None,
) -> None:
    """Return once ``event`` is set; fail with the producer's outcome if it ends first.

    ``producer`` is the task whose progress sets ``event``. If it finishes
    before setting it, its own exception is re-raised at once (or its result
    reported, with ``explain()`` appended when given) instead of a bare
    ``TimeoutError`` after the guard. The caller keeps ownership of the
    producer: it is never cancelled here.
    """
    if not event.is_set():
        waiter = asyncio.ensure_future(event.wait())
        watched: set[asyncio.Future[Any]] = {waiter, producer}
        try:
            await asyncio.wait(watched, timeout=RENDEZVOUS_HANG_GUARD_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
    if event.is_set():
        return
    if not producer.done():
        pytest.fail(
            f"{waiting_for}: not reached, and its producer did not finish, within the {RENDEZVOUS_HANG_GUARD_SECONDS:g} s hang guard"
        )
    if producer.cancelled():
        pytest.fail(f"{waiting_for}: not reached; its producer was cancelled first")
    failure = producer.exception()
    if failure is not None:
        failure.add_note(f"Raised by the producer before the test rendezvous: {waiting_for}")
        raise failure
    result = producer.result()
    outcome = f"{result.status_code} {result.text}" if isinstance(result, httpx.Response) else repr(result)
    detail = f"; {await explain()}" if explain is not None else ""
    pytest.fail(f"{waiting_for}: not reached; its producer finished first with {outcome}{detail}")
