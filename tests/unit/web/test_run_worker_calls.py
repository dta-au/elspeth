"""A run's calls for a shared worker while the server is stopping.

A stopping server gives its shared workers no more work. A run that is being
stopped in order still has facts to write then, so a call can carry a mark that
says it passes; the default is that it does not.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from elspeth.web import async_workers
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.required_executor import RequiredGenerationUnavailable


@pytest.mark.asyncio
async def test_a_stopping_server_gives_an_unmarked_call_no_worker() -> None:
    """Control: this holds before and after the mark exists."""
    assert await run_sync_in_worker(lambda: "served") == "served"
    async_workers._INSTANCE_DRAINING.set()
    with pytest.raises(RequiredGenerationUnavailable):
        await run_sync_in_worker(lambda: "served")
    assert async_workers.outstanding_admissions() == 0


@pytest.mark.asyncio
async def test_a_marked_call_that_passes_gets_a_worker_while_the_server_stops() -> None:
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    async_workers._INSTANCE_DRAINING.set()
    with run_worker_call(RunWorkerCall(passes_the_drain=True)):
        assert await run_sync_in_worker(lambda: "served") == "served"
    assert async_workers.outstanding_admissions() == 0


@pytest.mark.asyncio
async def test_a_mark_does_not_pass_unless_it_says_so() -> None:
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    assert RunWorkerCall().passes_the_drain is False
    async_workers._INSTANCE_DRAINING.set()
    with run_worker_call(RunWorkerCall()), pytest.raises(RequiredGenerationUnavailable):
        await run_sync_in_worker(lambda: "served")
    assert async_workers.outstanding_admissions() == 0


@pytest.mark.asyncio
async def test_the_mark_ends_with_its_call() -> None:
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    async_workers._INSTANCE_DRAINING.set()
    with run_worker_call(RunWorkerCall(passes_the_drain=True)):
        assert await run_sync_in_worker(lambda: "served") == "served"
    with pytest.raises(RequiredGenerationUnavailable):
        await run_sync_in_worker(lambda: "served")


@pytest.mark.asyncio
async def test_the_mark_belongs_to_its_own_call_only() -> None:
    """Another task that started outside the mark stays refused while a marked call is open."""
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    marked_is_open = asyncio.Event()
    other_has_asked = asyncio.Event()

    async def other() -> str:
        await marked_is_open.wait()
        try:
            return await run_sync_in_worker(lambda: "served")
        finally:
            other_has_asked.set()

    unmarked = asyncio.create_task(other())
    await asyncio.sleep(0)
    async_workers._INSTANCE_DRAINING.set()
    with run_worker_call(RunWorkerCall(passes_the_drain=True)):
        marked_is_open.set()
        await other_has_asked.wait()
        assert await run_sync_in_worker(lambda: "served") == "served"
    with pytest.raises(RequiredGenerationUnavailable):
        await unmarked


@pytest.mark.asyncio
async def test_a_task_started_inside_the_mark_passes_with_it() -> None:
    """A call's own child task (a shielded write, for one) is part of that call."""
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    async_workers._INSTANCE_DRAINING.set()
    with run_worker_call(RunWorkerCall(passes_the_drain=True)):
        child = asyncio.create_task(run_sync_in_worker(lambda: "served"))
    assert await child == "served"


@pytest.mark.asyncio
async def test_the_mark_does_not_pass_a_worker_generation_that_is_out_of_use() -> None:
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    async_workers._GENERATION_UNAVAILABLE.set()
    with run_worker_call(RunWorkerCall(passes_the_drain=True)), pytest.raises(RequiredGenerationUnavailable):
        await run_sync_in_worker(lambda: "served")
    assert async_workers.outstanding_admissions() == 0


@pytest.mark.asyncio
async def test_only_the_exact_mark_is_taken() -> None:
    from elspeth.web.async_workers import RunWorkerCall, run_worker_call

    class Lookalike:
        passes_the_drain = True

    class Heir(RunWorkerCall):
        pass

    async_workers._INSTANCE_DRAINING.set()
    not_the_mark: Any
    for not_the_mark in (Lookalike(), Heir(passes_the_drain=True), None):
        with pytest.raises(TypeError), run_worker_call(not_the_mark):
            pytest.fail("something else was taken for the mark")
    with pytest.raises(RequiredGenerationUnavailable):
        await run_sync_in_worker(lambda: "served")


