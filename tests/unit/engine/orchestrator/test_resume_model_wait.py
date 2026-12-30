"""Only a repeated model check during resume has a model wait."""

import time

import pytest

from elspeth.contracts.errors import MaxRetriesExceeded, PluginRetryableError, RuntimePreflightFailedError
from elspeth.contracts.generation import LLMClientError, ModelCheckRefused, ModelWaitNotice
from elspeth.core.service_waits import model_wait_of_run
from elspeth.engine.admission import CallerLatch
from elspeth.engine.orchestrator.resume import _repeat_checks


@pytest.mark.parametrize("recover", [True, False])
def test_repeated_model_check_is_visible_until_it_finishes(monkeypatch: pytest.MonkeyPatch, recover: bool) -> None:
    seen: list[ModelWaitNotice | None] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: seen.append(model_wait_of_run("run")))

    def check() -> None:
        if not seen:
            assert model_wait_of_run("run") is None
        if len(seen) < 300:
            cause = LLMClientError("busy", retryable=True)
            raise MaxRetriesExceeded(3, RuntimePreflightFailedError(plugin_name="llm", provider="test", cause=cause))
        if not recover:
            raise RuntimePreflightFailedError(plugin_name="llm", provider="test", cause=LLMClientError("refused"))

    if recover:
        _repeat_checks("run", check, None, None)
    else:
        with pytest.raises(RuntimePreflightFailedError, match="refused"):
            _repeat_checks("run", check, None, None)
    assert len(seen) == 300 and seen[0] is not None
    assert seen[0].kind == "startup" and seen[0].until is None
    assert all(wait == seen[0] for wait in seen)
    assert model_wait_of_run("run") is None


def test_startup_names_the_refused_step_without_a_row_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    reasons = [ModelCheckRefused("key_refused", "score", "MODEL"), ModelCheckRefused("no_credit", "rank", "SECOND")]
    pauses: list[float] = []

    def check() -> None:
        if len(pauses) < len(reasons):
            raise RuntimePreflightFailedError(plugin_name="llm", provider="test", cause=reasons[len(pauses)])

    def pause(seconds: float) -> None:
        cause = reasons[len(pauses)]
        wait = model_wait_of_run("run")
        assert wait is not None
        assert (wait.kind, wait.step, wait.key_entry, wait.until) == (cause.refusal, cause.step, cause.key_entry, None)
        pauses.append(seconds)

    monkeypatch.setattr(time, "sleep", pause)
    _repeat_checks("run", check, None, None)
    assert pauses == [5, 10] and model_wait_of_run("run") is None


def test_repeated_check_stops_on_lease_loss_during_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    lost = MaxRetriesExceeded(1, LLMClientError("lost authority", retryable=True))

    def lease() -> None:
        if pauses:
            raise lost

    def check() -> None:
        assert not pauses
        raise MaxRetriesExceeded(1, LLMClientError("busy", retryable=True))

    with pytest.raises(MaxRetriesExceeded) as caught:
        _repeat_checks("run", check, None, CallerLatch(lease))
    assert caught.value is lost and pauses == [5]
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
