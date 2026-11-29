"""A spy that fails a test, instead of hanging it, when LiteLLM would start a provider sign-in.

For the providers LiteLLM lists in ``PROVIDERS_THAT_AUTHENTICATE_ON_PROVIDER_INFO``,
its provider resolver runs an interactive device-code login, which waits for a
person. ELSPETH never resolves such a model name for a cost or capability
question. The spy replaces ``litellm.get_llm_provider``: an ordinary pair goes
to the real resolver, and a sign-in pair is recorded and refused. LiteLLM's own
code also calls the resolver through ``litellm.utils``, which the spy does not
replace, so the two device-flow methods are patched too: a sign-in that starts
by any path is recorded and refused, and can never wait on a login. LiteLLM
turns errors raised inside its resolver into ``BadRequestError``, and some
callers catch every exception, so a test must assert that the returned list is
empty, not only that nothing raised.
"""

from __future__ import annotations

from typing import Any

import litellm
import pytest
from litellm.constants import PROVIDERS_THAT_AUTHENTICATE_ON_PROVIDER_INFO
from litellm.litellm_core_utils.get_llm_provider_logic import declared_authenticating_provider

SIGN_IN_PROVIDERS = tuple(sorted(PROVIDERS_THAT_AUTHENTICATE_ON_PROVIDER_INFO))


def install_sign_in_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Install the spy; return the list of sign-in pairs that reached the resolver."""
    reached: list[str] = []
    real = litellm.get_llm_provider

    def spy(model: str, custom_llm_provider: str | None = None, **kwargs: Any) -> tuple[str, str, str | None, str | None]:
        if declared_authenticating_provider(model, custom_llm_provider) is not None:
            reached.append(f"{custom_llm_provider}:{model}")
            raise AssertionError(f"get_llm_provider reached for a sign-in provider: {custom_llm_provider}:{model}")
        return real(model=model, custom_llm_provider=custom_llm_provider, **kwargs)

    def no_sign_in(*_args: object, **_kwargs: object) -> object:
        reached.append("(device flow)")
        raise AssertionError("a provider sign-in started")

    monkeypatch.setattr(litellm, "get_llm_provider", spy)
    monkeypatch.setattr(litellm.ChatGPTConfig, "_get_openai_compatible_provider_info", no_sign_in)
    monkeypatch.setattr(litellm.GithubCopilotConfig, "_get_openai_compatible_provider_info", no_sign_in)
    return reached
