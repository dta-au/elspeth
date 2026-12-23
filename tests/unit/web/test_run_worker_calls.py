"""A run's calls for a shared worker while the server is stopping.

A stopping server gives its shared workers no more work. A run that is being
stopped in order still has facts to write then, so a call can carry a mark that
says it passes; the default is that it does not.
"""

from __future__ import annotations

import asyncio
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