# ---- a run's wait for a free worker --------------------------------------------------------------


@asynccontextmanager
async def _a_full_worker_pool() -> AsyncIterator[threading.Event]:
    """Every place of the shared pool is taken until the event that is yielded is set."""
    free = threading.Event()
    held = [asyncio.create_task(run_sync_in_worker(free.wait, 60)) for _ in range(async_workers.ADMISSION_CAPACITY)]
    try:
        async with asyncio.timeout(10):
            while async_workers.outstanding_admissions() < async_workers.ADMISSION_CAPACITY:
                await asyncio.sleep(0.01)
        yield free
    finally:
        free.set()
        await asyncio.gather(*held, return_exceptions=True)


async def _refused_after(call: Any) -> tuple[BaseException, float]:
    """Ask for a worker inside ``call`` (or unmarked, for ``None``); return the refusal and how long it took."""
    asked_at = time.monotonic()
    try:
        if call is None:
            await run_sync_in_worker(lambda: "served")
        else:
            from elspeth.web.async_workers import run_worker_call

            with run_worker_call(call):
                await run_sync_in_worker(lambda: "served")
    except BaseException as refusal:
        return refusal, time.monotonic() - asked_at
    pytest.fail("the call was served by a full pool")


@pytest.mark.asyncio
async def test_a_full_pool_refuses_an_unmarked_call_after_the_ordinary_wait() -> None:
    """Control: a user's request keeps its second and its refusal."""
    async with _a_full_worker_pool():
        refusal, took = await _refused_after(None)
    assert type(refusal) is async_workers.AsyncWorkerAdmissionTimeoutError
    assert 0.9 <= took < 2.0


@pytest.mark.asyncio
async def test_a_mark_without_a_wait_of_its_own_is_refused_after_the_ordinary_wait() -> None:
    from elspeth.web.async_workers import RunWorkerCall

    async with _a_full_worker_pool():
        refusal, took = await _refused_after(RunWorkerCall())
    assert type(refusal) is async_workers.AsyncWorkerAdmissionTimeoutError
    assert 0.9 <= took < 2.0


@pytest.mark.asyncio
async def test_a_runs_call_waits_for_a_worker_while_its_lease_holds() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall, run_worker_call

    wait = RunPlaceWait(lease_holds=lambda: True)
    async with _a_full_worker_pool() as free:
        with run_worker_call(RunWorkerCall(place_wait=wait)):
            asking = asyncio.create_task(run_sync_in_worker(lambda: "served"))
        await asyncio.sleep(2.5)
        assert not asking.done(), f"a run's call was refused while its lease held: {asking.exception()!r}"
        free.set()
        assert await asking == "served"
    # The time spent waiting for a worker is counted, for whoever bounds the call by a time of its own.
    assert 2.4 <= wait.waited_seconds < 4.0


@pytest.mark.asyncio
async def test_the_time_a_runs_call_waits_for_a_worker_is_counted_while_it_still_waits() -> None:
    """Whoever bounds the call by a time of its own reads the count during the wait, from another thread."""
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall, run_worker_call

    wait = RunPlaceWait(lease_holds=lambda: True)
    assert wait.waited_seconds == 0.0
    async with _a_full_worker_pool() as free:
        with run_worker_call(RunWorkerCall(place_wait=wait)):
            asking = asyncio.create_task(run_sync_in_worker(lambda: "served"))
        await asyncio.sleep(1.5)
        assert not asking.done()
        during = await asyncio.to_thread(lambda: wait.waited_seconds)
        await asyncio.sleep(0.5)
        later = await asyncio.to_thread(lambda: wait.waited_seconds)
        free.set()
        assert await asking == "served"
    assert 1.4 <= during < 2.5
    assert during + 0.4 <= later < during + 1.5
    ended = wait.waited_seconds
    assert later <= ended < later + 1.0
    # A wait that has ended adds nothing more.
    await asyncio.sleep(0.3)
    assert wait.waited_seconds == ended


