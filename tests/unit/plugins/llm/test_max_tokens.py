"""Every authored token limit must survive canonical request encoding."""

from collections.abc import Callable
from decimal import Decimal

import pytest

from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sources.llm.config import LLMSourceConfig
from elspeth.plugins.transforms.llm.base import LLMConfig


@pytest.mark.parametrize("setting", ["source", "single", "query"])
@pytest.mark.parametrize("spell", [int, str, float, Decimal])
def test_max_tokens_uses_the_canonical_integer_range(setting: str, spell: Callable[[int], object]) -> None:
    def configured(value: object) -> int | None:
        common = {"provider": "azure", "schema": {"mode": "observed"}}
        if setting == "source":
            return LLMSourceConfig.from_dict(
                {**common, "prompt_template": "Summarise", "on_validation_failure": "discard", "max_tokens": value}
            ).max_tokens
        transform = {**common, "prompt_template": "{{ row.text }}", "required_input_fields": ["text"]}
        if setting == "single":
            return LLMConfig.from_dict({**transform, "max_tokens": value}).max_tokens
        query = {"name": "summary", "input_fields": {"text": "text"}, "max_tokens": value}
        return LLMConfig.from_dict({**transform, "queries": [query]}).resolved_queries()[0].max_tokens

    assert configured(spell(2**53 - 1)) == 2**53 - 1
    with pytest.raises(PluginConfigError, match=r"max_tokens[^\n]*9007199254740991"):
        configured(spell(2**53))
