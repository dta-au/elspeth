"""Ordinary tests start with old objects frozen and new cycles collectible."""

import gc
import weakref
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from tests.conftest import pytest_runtest_protocol, pytest_runtest_teardown
from tests.helpers.app_session_engines import APP_SESSION_ENGINES


def test_ordinary_heap_is_frozen_but_new_cycles_are_collectible() -> None:
    assert gc.get_freeze_count() > 0
    target: set[int] = set()
    reference = weakref.ref(target)
    cycle: list[object] = [target]
    cycle.append(cycle)
    del target, cycle
    gc.collect()
    assert reference() is None


def test_heap_is_refreshed_every_256_tests_and_thawed_for_a_separate_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    for name in ("unfreeze", "collect", "freeze"):
        monkeypatch.setattr(gc, name, lambda name=name: calls.append(name))
    marks: list[pytest.Mark] = []
    item = SimpleNamespace(session=SimpleNamespace(stash=pytest.Stash()), iter_markers=lambda: marks)
    for _ in range(257):
        pytest_runtest_protocol(item)
    assert calls == ["unfreeze", "collect", "freeze"] * 2
    marks.append(pytest.mark.testcontainer.mark)
    pytest_runtest_protocol(item)
    pytest_runtest_protocol(item)
    assert calls[6:] == ["unfreeze"]


class TestFinishedTestsAreReleased:
    def test_an_item_lets_go_of_its_instance_and_the_open_session_engines(self, request: pytest.FixtureRequest) -> None:
        item = request.node
        assert item.instance is self
        engine = create_engine("sqlite://")
        APP_SESSION_ENGINES.append(engine)
        teardown = pytest_runtest_teardown(item, None)
        next(teardown)
        assert item.instance is self
        with pytest.raises(StopIteration):
            next(teardown)
        assert not {"_instance", "_obj"} & item.__dict__.keys()
        assert APP_SESSION_ENGINES == []
