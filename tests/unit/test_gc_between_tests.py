"""Ordinary tests start with old objects frozen and new cycles collectible."""

import gc
import os
import weakref


def test_ordinary_heap_is_frozen_but_new_cycles_are_collectible() -> None:
    assert (gc.get_freeze_count() > 0) == (os.environ.get("ELSPETH_TEST_DISABLE_PERIODIC_GC") != "1")
    target: set[int] = set()
    reference = weakref.ref(target)
    cycle: list[object] = [target]
    cycle.append(cycle)
    del target, cycle
    gc.collect()
    assert reference() is None
