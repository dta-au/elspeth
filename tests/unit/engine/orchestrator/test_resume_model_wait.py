"""Only a repeated model check during resume has a model wait."""

import time

import pytest

from elspeth.contracts.errors import MaxRetriesExceeded, PluginRetryableError, RuntimePreflightFailedError
from elspeth.contracts.generation import LLMClientError, ModelWaitNotice
from elspeth.core.service_waits import model_wait_of_run
from elspeth.engine.orchestrator.resume import _repeat_checks


@pytest.mark.parametrize("recover", [True, False])
def test_repeated_model_check_is_visible_until_it_finishes(monkeypatch: pytest.MonkeyPatch, recover: bool) -> None:
    seen: list[ModelWaitNotice | None] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: seen.append(model_wait_of_run("run")))

    def check() -> None:
        if not seen:
            assert model_wait_of_run("run") is None
        if len(seen) < 2 or not recover:
            cause = LLMClientError("busy", retryable=True)
            raise MaxRetriesExceeded(3, RuntimePreflightFailedError(plugin_name="llm", provider="test", cause=cause))

    if recover:
        _repeat_checks("run", check, None, None)
    else:
        with pytest.raises(MaxRetriesExceeded):
            _repeat_checks("run", check, None, None)
    assert len(seen) >= 2 and seen[0] is not None
    assert seen[0].kind == "startup" and seen[0].until is None
    assert all(wait == seen[0] for wait in seen)
    assert model_wait_of_run("run") is None


def test_a_different_service_check_is_not_a_model_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ModelWaitNotice | None] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: seen.append(model_wait_of_run("run")))

    def check() -> None:
        if not seen:
            cause = PluginRetryableError("busy", retryable=True)
            raise MaxRetriesExceeded(3, RuntimePreflightFailedError(plugin_name="azure_ai_search", provider="test", cause=cause))

    _repeat_checks("run", check, None, None)
    assert seen == [None]
