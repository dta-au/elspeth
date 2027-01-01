"""Whole-tree gate: options declared as output-reaching refuse secret references.

Walks every plugin in the live registry, takes every option its config model
declares ``EmittedToOutput`` (top-level and inside nested config models, on the
bare model and on every discriminated variant), and plants a secret reference
inside that option. Both secret-placement callers must refuse it, because no
plugin declares the place as a secret or because its value reaches the output: the validation phase, under an exact wiring rule so placement is
the only control that can refuse, and the composer tools. Every transform option
named in ``output_naming_config_keys`` gets the same probes, plus a reference
placed directly at the option.

The declarations are found here by walking the config models' own field
annotations and reading each transform class's ``output_naming_config_keys``,
independently of the traversal and helper production uses, so an option
production cannot reach fails this gate instead of passing silently.
Nothing here names a plugin or an option except the positive controls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import UnionType
from typing import Annotated, Any, Union, cast, get_args, get_origin

import pytest
from pydantic import BaseModel

from elspeth.contracts.emitted_option import EmittedToOutput
from elspeth.contracts.secrets import ResolvedSecret, SecretInventoryItem, SecretScope
from elspeth.core.secrets import collect_secret_ref_marker_sites
from elspeth.plugins.infrastructure.base import BaseTransform, declares_discriminated_config_variants
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.infrastructure.secret_declarations import declared_plugin_secret_config_paths
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import _secret_ref_placement_error
from elspeth.web.execution._validation_authoring import validate_secret_evidence
from elspeth.web.execution._validation_model import PhaseFailure, PolicyLoweredState
from elspeth.web.secrets.service import ScopedSecretResolver
from elspeth.web.secrets.wiring_policy import SecretWiringComponentType, SecretWiringPolicy, SecretWiringRule

_SECRET = "GATE_PROBE_KEY"


def _marker() -> dict[str, str]:
    return {"secret_ref": _SECRET, "secret_scope": "server"}


def _nested_marker() -> dict[str, object]:
    return {"api_key": _marker()}


class _SecretService(ScopedSecretResolver):
    def __init__(self) -> None:
        self.available = frozenset({_SECRET})

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem(name=name, scope="server", available=True, reason=None) for name in sorted(self.available)]

    def has_ref(self, user_id: str, name: str) -> bool:
        return name in self.available

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self.resolve_scoped(user_id, name, "server")

    def has_ref_scoped(self, user_id: str, name: str, scope: SecretScope) -> bool:
        return name in self.available

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        if name not in self.available:
            return None
        return ResolvedSecret(name=name, value="test", scope=scope, fingerprint="a" * 64)


def _model_probes(
    model: type[BaseModel], plant: Callable[[], object], seen: frozenset[type[BaseModel]]
) -> Iterator[tuple[str, dict[str, object]]]:
    """Yield ``(path, raw options)`` reaching each declared emitted option of ``model``."""
    for name, field in model.model_fields.items():
        key = field.alias or name
        if any(isinstance(entry, EmittedToOutput) for entry in field.metadata):
            yield key, {key: plant()}
        for sub_path, sub_value in _annotation_probes(field.annotation, plant, seen):
            yield f"{key}{sub_path}", {key: sub_value}


def _annotation_probes(annotation: object, plant: Callable[[], object], seen: frozenset[type[BaseModel]]) -> Iterator[tuple[str, object]]:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        yield from _annotation_probes(args[0], plant, seen)
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return
        for sub_path, sub_value in _model_probes(annotation, plant, seen | {annotation}):
            yield f".{sub_path}", sub_value
    elif origin in (Union, UnionType):
        for member in args:
            yield from _annotation_probes(member, plant, seen)
    elif origin in (list, tuple) and args:
        for sub_path, sub_value in _annotation_probes(args[0], plant, seen):
            yield f"[0]{sub_path}", [sub_value]
    elif origin is dict and len(args) == 2:
        for sub_path, sub_value in _annotation_probes(args[1], plant, seen):
            yield f"['probe']{sub_path}", {"probe": sub_value}


def _registered_models() -> list[tuple[str, str, type[BaseModel]]]:
    manager = get_shared_plugin_manager()
    registered: list[tuple[str, str, type[BaseModel]]] = []
    for kind, plugin_classes in (
        ("source", list(manager.get_sources())),
        ("transform", list(manager.get_transforms())),
        ("sink", list(manager.get_sinks())),
    ):
        for plugin_class in plugin_classes:
            models: list[object] = [plugin_class.get_config_model()]
            if declares_discriminated_config_variants(plugin_class):
                _discriminator, variants = cast(Any, plugin_class).discriminated_variants()
                models.extend(variants.values())
            for model in models:
                if model is None:
                    continue
                assert isinstance(model, type) and issubclass(model, BaseModel), (
                    f"{kind}/{plugin_class.name} config model is not a BaseModel"
                )
                registered.append((kind, plugin_class.name, model))
    return registered


def _probes(plant: Callable[[], object]) -> list[tuple[str, str, str, dict[str, object]]]:
    probes: dict[tuple[str, str, str], dict[str, object]] = {}
    for kind, name, model in _registered_models():
        for path, options in _model_probes(model, plant, frozenset({model})):
            probes.setdefault((kind, name, path), options)
    return [(kind, name, path, options) for (kind, name, path), options in sorted(probes.items())]


def _secret_emitted_overlaps(emitted: set[tuple[str, str, str]], secrets: set[tuple[str, str, str]]) -> set[tuple[str, str, str]]:
    return emitted & secrets


def _output_naming_probes(plant: Callable[[], object]) -> list[tuple[str, str, dict[str, object]]]:
    """Read each transform class declaration directly from the live registry."""
    probes: list[tuple[str, str, dict[str, object]]] = []
    for plugin_class in get_shared_plugin_manager().get_transforms():
        for option_name in sorted(cast(type[BaseTransform], plugin_class).output_naming_config_keys):
            probes.append((plugin_class.name, option_name, {option_name: plant()}))
    return probes


def _state(kind: str, plugin: str, options: dict[str, object]) -> CompositionState:
    if kind == "source":
        source = SourceSpec(plugin=plugin, on_success="primary", options=options, on_validation_failure="discard")
    else:
        source = SourceSpec(
            plugin="csv", on_success="node_in" if kind == "transform" else "primary", options={}, on_validation_failure="discard"
        )
    nodes: tuple[NodeSpec, ...] = ()
    if kind == "transform":
        nodes = (
            NodeSpec(
                id="node",
                node_type="transform",
                plugin=plugin,
                input="node_in",
                on_success="primary",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        )
    output_plugin, output_options = (plugin, options) if kind == "sink" else ("csv", {})
    return CompositionState(
        source=source,
        nodes=nodes,
        edges=(),
        outputs=(OutputSpec(name="primary", plugin=output_plugin, options=output_options, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


def _validation_refusals(kind: str, plugin: str, options: dict[str, object]) -> list[str]:
    """Messages of the placement refusals the validation phase returns for ``options``."""
    rules = tuple(
        SecretWiringRule(
            secret=site.secret_name, component_type=cast(SecretWiringComponentType, kind), plugin=plugin, option_key=site.field_path
        )
        for site in collect_secret_ref_marker_sites(options, frozenset({_SECRET}))
    )
    assert rules, f"{kind}/{plugin}: the probe holds no wired secret site"
    state = _state(kind, plugin, options)
    result = validate_secret_evidence(
        PolicyLoweredState(
            authored_state=state,
            state=state,
            operator_profile_secret_references=(),
            profiled_s3_audit_identities=(),
            profiled_textract_audit_identities=(),
            operator_resolved_model_node_ids=frozenset(),
        ),
        secret_service=_SecretService(),
        user_id="gate",
        secret_wiring_policy=SecretWiringPolicy(rules=rules),
    )
    if not isinstance(result, PhaseFailure):
        return []
    return [error.message for error in result.errors if error.error_code == "disallowed_secret_ref"]


_NESTED = _probes(_nested_marker)
_DIRECT = _probes(_marker)
_OUTPUT_NAMING_NESTED = _output_naming_probes(_nested_marker)
_OUTPUT_NAMING_DIRECT = _output_naming_probes(_marker)


def test_positive_control_the_walk_finds_a_known_output_naming_option() -> None:
    found = {(plugin, option_name) for plugin, option_name, _options in _OUTPUT_NAMING_NESTED}
    assert ("blob_fetch", "content_type_field") in found


@pytest.mark.parametrize(
    ("plugin", "option_name", "options"), _OUTPUT_NAMING_NESTED, ids=[f"{p}:{n}" for p, n, _o in _OUTPUT_NAMING_NESTED]
)
def test_validation_refuses_a_secret_nested_in_every_output_naming_option(
    plugin: str, option_name: str, options: dict[str, object]
) -> None:
    assert _validation_refusals("transform", plugin, options), (
        f"transform/{plugin} output-naming option {option_name!r}: nested reference was not refused"
    )


@pytest.mark.parametrize(
    ("plugin", "option_name", "options"), _OUTPUT_NAMING_NESTED, ids=[f"{p}:{n}" for p, n, _o in _OUTPUT_NAMING_NESTED]
)
def test_composer_refuses_a_secret_nested_in_every_output_naming_option(plugin: str, option_name: str, options: dict[str, object]) -> None:
    assert _secret_ref_placement_error("transform", plugin, options) is not None, (
        f"transform/{plugin} output-naming option {option_name!r}: nested reference was not refused"
    )


@pytest.mark.parametrize(
    ("plugin", "option_name", "options"), _OUTPUT_NAMING_DIRECT, ids=[f"{p}:{n}" for p, n, _o in _OUTPUT_NAMING_DIRECT]
)
def test_validation_refuses_a_secret_directly_at_every_output_naming_option(
    plugin: str, option_name: str, options: dict[str, object]
) -> None:
    assert _validation_refusals("transform", plugin, options), (
        f"transform/{plugin} output-naming option {option_name!r}: direct reference was not refused"
    )


@pytest.mark.parametrize(
    ("plugin", "option_name", "options"), _OUTPUT_NAMING_DIRECT, ids=[f"{p}:{n}" for p, n, _o in _OUTPUT_NAMING_DIRECT]
)
def test_composer_refuses_a_secret_directly_at_every_output_naming_option(
    plugin: str, option_name: str, options: dict[str, object]
) -> None:
    assert _secret_ref_placement_error("transform", plugin, options) is not None, (
        f"transform/{plugin} output-naming option {option_name!r}: direct reference was not refused"
    )


def test_positive_controls_the_walk_finds_known_and_nested_declarations() -> None:
    found = {(kind, name, path) for kind, name, path, _options in _NESTED}
    assert len(found) > 30, f"Positive control: only {len(found)} emitted declarations found; the registry walk is not seeing plugins."
    assert ("source", "csv", "field_mapping") in found
    assert ("sink", "csv", "headers") in found
    assert ("sink", "dataverse", "field_mapping") in found
    nested = sorted(path for _kind, _name, path, _options in _NESTED if "." in path)
    assert nested, "Positive control: no emitted declaration inside a nested config model was found."


def test_no_registered_option_is_both_a_declared_secret_and_written_to_output() -> None:
    emitted = {(kind, name, path) for kind, name, path, _options in _NESTED}
    secrets = {
        (kind, plugin.name, ".".join(path))
        for kind, plugins in (
            ("source", get_shared_plugin_manager().get_sources()),
            ("transform", get_shared_plugin_manager().get_transforms()),
            ("sink", get_shared_plugin_manager().get_sinks()),
        )
        for plugin in plugins
        for path in declared_plugin_secret_config_paths(plugin)
    }
    assert _secret_emitted_overlaps(emitted, secrets) == set()
    injected = next(iter(emitted))
    assert _secret_emitted_overlaps(emitted, {*secrets, injected}) == {injected}


def test_positive_control_the_walk_includes_discriminated_variant_models() -> None:
    """Placement looks declarations up on the bare model; the gate must also probe every variant model."""
    bare_models = {model for kind, name, model in _registered_models() if model is _bare_model(kind, name)}
    variant_models = {model for _kind, _name, model in _registered_models()} - bare_models
    assert variant_models, "Positive control: no discriminated variant model was walked, so variant-only declarations go unprobed."


def _bare_model(kind: str, name: str) -> object:
    manager = get_shared_plugin_manager()
    plugin_classes = {"source": manager.get_sources(), "transform": manager.get_transforms(), "sink": manager.get_sinks()}[kind]
    return next(plugin_class.get_config_model() for plugin_class in plugin_classes if plugin_class.name == name)


@pytest.mark.parametrize(("kind", "plugin", "path", "options"), _NESTED, ids=[f"{k}/{n}:{p}" for k, n, p, _o in _NESTED])
def test_validation_refuses_a_secret_nested_in_every_emitted_option(kind: str, plugin: str, path: str, options: dict[str, object]) -> None:
    assert _validation_refusals(kind, plugin, options), (
        f"{kind}/{plugin} option {path!r} is declared EmittedToOutput, but a secret reference inside it passed "
        "validation placement under an exact wiring rule"
    )


@pytest.mark.parametrize(("kind", "plugin", "path", "options"), _NESTED, ids=[f"{k}/{n}:{p}" for k, n, p, _o in _NESTED])
def test_composer_refuses_a_secret_nested_in_every_emitted_option(kind: str, plugin: str, path: str, options: dict[str, object]) -> None:
    assert _secret_ref_placement_error(cast(Any, kind), plugin, options) is not None, (
        f"{kind}/{plugin} option {path!r} is declared EmittedToOutput, but a secret reference inside it passed composer placement"
    )


@pytest.mark.parametrize(("kind", "plugin", "path", "options"), _DIRECT, ids=[f"{k}/{n}:{p}" for k, n, p, _o in _DIRECT])
def test_a_secret_placed_directly_at_every_emitted_option_is_refused(kind: str, plugin: str, path: str, options: dict[str, object]) -> None:
    """A marker at the option itself is refused, by its key or by the option's declaration."""
    assert _validation_refusals(kind, plugin, options), f"{kind}/{plugin} option {path!r}: a secret placed at it passed validation"
    assert _secret_ref_placement_error(cast(Any, kind), plugin, options) is not None, (
        f"{kind}/{plugin} option {path!r}: a secret placed at it passed composer placement"
    )
