"""The options that hold one web address: how the record and the identity of a step read them."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from elspeth.contracts.enums import NodeType
from elspeth.contracts.security import SecretFingerprintError
from elspeth.core.canonical import compute_full_topology_hash
from elspeth.core.config import (
    _WEB_ADDRESS_OPTIONS,
    _fingerprint_config_for_audit,
    node_identity_config,
    sanitize_node_config_for_audit,
    sink_effect_target_config,
)
from elspeth.plugins.infrastructure.manager import PluginManager
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import PassTransform

_ADDRESS = "https://records.example.org/people?group=staff"
_CLEANED = pytest.mark.parametrize(("plugin", "option"), sorted(_WEB_ADDRESS_OPTIONS.items()))
# These refuse a credential in the address, or like the database URL have a cleaner of their own.
_OTHERS = {
    "aws_s3.endpoint_url",
    "azure_ai_search.endpoint",
    "azure_blob.account_url",
    "azure_content_safety.endpoint",
    "azure_content_understanding.endpoint",
    "azure_document_intelligence.endpoint",
    "azure_prompt_shield.endpoint",
    "database.url",
    "llm.base_url",
    "power_automate.allowed_origin",
    "power_automate.trigger_url",
    "web_scrape.auth.origin",
}


def _function_key() -> str:
    value = ("aB3-" * 13) + "xy"
    assert len(value) == 54
    return value + "=="


def _step_id_and_topology(plugin: str, address: str) -> tuple[str, str]:
    transform = PassTransform(name=plugin)
    transform.config = {**transform.config, "url": address}
    _source, _transforms, _sinks, graph = build_linear_pipeline([{"value": 1}], transforms=[transform])
    step_id = next(str(node.node_id) for node in graph.get_nodes() if node.node_type is NodeType.TRANSFORM)
    return step_id, compute_full_topology_hash(graph)


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "one-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)


def _options(schema: Mapping[str, Any], definitions: Mapping[str, Any], path: str = "", inside: tuple[str, ...] = ()) -> Iterator[str]:
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        if name not in inside:
            yield from _options(definitions[name], definitions, path, (*inside, name))
    for part in (part for kind in ("anyOf", "oneOf", "allOf") if kind in schema for part in schema[kind]):
        yield from _options(part, definitions, path, inside)
    if "items" in schema:
        yield from _options(schema["items"], definitions, path, inside)
    for name, value in (schema["properties"] if "properties" in schema else {}).items():
        yield f"{path}{name}"
        yield from _options(value, definitions, f"{path}{name}.", inside)


def test_every_address_option_is_cleaned_or_known_to_refuse_a_credential() -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    found = set()
    for plugin in (*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks()):
        schema = plugin.get_config_schema()
        definitions = schema["$defs"] if "$defs" in schema else {}
        found |= {
            f"{plugin.name}.{option}"
            for option in _options(schema, definitions)
            if re.search(r"(^|[._])(url|uri|endpoint|origin)$", option) and not option.endswith((".resolve_url", "field_url"))
        }
    assert found == _OTHERS | {f"{plugin}.{option}" for plugin, option in _WEB_ADDRESS_OPTIONS.items()}


@_CLEANED
@pytest.mark.parametrize("nested", [False, True], ids=["step", "aggregation"])
def test_the_record_and_the_identity_hold_no_credential_of_an_address(
    monkeypatch: pytest.MonkeyPatch, plugin: str, option: str, nested: bool
) -> None:
    def config(address: str) -> dict[str, object]:
        options: dict[str, object] = {option: address}
        return {"options": options} if nested else options

    def read(cleaned: Mapping[str, object]) -> object:
        inner = cleaned["options"] if nested else cleaned
        assert isinstance(inner, Mapping)
        return inner[option]

    first, second = (config(f"{_ADDRESS}&api_key={value}") for value in ("first", "second"))
    forms = (sanitize_node_config_for_audit(first, plugin_name=plugin), node_identity_config(first, plugin_name=plugin))
    for form in forms:
        assert "first" not in str(form)
        assert str(read(form)).startswith(_ADDRESS)
    assert sanitize_node_config_for_audit(second, plugin_name=plugin) != forms[0]
    assert node_identity_config(second, plugin_name=plugin) != forms[1]
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "another-key")
    assert node_identity_config(first, plugin_name=plugin) != forms[1]
    # The identity of a write reads neither the credential nor the key.
    assert sink_effect_target_config(first, plugin_name=plugin) == sink_effect_target_config(second, plugin_name=plugin)

    plain = config(_ADDRESS)
    assert sanitize_node_config_for_audit(plain, plugin_name=plugin) == plain == node_identity_config(plain, plugin_name=plugin)


def test_an_unreadable_address_still_changes_the_identity() -> None:
    address = "https://[first"
    config = {"url": address}
    record = sanitize_node_config_for_audit(config, plugin_name="web_scrape")
    identity = node_identity_config(config, plugin_name="web_scrape")
    assert "first" not in f"{record}{identity}"
    assert identity != node_identity_config({"url": address.replace("first", "second")}, plugin_name="web_scrape")


@pytest.mark.parametrize("plugin", ["blob_fetch", "web_scrape"])
def test_a_fragment_changes_neither_the_step_id_nor_the_topology_hash(
    monkeypatch: pytest.MonkeyPatch,
    plugin: str,
) -> None:
    assert sanitize_node_config_for_audit({"url": f"{_ADDRESS}#top"}, plugin_name=plugin) == {"url": _ADDRESS}
    found = set()
    for key in ("key-a", "key-b", None):
        if key is None:
            monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        else:
            monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        found |= {_step_id_and_topology(plugin, address) for address in (_ADDRESS, f"{_ADDRESS}#top", f"{_ADDRESS}#another-place")}
    assert len(found) == 1


@pytest.mark.parametrize("plugin", ["blob_fetch", "web_scrape"])
@pytest.mark.parametrize(
    "address",
    [f"{_ADDRESS}&api_key=first", f"{_ADDRESS}\x01"],
    ids=["credential", "unprintable"],
)
def test_a_hidden_or_rewritten_address_enters_the_step_identity_by_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
    plugin: str,
    address: str,
) -> None:
    found = []
    for key in ("key-a", "key-b"):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        found.append(_step_id_and_topology(plugin, address))
    assert len({step_id for step_id, _topology in found}) == 2
    assert len({topology for _step_id, topology in found}) == 2


@pytest.mark.parametrize("fields", [257, 2000], ids=["many-fields", "many-characters"])
def test_a_long_query_is_read_whole(monkeypatch: pytest.MonkeyPatch, fields: int) -> None:
    plain = "&".join(f"id{index}={index}" for index in range(fields))
    config = {"url": f"{_ADDRESS}&{plain}&" + "&".join(["api_key=first"] * 65)}
    for form in (sanitize_node_config_for_audit(config, plugin_name="web_scrape"), node_identity_config(config, plugin_name="web_scrape")):
        assert "first" not in str(form)
        assert str(form["url"]).startswith(f"{_ADDRESS}&{plain}&api_key=")

    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    without = {"url": f"{_ADDRESS}&{plain}"}
    assert (
        sanitize_node_config_for_audit(without, plugin_name="web_scrape")
        == without
        == node_identity_config(without, plugin_name="web_scrape")
    )


def test_without_a_key_only_development_mode_records_such_an_address(monkeypatch: pytest.MonkeyPatch) -> None:
    config = {"url": f"{_ADDRESS}&api_key=first"}
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    with pytest.raises(SecretFingerprintError, match="'url' of plugin 'web_scrape'") as refused:
        sanitize_node_config_for_audit(config, plugin_name="web_scrape")
    assert "first" not in str(refused.value)

    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    for form in (sanitize_node_config_for_audit(config, plugin_name="web_scrape"), node_identity_config(config, plugin_name="web_scrape")):
        assert set(form) == {"url"}
        assert "first" not in str(form)


@pytest.mark.parametrize("section", ["sources", "sinks", "transforms", "collectors", "aggregations"])
def test_each_section_of_the_run_settings_cleans_its_addresses(section: str) -> None:
    step = {"plugin": "dataverse", "options": {"environment_url": f"{_ADDRESS}&api_key=first"}}
    recorded = _fingerprint_config_for_audit({section: {"one": step} if section in ("sources", "sinks") else [step]})[section]
    options = (recorded["one"] if isinstance(recorded, dict) else recorded[0])["options"]
    assert options == sanitize_node_config_for_audit(step["options"], plugin_name="dataverse")
    assert options["environment_url"].startswith(_ADDRESS)
    assert "first" not in str(recorded)


def test_web_scrape_settings_record_and_identity_withhold_a_function_key() -> None:
    key = _function_key()
    address = f"https://app.azurewebsites.net/api/f?code={key}"
    options = {"url": address}
    step = {"plugin": "web_scrape", "options": options}
    forms = (
        _fingerprint_config_for_audit({"transforms": [step]}),
        sanitize_node_config_for_audit(options, plugin_name="web_scrape"),
        node_identity_config(options, plugin_name="web_scrape"),
    )
    for form in forms:
        assert key[:12] not in str(form)

    plain_address = "https://api.example.org/countries?code=US"
    plain_options = {"url": plain_address}
    plain_step = {"plugin": "web_scrape", "options": plain_options}
    assert _fingerprint_config_for_audit({"transforms": [plain_step]}) == {"transforms": [plain_step]}
    assert sanitize_node_config_for_audit(plain_options, plugin_name="web_scrape") == plain_options
    assert node_identity_config(plain_options, plugin_name="web_scrape") == plain_options
