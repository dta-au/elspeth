"""Shared Web fixtures own their engines from creation through teardown."""

import pytest
from sqlalchemy import Engine, event

from tests.unit.web import conftest


@pytest.mark.parametrize("fixture_name", ["engine", "test_client", "closed_local_app"])
@pytest.mark.parametrize("fail_setup", [False, True])
def test_fixture_disposes_its_engine(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, fixture_name: str, fail_setup: bool
) -> None:
    created: list[Engine] = []
    disposed: list[Engine] = []
    initialize = conftest.initialize_session_schema

    def observe(engine: Engine) -> None:
        created.append(engine)
        event.listen(engine, "engine_disposed", disposed.append)
        if fail_setup:
            raise RuntimeError("deliberate schema setup failure")
        initialize(engine)

    def check_disposal() -> None:
        assert disposed == created

    monkeypatch.setattr(conftest, "initialize_session_schema", observe)
    # Finalizers run last-in-first-out, so register the check before the fixture.
    request.addfinalizer(check_disposal)
    if fail_setup:
        with pytest.raises(RuntimeError, match="deliberate schema setup failure"):
            request.getfixturevalue(fixture_name)
    else:
        request.getfixturevalue(fixture_name)
    assert len(created) == 1
    assert not disposed
