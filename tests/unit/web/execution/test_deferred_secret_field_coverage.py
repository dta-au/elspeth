"""Deferred validation reads an admitted ``${NAME}`` as its secret in every credential field a plugin has."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

import pytest

from elspeth.contracts.secrets import DeferredSecretValueValidation
from elspeth.core.config import ElspethSettings
from elspeth.core.secrets import SECRET_REF_VALIDATION_PLACEHOLDER, deferred_secret_value_validation
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.secret_declarations import declared_plugin_secret_config_paths
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.yaml_generator import generate_pipeline_dict
from elspeth.web.execution._rendered_pipeline_yaml import RenderedPipelineYaml
from elspeth.web.execution._validation_authoring import validate_secret_evidence
from elspeth.web.execution._validation_model import AuthoredValidatedState, MaterializedYaml, PhaseReport, PolicyLoweredState
from elspeth.web.execution._validation_runtime import load_runtime_settings
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy, SecretWiringRule

Kind = Literal["source", "transform", "sink"]
_NAME = "ANY_SECRET"


def _registered_credential_fields() -> list[tuple[Kind, str, tuple[str, ...]]]:
    manager = get_shared_plugin_manager()
    found: dict[tuple[Kind, str, tuple[str, ...]], None] = {}
    groups: tuple[tuple[Kind, Any], ...] = (
        ("source", manager.get_sources()),
        ("transform", manager.get_transforms()),
        ("sink", manager.get_sinks()),
    )
    for kind, plugins in groups:
        for plugin in plugins:
            found.update(dict.fromkeys((kind, plugin.name, path) for path in sorted(declared_plugin_secret_config_paths(plugin))))
    return list(found)


_FIELDS = _registered_credential_fields()


def _nested(path: tuple[str, ...], value: str) -> dict[str, Any]:
    result: Any = value
    for key in reversed(path):
        result = {key: result}
    return cast(dict[str, Any], result)


def _state(kind: Kind, plugin: str, options: dict[str, Any]) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin=plugin if kind == "source" else "null",
            on_success="out",
            options=options if kind == "source" else {},
            on_validation_failure="discard",
        ),
        nodes=()
        if kind != "transform"
        else (
            NodeSpec(
                id="step",
                node_type="transform",
                plugin=plugin,
                input="out",
                on_success="done",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="done" if kind == "transform" else "out",
                plugin=plugin if kind == "sink" else "json",
                options=options if kind == "sink" else {},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _loaded_options(kind: Kind, plugin: str, path: tuple[str, ...], held: str, *, names: frozenset[str], wired: bool) -> Any:
    """What the settings loader is given at ``path`` when deferred validation knows ``names``."""
    options = _nested(path, held)
    origin = None
    if plugin == "azure_blob" and path in (("sas_token",), ("client_secret",)):
        origin = "https://coverage.blob.core.windows.net"
        options["account_url"] = origin
    state = _state(kind, plugin, options)
    policy = PolicyLoweredState(state, state, (), (), (), frozenset())
    rules = (SecretWiringRule(_NAME, kind, plugin, ".".join(path), origin),) if wired else ()
    given: list[Mapping[str, Any]] = []

    def load(config: Mapping[str, object], *, expand_env_vars: bool = False) -> ElspethSettings:
        assert expand_env_vars is False
        given.append(cast(Mapping[str, Any], config))
        return cast(ElspethSettings, object())

    with deferred_secret_value_validation(DeferredSecretValueValidation(secret_names=names)):
        evidence = validate_secret_evidence(policy, secret_service=None, user_id=None, secret_wiring_policy=SecretWiringPolicy(rules=rules))
        assert isinstance(evidence, PhaseReport)
        document = generate_pipeline_dict(state)
        materialized = MaterializedYaml(
            authored=AuthoredValidatedState.from_secret_evidence(evidence.artifact, semantic_contracts=()),
            materialized_state=state,
            pipeline=RenderedPipelineYaml.of_resolved(document),
        )
        loaded = load_runtime_settings(
            materialized,
            operator_settings=None,
            secret_service=None,
            user_id=None,
            load_settings_dict=load,
            reframe_missing_parts=lambda _exc: [],
            secret_recorder=SecretAccessRecorder.without_landscape("web_validate"),
        )
    assert isinstance(loaded, PhaseReport), loaded
    (config,) = given
    section: Any = {"source": "sources", "transform": "transforms", "sink": "sinks"}[kind]
    components = config[section]
    component = components[0] if kind == "transform" else next(iter(components.values()))
    value = component["options"]
    for key in path:
        value = value[key]
    # The pipeline itself is never rewritten.
    assert _nested(path, held).items() <= _plain(state, kind).items()
    return value


def _plain(state: CompositionState, kind: Kind) -> dict[str, Any]:
    payload = state.to_dict()
    component = {
        "source": lambda: next(iter(payload["sources"].values())),
        "transform": lambda: payload["nodes"][0],
        "sink": lambda: payload["outputs"][0],
    }[kind]()
    return cast(dict[str, Any], component["options"])


def test_the_registry_walk_finds_the_known_fields() -> None:
    """Controls for the walk: a direct, a nested and a provider's field are found; an ordinary one is not."""
    assert {
        ("sink", "database", ("url",)),
        ("source", "power_automate", ("auth", "trigger_url_secret")),
        ("sink", "power_automate", ("auth", "trigger_url_secret")),
        ("transform", "web_scrape", ("auth", "credential")),
        ("transform", "llm", ("api_key",)),
        ("source", "llm", ("aws_secret_access_key",)),
    } <= set(_FIELDS)
    assert ("sink", "database", ("table",)) not in _FIELDS


@pytest.mark.parametrize(("kind", "plugin", "path"), _FIELDS, ids=lambda value: ".".join(value) if isinstance(value, tuple) else value)
def test_every_credential_field_reads_an_exact_secret_name_as_deferred(kind: Kind, plugin: str, path: tuple[str, ...]) -> None:
    names = frozenset({_NAME})
    exact = "${" + _NAME + "}"
    assert _loaded_options(kind, plugin, path, exact, names=names, wired=True) == SECRET_REF_VALIDATION_PLACEHOLDER
    # The same text stays literal when it names no secret, is not wired here, or carries fallback text.
    assert _loaded_options(kind, plugin, path, exact, names=frozenset(), wired=True) == exact
    assert _loaded_options(kind, plugin, path, exact, names=frozenset({"OTHER"}), wired=True) == exact
    assert _loaded_options(kind, plugin, path, exact, names=names, wired=False) == exact
    fallback = "${" + _NAME + ":-text}"
    assert _loaded_options(kind, plugin, path, fallback, names=names, wired=True) == fallback
