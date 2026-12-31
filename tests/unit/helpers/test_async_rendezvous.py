"""A worker gate releases every hold and drains its producer on failure."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Never

import pytest
from tests.helpers.async_rendezvous import RENDEZVOUS_HANG_GUARD_SECONDS, at_worker_gate, drain_after_failure

pytestmark = pytest.mark.asyncio


async def test_gate_releases_once_and_leaves_the_join_to_the_caller() -> None:
    entered = asyncio.Event()
    released = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    def release() -> None:
        nonlocal calls
        calls += 1
        released.set()

    async def worker() -> str:
        entered.set()
        await released.wait()
        await finish.wait()
        return "finished"

    task = asyncio.create_task(worker())
    try:
        async with asyncio.timeout(RENDEZVOUS_HANG_GUARD_SECONDS):
            async with at_worker_gate(task, entered, release, label="worker entry"):
                assert entered.is_set() and not released.is_set()
        assert calls == 1
        assert not task.done(), "the caller owns the join"
    finally:
        finish.set()
    assert await asyncio.wait_for(task, timeout=RENDEZVOUS_HANG_GUARD_SECONDS) == "finished"


async def test_missing_entry_releases_and_drains_the_cancelled_task() -> None:
    entered = asyncio.Event()
    released = threading.Event()
    existing = asyncio.all_tasks()
    task = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(AssertionError, match=r"0\.2s.*worker entry"):
        async with at_worker_gate(task, entered, released.set, label="worker entry", timeout=0.2):
            pytest.fail("the gate never opened")
    assert released.is_set()
    assert task.done() and task.cancelled()
    assert not asyncio.all_tasks() - existing, "the gate left its entry waiter running"


@pytest.mark.parametrize("waiter_fails", [False, True], ids=["pending", "simultaneous"])
async def test_worker_failure_before_entry_propagates_unchanged(waiter_fails: bool) -> None:
    released = threading.Event()
    failure = RuntimeError("worker failed")

    class FailedEntry(asyncio.Event):
        async def wait(self) -> Never:
            raise ValueError("simultaneous waiter failure")

    async def worker() -> None:
        raise failure

    entered = FailedEntry() if waiter_fails else asyncio.Event()
    task = asyncio.create_task(worker())
    with pytest.raises(RuntimeError) as caught:
        async with at_worker_gate(task, entered, released.set, label="worker entry"):
            pytest.fail("the worker failed before entry")
    assert caught.value is failure
    assert caught.value.__cause__ is None
    assert released.is_set()


async def test_normal_return_before_entry_fails_the_test() -> None:
    released = threading.Event()
    task = asyncio.create_task(asyncio.sleep(0))
    with pytest.raises(pytest.fail.Exception, match="finished before worker entry"):
        async with at_worker_gate(task, asyncio.Event(), released.set, label="worker entry"):
            pytest.fail("the worker returned before entry")
    assert released.is_set()


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_unsuccessful_entry_waiter_never_admits_the_body(error_type: type[BaseException]) -> None:
    class FailedEntry(asyncio.Event):
        async def wait(self) -> Never:
            raise error_type("entry failed")

    released = asyncio.Event()
    admitted = False
    task = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(error_type, match="entry failed"):
        async with at_worker_gate(task, FailedEntry(), released.set, label="worker entry"):
            admitted = True
    assert not admitted
    assert released.is_set()
    assert task.cancelled()


async def test_caller_cancellation_during_waiter_cleanup_keeps_both_cancellations() -> None:
    waiting = asyncio.Event()
    worker = asyncio.create_task(asyncio.Event().wait())
    worker_cancelling = asyncio.Event()

    class PendingEntry(asyncio.Event):
        async def wait(self) -> Never:
            waiting.set()
            try:
                await super().wait()
            except asyncio.CancelledError:
                if worker.cancelling():
                    worker_cancelling.set()
                raise
            pytest.fail("entry was never signalled")

    def release() -> None:
        asyncio.get_running_loop().call_soon(owner.cancel, "during waiter cleanup")

    async def caller() -> None:
        async with at_worker_gate(worker, PendingEntry(), release, label="worker entry"):
            pytest.fail("the gate never opened")

    owner = asyncio.create_task(caller())
    await asyncio.wait_for(waiting.wait(), timeout=RENDEZVOUS_HANG_GUARD_SECONDS)
    owner.cancel("before entry")
    with pytest.raises(asyncio.CancelledError, match="during waiter cleanup") as caught:
        await owner
    assert worker_cancelling.is_set() and worker.cancelled()
    original = caught.value.__cause__ or caught.value.__context__
    assert isinstance(original, asyncio.CancelledError) and original.args == ("before entry",)


async def test_body_failure_releases_and_drains_before_propagating() -> None:
    entered = threading.Event()
    released = threading.Event()
    failure = ValueError("body failed")

    async def worker() -> None:
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(worker())
    with pytest.raises(ValueError) as caught:
        async with at_worker_gate(task, entered, released.set, label="worker entry"):
            raise failure
    assert caught.value is failure
    assert released.is_set()
    assert task.done() and task.cancelled()


async def test_drain_failure_chains_the_body_failure() -> None:
    entered = asyncio.Event()
    released = threading.Event()
    failure = ValueError("body failed")
    cleanup = RuntimeError("cleanup failed")

    async def worker() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert released.is_set()
            raise cleanup

    task = asyncio.create_task(worker())
    with pytest.raises(RuntimeError) as caught:
        async with at_worker_gate(task, entered, released.set, label="worker entry"):
            raise failure
    assert caught.value is cleanup
    assert cleanup.__cause__ is failure


async def test_drain_reraises_original_after_cancelling_worker() -> None:
    failure = ValueError("original")
    task = asyncio.create_task(asyncio.Event().wait())
    with pytest.raises(ValueError) as caught:
        await drain_after_failure(task, failure, label="worker")
    assert task.cancelled()
    assert caught.value is failure


async def test_drain_raises_distinct_worker_error_from_original() -> None:
    failure = ValueError("original")
    cleanup = RuntimeError("worker failed")
    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise cleanup

    task = asyncio.create_task(worker())
    await asyncio.wait_for(started.wait(), timeout=RENDEZVOUS_HANG_GUARD_SECONDS)
    with pytest.raises(RuntimeError) as caught:
        await drain_after_failure(task, failure, label="worker")
    assert caught.value is cleanup
    assert cleanup.__cause__ is failure


async def test_drain_uses_physical_error_while_wrapper_delivery_is_held() -> None:
    entered = threading.Event()
    finish = threading.Event()
    published = threading.Event()
    deliver = threading.Event()
    failure = ValueError("setup failed")
    cleanup = RuntimeError("thread failed")

    def worker() -> None:
        entered.set()
        assert finish.wait(RENDEZVOUS_HANG_GUARD_SECONDS)
        raise cleanup

    def hold_delivery(_: Future[None]) -> None:
        # The pool publishes the outcome before invoking callbacks in registration order.
        published.set()
        deliver.wait(RENDEZVOUS_HANG_GUARD_SECONDS)

    with ThreadPoolExecutor(max_workers=1) as pool:
        physical = pool.submit(worker)
        assert entered.wait(RENDEZVOUS_HANG_GUARD_SECONDS)
        physical.add_done_callback(hold_delivery)
        owner: asyncio.Task[Never] = asyncio.create_task(drain_after_failure(physical, failure, label="thread", timeout=0.2))
        try:
            await asyncio.sleep(0)  # Let the drain register its wrapper before the worker exits.
            finish.set()
            # Keep this loop turn until publication so the deadline cannot race the thread.
            assert published.wait(RENDEZVOUS_HANG_GUARD_SECONDS)
            done, _ = await asyncio.wait({owner}, timeout=10)
            assert owner in done, "drain waited indefinitely for wrapper delivery"
            with pytest.raises(RuntimeError) as caught:
                owner.result()
            assert caught.value is cleanup
            assert cleanup.__cause__ is failure
        finally:
            finish.set()
            deliver.set()
            await asyncio.gather(owner, return_exceptions=True)


async def test_drain_notes_pending_waiter_on_distinct_worker_error() -> None:
    failure = ValueError("setup failed")
    cleanup = RuntimeError("worker failed")
    worker: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    worker.set_exception(cleanup)
    waiter = asyncio.create_task(asyncio.sleep(0))
    try:
        # No loop turn for the waiter to process cancellation before the deadline.
        with pytest.raises(RuntimeError) as caught:
            await drain_after_failure(worker, failure, waiter=waiter, label="entry", timeout=0)
        assert caught.value is cleanup
        assert cleanup.__cause__ is failure
        assert "Waiter for entry did not settle within 0s of cancellation" in cleanup.__notes__
    finally:
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("through_gate", [False, True], ids=["direct", "gate"])
async def test_drain_stops_when_worker_ignores_cancellation(through_gate: bool) -> None:
    entered = asyncio.Event()
    released = threading.Event()
    cancelled = asyncio.Event()
    finish = asyncio.Event()
    failure = ValueError("body failed")

    async def worker() -> None:
        entered.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()

    task = asyncio.create_task(worker())

    async def caller() -> None:
        await asyncio.wait_for(entered.wait(), timeout=RENDEZVOUS_HANG_GUARD_SECONDS)
        if through_gate:
            async with at_worker_gate(task, entered, released.set, label="worker entry", timeout=0.2):
                raise failure
        else:
            await drain_after_failure(task, failure, label="worker entry", timeout=0.2)

    owner = asyncio.create_task(caller())
    try:
        # Cancelling the caller would only make the drain retry its wait.
        done, _ = await asyncio.wait({owner}, timeout=10)
        assert owner in done, "drain exceeded the independent 10s guard"
        with pytest.raises(AssertionError) as caught:
            owner.result()
        assert cancelled.is_set()
        assert "did not settle" in str(caught.value)
        assert caught.value.__cause__ is failure
        assert not task.done()
        if through_gate:
            assert released.is_set()
    finally:
        finish.set()
        await asyncio.gather(owner, task, return_exceptions=True)
    task.result()


async def test_caller_cancellation_during_drain_waits_for_worker_and_keeps_failure() -> None:
    entered = asyncio.Event()
    released = asyncio.Event()
    cancelled = asyncio.Event()
    finish = asyncio.Event()
    failure = ValueError("body failed")

    async def worker() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await finish.wait()

    task = asyncio.create_task(worker())

    async def caller() -> None:
        async with at_worker_gate(task, entered, released.set, label="worker entry"):
            raise failure

    owner = asyncio.create_task(caller())
    try:
        await asyncio.wait_for(cancelled.wait(), timeout=RENDEZVOUS_HANG_GUARD_SECONDS)
        assert released.is_set()
        for _ in range(2):
            owner.cancel("during drain")
            await asyncio.sleep(0)
            assert not owner.done() and not task.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError, match="during drain") as caught:
            await owner
        assert task.done() and not task.cancelled()
        assert caught.value.__cause__ is failure or caught.value.__context__ is failure
    finally:
        finish.set()
        await asyncio.gather(owner, task, return_exceptions=True)