@pytest.mark.asyncio
async def test_two_calls_of_one_run_that_wait_at_once_count_their_time_once() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall, run_worker_call

    wait = RunPlaceWait(lease_holds=lambda: True)
    async with _a_full_worker_pool() as free:
        began = time.monotonic()
        with run_worker_call(RunWorkerCall(place_wait=wait)):
            asking = [asyncio.create_task(run_sync_in_worker(lambda: "served")) for _ in range(2)]
        await asyncio.sleep(1.5)
        during, clock = wait.waited_seconds, time.monotonic() - began
        free.set()
        assert await asyncio.gather(*asking) == ["served", "served"]
    assert 1.4 <= during <= clock
    assert wait.waited_seconds <= time.monotonic() - began


@pytest.mark.asyncio
async def test_the_count_of_a_runs_wait_is_read_and_never_set_by_its_reader() -> None:
    from elspeth.web.async_workers import RunPlaceWait

    wait = RunPlaceWait(lease_holds=lambda: True)
    reader: Any = wait
    with pytest.raises(AttributeError):
        reader.waited_seconds = 0.0


@pytest.mark.asyncio
async def test_a_runs_wait_for_a_worker_ends_when_its_lease_no_longer_holds() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall

    began = time.monotonic()
    wait = RunPlaceWait(lease_holds=lambda: time.monotonic() - began < 2.0)
    async with _a_full_worker_pool():
        refusal, took = await _refused_after(RunWorkerCall(place_wait=wait))
    assert type(refusal) is async_workers.AsyncWorkerAdmissionTimeoutError
    assert 1.9 <= took < 3.0
    assert 1.9 <= wait.waited_seconds < 3.0


@pytest.mark.asyncio
async def test_a_runs_call_whose_lease_does_not_hold_still_waits_the_ordinary_time() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall

    async with _a_full_worker_pool():
        refusal, took = await _refused_after(RunWorkerCall(place_wait=RunPlaceWait(lease_holds=lambda: False)))
    assert type(refusal) is async_workers.AsyncWorkerAdmissionTimeoutError
    assert 0.9 <= took < 2.0


@pytest.mark.asyncio
async def test_a_stop_ends_a_runs_wait_for_a_worker_at_once() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall

    waiting = asyncio.Event()

    def lease_holds() -> bool:
        waiting.set()
        return True

    async with _a_full_worker_pool():
        asking = asyncio.create_task(_refused_after(RunWorkerCall(place_wait=RunPlaceWait(lease_holds=lease_holds))))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=60)
            assert not asking.done()
            async_workers._INSTANCE_DRAINING.set()
            stopped_at = time.monotonic()
            refusal, _took = await asyncio.wait_for(asking, timeout=5)
            assert time.monotonic() - stopped_at < 5
        finally:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)
    assert type(refusal) is RequiredGenerationUnavailable


@pytest.mark.asyncio
async def test_a_runs_call_that_passes_the_drain_waits_one_ordinary_time_more_after_a_stop() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall

    async with _a_full_worker_pool():
        mark = RunWorkerCall(passes_the_drain=True, place_wait=RunPlaceWait(lease_holds=lambda: True))
        asking = asyncio.create_task(_refused_after(mark))
        await asyncio.sleep(1.5)
        assert not asking.done()
        async_workers._INSTANCE_DRAINING.set()
        stopped_at = time.monotonic()
        refusal, _took = await asking
        assert 0.9 <= time.monotonic() - stopped_at < 2.0
    assert type(refusal) is async_workers.AsyncWorkerAdmissionTimeoutError


@pytest.mark.asyncio
async def test_only_exact_values_make_a_runs_wait() -> None:
    from elspeth.web.async_workers import RunPlaceWait, RunWorkerCall

    class Lookalike:
        lease_holds = staticmethod(lambda: True)
        waited_seconds = 0.0

    wrong_waits: list[Any] = [Lookalike(), True, lambda: True]
    for wrong in wrong_waits:
        with pytest.raises(TypeError):
            RunWorkerCall(place_wait=wrong)
    not_a_bool: Any = 1
    with pytest.raises(TypeError):
        RunWorkerCall(passes_the_drain=not_a_bool)
    with pytest.raises(TypeError):
        RunPlaceWait(lease_holds=not_a_bool)
