"""Post-call provider pricing guards stay offline for every LiteLLM identity."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import litellm
import pytest
from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider as library_get_llm_provider

from elspeth.core.llm_pricing import calculate_missing_provider_cost
from tests.helpers.litellm_sign_in import SIGN_IN_PROVIDERS, install_sign_in_spy


@pytest.fixture
def sign_in_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    return install_sign_in_spy(monkeypatch)


def _catalogue_priced(provider: str) -> list[str]:
    return sorted(
        key
        for key, entry in litellm.model_cost.items()
        if key.startswith(f"{provider}/") and isinstance(entry, dict) and entry.get("input_cost_per_token")
    )


def test_the_library_names_the_sign_in_providers() -> None:
    assert {"chatgpt", "github_copilot"} <= set(SIGN_IN_PROVIDERS)
    assert any(_catalogue_priced(provider) for provider in SIGN_IN_PROVIDERS)


def test_the_sign_in_spy_catches_a_resolution(sign_in_spy: list[str]) -> None:
    with pytest.raises(AssertionError, match="sign-in provider"):
        litellm.get_llm_provider(model="chatgpt/gpt-5")
    assert sign_in_spy == ["None:chatgpt/gpt-5"]


def test_the_sign_in_spy_records_a_sign_in_it_does_not_intercept(sign_in_spy: list[str]) -> None:
    assert library_get_llm_provider is not litellm.get_llm_provider
    with pytest.raises(litellm.exceptions.BadRequestError):
        library_get_llm_provider(model="chatgpt/gpt-5")
    assert sign_in_spy == ["(device flow)"]


@pytest.mark.parametrize("sign_in", SIGN_IN_PROVIDERS)
def test_a_sign_in_pricing_model_is_never_resolved_by_runtime_cost_recovery(sign_in: str, sign_in_spy: list[str]) -> None:
    priced = _catalogue_priced(sign_in)
    model = priced[0] if priced else f"{sign_in}/gpt-5"
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert calculate_missing_provider_cost(usage, pricing_model=model) == (None, "not_available")
    assert sign_in_spy == []


def test_a_provider_queried_for_model_info_is_never_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    model = next(key for key in sorted(litellm.model_cost) if key.startswith("lemonade/"))
    lookups: list[str] = []

    def no_lookup(model: str, **_kwargs: object) -> object:
        lookups.append(model)
        raise AssertionError("model info was looked up")

    monkeypatch.setattr(litellm, "get_model_info", no_lookup)
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert calculate_missing_provider_cost(usage, pricing_model=model) == (None, "not_available")
    assert lookups == []


@pytest.mark.parametrize("value", [None, 7, b"openrouter"])
def test_a_resolved_provider_that_is_not_a_string_raises(value: object, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(litellm, "get_llm_provider", lambda model, custom_llm_provider=None, **_kw: (model, value, None, None))
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    with pytest.raises(TypeError, match="not str"):
        calculate_missing_provider_cost(usage, pricing_model="openai/gpt-4o")


_OFFLINE_GATE_CHILD = r"""
import json, socket
attempts = []
current = ["(import)"]

def denied(*args, **kwargs):
    attempts.append(current[0])
    raise OSError("offline guard")

socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
socket.getaddrinfo = denied
try:
    socket.create_connection(("192.0.2.1", 443))
except OSError:
    pass
control = list(attempts)
attempts.clear()

from elspeth.core.llm_pricing import calculate_missing_provider_cost
import litellm

def no_sign_in(*args, **kwargs):
    attempts.append(current[0] + " (sign-in)")
    raise AssertionError("a provider sign-in started")

litellm.ChatGPTConfig._get_openai_compatible_provider_info = no_sign_in
litellm.GithubCopilotConfig._get_openai_compatible_provider_info = no_sign_in

current[0] = "(sign-in control)"
try:
    litellm.get_llm_provider(model="chatgpt/gpt-5")
except litellm.exceptions.BadRequestError:
    pass
sign_in_control = list(attempts)
attempts.clear()

names = set(litellm.model_cost) | {f"{provider.value}/x" for provider in litellm.provider_list}
usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
for name in sorted(names):
    current[0] = f"runtime {name}"
    calculate_missing_provider_cost(usage, pricing_model=name)
print(json.dumps({"control": control, "sign_in_control": sign_in_control, "names": len(names), "attempts": attempts[:20], "attempt_count": len(attempts)}))
"""


def test_no_model_name_or_provider_makes_runtime_cost_recovery_open_a_connection(tmp_path: Path) -> None:
    """Every LiteLLM catalogue key and provider name keeps runtime recovery offline."""
    assert len(litellm.provider_list) >= 100, len(litellm.provider_list)
    env = {key: value for key, value in os.environ.items() if key != "LITELLM_LOCAL_MODEL_COST_MAP"}
    env["TIKTOKEN_CACHE_DIR"] = str(tmp_path)
    child = subprocess.run(
        [sys.executable, "-c", _OFFLINE_GATE_CHILD],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-4000:]
    report = json.loads(child.stdout.strip().splitlines()[-1])
    assert report["control"] == ["(import)"]
    assert report["sign_in_control"] == ["(sign-in control) (sign-in)"]
    assert report["names"] > len(litellm.provider_list)
    assert report["attempts"] == [], report["attempt_count"]
