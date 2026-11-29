"""The vector-index plugins, the embedding transform and their embedding options stay out of the web composer's reach.

All four are operator-profiled with no profile resolver, so even when an
operator allowlists them the web layer has no profile to offer and refuses to
lower authored options: their endpoint, key, store path and embedding source
come only from operator YAML.
"""

from __future__ import annotations

import pytest
from tests.unit.web.plugin_policy.test_profiles import _isolated_manager_with_llm_source, _settings

from elspeth.contracts.plugin_capabilities import WebConfigAuthority
from elspeth.plugins.sinks.azure_ai_search_index_sink import AzureAISearchIndexSink
from elspeth.plugins.sinks.local_vector_index_sink import LocalVectorIndexSink
from elspeth.plugins.transforms.embedding import EmbeddingTransform
from elspeth.plugins.transforms.rag.local_vector_search import LocalVectorSearchTransform
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginId
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig

_IndexPlugin = type[AzureAISearchIndexSink] | type[LocalVectorIndexSink] | type[LocalVectorSearchTransform] | type[EmbeddingTransform]

_PLUGINS: list[tuple[PluginId, _IndexPlugin]] = [
    (PluginId("sink", "azure_ai_search_index"), AzureAISearchIndexSink),
    (PluginId("sink", "sqlite_vec_index"), LocalVectorIndexSink),
    (PluginId("transform", "sqlite_vec_search"), LocalVectorSearchTransform),
    (PluginId("transform", "embedding"), EmbeddingTransform),
]


class _EmptyInventory:
    """A server holding no secrets at all."""

    def has_server_ref(self, name: str) -> bool:
        del name
        return False

    def has_user_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return False

    def server_generation(self, ref: str) -> str | None:
        del ref
        return None

    def user_generation(self, principal: str, ref: str) -> str | None:
        del principal, ref
        return None


@pytest.mark.parametrize(("plugin_id", "plugin_class"), _PLUGINS, ids=[plugin_id.name for plugin_id, _ in _PLUGINS])
def test_an_allowlisted_index_plugin_has_no_web_profile(plugin_id: PluginId, plugin_class: _IndexPlugin) -> None:
    assert plugin_class.web_config_authority is WebConfigAuthority.OPERATOR_PROFILED
    runtime = RuntimeWebPluginConfig.from_settings(_settings(plugin_allowlist=tuple(f"{p.kind}:{p.name}" for p, _ in _PLUGINS)))
    registry = OperatorProfileRegistry(
        policy=compile_web_plugin_policy(registry=_isolated_manager_with_llm_source(), settings=runtime),
        settings=runtime,
    )

    assert registry.profile_availability(plugin_id, principal="local:alice", inventory=_EmptyInventory()) == ()
    with pytest.raises(ValueError, match=r"^plugin_has_no_operator_profile$"):
        registry.lower_options(plugin_id, alias="any", safe_options={"embedding": {"provider": "openai_compatible"}})
