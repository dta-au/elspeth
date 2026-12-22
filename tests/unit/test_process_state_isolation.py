"""The root conftest keeps process-wide state from one test out of the next."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from elspeth.plugins.infrastructure import runtime_factory
from elspeth.plugins.llm import model_catalog


def test_a_patched_plugin_factory_is_never_bound_into_the_cli_helpers() -> None:
    """The CLI imports its helpers lazily, so the first import can happen under a patch."""
    with patch.object(runtime_factory, "instantiate_plugins_from_config"):
        from elspeth import cli_helpers

    assert cli_helpers.instantiate_plugins_from_config is runtime_factory.instantiate_plugins_from_config


async def _one_model(url: str) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": "vendor/only-model"}]}, request=httpx.Request("GET", url))


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["first", "second"])
async def test_a_primed_model_catalog_ends_with_its_test(position: str) -> None:
    """Each run starts on the bundled catalog although the previous one primed its own."""
    _, source = model_catalog.read_openrouter_catalog_snapshot_id()
    assert source == "bundled", position
    assert await model_catalog.prime_openrouter_catalog_from_live(http_get=_one_model)
    _, primed_source = model_catalog.read_openrouter_catalog_snapshot_id()
    assert primed_source == "live"
