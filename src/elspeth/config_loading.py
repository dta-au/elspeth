"""Application-level pipeline settings loading and plugin declaration admission.

Core owns settings schemas and pure transformations. This module composes
those with plugin declarations before any environment expansion can turn
operator placeholders into output data.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args, get_origin

import yaml
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from elspeth.contracts.emitted_option import emitted_option_fields, emitted_option_values, env_placeholders_in
from elspeth.contracts.enums import RunMode
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.config import (
    _DYNACONF_INTERNAL_KEYS,
    ElspethSettings,
    LandscapeSettings,
    PayloadStoreSettings,
    TemplateOptionMaterializer,
    _expand_config_templates,
    _expand_env_string,
    _expand_env_vars,
    _lower_llm_profile_nodes,
    _lowercase_schema_keys,
    _reject_file_backed_template_options_for_in_memory_loader,
    load_bounded_pipeline_yaml,
)
from elspeth.core.dynaconf_normalization import USER_DATA_KEYS, refuse_names_dynaconf_joins

_EXACT_ENV_SECRET = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}\Z")

if TYPE_CHECKING:
    from dynaconf.base import Settings

    from elspeth.plugins.infrastructure.power_automate_nonlive import PowerAutomateArchive, PowerAutomateNonliveConstruction


@dataclass(frozen=True, slots=True)
class LoadedNonliveSettings:
    settings: ElspethSettings
    power_automate_nonlive: PowerAutomateNonliveConstruction


class _StoreSettingsDocument(BaseModel):
    """Owned projection of the two settings needed before the full load."""

    model_config = ConfigDict(extra="ignore", strict=True)

    landscape: JsonValue = Field(default_factory=dict)
    payload_store: JsonValue = Field(default_factory=dict)


class _DeclaredPluginEntry(BaseModel):
    """Owned projection of one plugin-bearing settings entry."""

    model_config = ConfigDict(extra="ignore", strict=True)

    plugin: JsonValue = None


_DeclaredPluginEntries = dict[str, _DeclaredPluginEntry] | list[_DeclaredPluginEntry]


class _DeclaredSecretSettingsDocument(BaseModel):
    """Owned plugin registry inputs used only to locate declared secret paths."""

    model_config = ConfigDict(extra="ignore", strict=True)

    sources: _DeclaredPluginEntries | None = None
    transforms: _DeclaredPluginEntries | None = None
    aggregations: _DeclaredPluginEntries | None = None
    collectors: _DeclaredPluginEntries | None = None
    sinks: _DeclaredPluginEntries | None = None


def _positioned_plugin_entries(entries: _DeclaredPluginEntries | None) -> tuple[tuple[str | int, _DeclaredPluginEntry], ...]:
    if type(entries) is dict:
        return tuple(entries.items())
    if type(entries) is list:
        return tuple(enumerate(entries))
    return ()


def _admit_power_automate_effective_settings(settings: ElspethSettings, archive: PowerAutomateArchive) -> None:
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.contracts.freeze import deep_thaw
    from elspeth.core.canonical import stable_hash
    from elspeth.core.config import resolve_config
    from elspeth.plugins.infrastructure.power_automate_nonlive import admit_archived_invocation_settings

    source = deep_thaw(archive.settings)
    current = resolve_config(settings)
    # resolve_config persists every owned settings field, including defaults.
    # Check that shape before removing the intentional invocation differences;
    # missing archived fields are corruption, not implicit authoring defaults.
    if set(source) != set(current):
        raise AuditIntegrityError("power_automate_archive_settings_invalid")
    admit_archived_invocation_settings(source)
    source_concurrency = source["concurrency"]
    current_concurrency = current["concurrency"]
    if type(source_concurrency) is not dict or set(source_concurrency) != set(current_concurrency):
        raise AuditIntegrityError("power_automate_archive_settings_invalid")
    source_worker_limit = source_concurrency["max_workers"]
    if type(source_worker_limit) is not int or source_worker_limit < 1:
        raise AuditIntegrityError("power_automate_archive_settings_invalid")
    for field in ("run_mode", "replay_from"):
        del source[field]
        del current[field]
    if current_concurrency["max_workers"] == 1:
        del source_concurrency["max_workers"]
        del current_concurrency["max_workers"]
    if stable_hash(source) != stable_hash(current):
        raise ValueError("power_automate_execution_settings_differ")


def _section_value(key: object, value: object) -> object:
    """Compare all section names but only descend into settings.

    In particular, secrets.mapping holds case-sensitive environment names.
    """
    return value if str(key).lower() in ElspethSettings.model_fields else None


def _refuse_two_variables_for_one_setting(
    dynaconf_settings: Settings,
    *,
    deferred_plugin_option_overrides: frozenset[str] = frozenset(),
) -> None:
    """Refuse names in the ELSPETH_ variables that Dynaconf would join before the settings are compared.

    They stand in the names of two variables, or both in the value of one.
    Names below options, routes and branches may differ only in capitals.
    """
    from dynaconf.utils.parse_conf import Merge, boolean_fix, parse_conf_data

    variables: dict[tuple[str, ...], str] = {}
    for variable in sorted(os.environ):
        parts = variable.removeprefix("ELSPETH_").replace("__", ".").split(".")
        if not variable.startswith("ELSPETH_") or parts[0].lower() not in ElspethSettings.model_fields:
            continue
        kept = next((index for index, part in enumerate(parts, 1) if part.lower() in USER_DATA_KEYS), len(parts))
        setting = (*(part.lower() for part in parts[:kept]), *parts[kept:])
        if setting in variables:
            raise ValueError(f"The environment variables {variables[setting]!r} and {variable!r} name the same setting; remove one of them")
        variables[setting] = variable
        raw_value = "__ELSPETH_DEFERRED_PLUGIN_OPTION__" if variable in deferred_plugin_option_overrides else os.environ[variable]
        value = parse_conf_data(boolean_fix(raw_value), tomlfy=True, box_settings=dynaconf_settings)
        if isinstance(value, Merge):
            value = value.value
        for part in reversed(parts):
            value = {part: value}
        refuse_names_dynaconf_joins(value)


def load_nonlive_settings_from_config_dict(
    config_dict: Mapping[str, object],
    *,
    archive: PowerAutomateArchive,
    expand_env_vars: bool = False,
) -> LoadedNonliveSettings:
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    _, context = project_power_automate_nonlive(_lowercase_schema_keys(dict(config_dict)), archive)
    settings = load_settings_from_config_dict(config_dict, expand_env_vars=expand_env_vars, power_automate_archive=archive)
    _admit_power_automate_effective_settings(settings, archive)
    return LoadedNonliveSettings(settings, context)


def load_nonlive_settings(config_path: Path, *, archive: PowerAutomateArchive) -> LoadedNonliveSettings:
    from elspeth.plugins.infrastructure.power_automate_nonlive import project_power_automate_nonlive

    raw = load_bounded_pipeline_yaml(config_path.read_text())
    if not isinstance(raw, Mapping):
        raise ValueError("Configuration must be a mapping")
    sections = _lowercase_schema_keys({key: _section_value(key, value) for key, value in raw.items()})
    _, context = project_power_automate_nonlive(
        {key: value for key, value in sections.items() if key in ElspethSettings.model_fields}, archive
    )
    settings = load_settings(config_path, source_settings=archive.settings, power_automate_archive=archive)
    _admit_power_automate_effective_settings(settings, archive)
    return LoadedNonliveSettings(settings, context)


def load_nonlive_settings_from_yaml_string(
    yaml_str: str,
    *,
    archive: PowerAutomateArchive,
    expand_env_vars: bool = False,
) -> LoadedNonliveSettings:
    raw = load_bounded_pipeline_yaml(yaml_str)
    if not isinstance(raw, Mapping):
        raise ValueError("Configuration must be a mapping")
    return load_nonlive_settings_from_config_dict(raw, archive=archive, expand_env_vars=expand_env_vars)


@trust_boundary(
    tier=3,
    source="raw operator YAML or in-memory plugin options before environment expansion",
    source_param="raw_config",
    suppresses=("R5",),
    invariant=(
        "rejects a web_scrape auth.credential unless it is one exact environment secret reference; "
        "unrecognized container shapes are left for settings validation"
    ),
    test_ref="tests/unit/core/test_config.py::test_web_scrape_auth_requires_exact_env_reference_for_file_settings",
    test_fingerprint="0c015601d736f5b62258cca91814a3b739970abddd07ffae2b4d7648a50f8ffc",
)
def _reject_web_scrape_auth_literal(raw_config: Mapping[str, object]) -> None:
    """CLI credentials must come from named environment secrets, never YAML text."""
    transforms = raw_config["transforms"] if "transforms" in raw_config else None
    if not isinstance(transforms, list):
        return
    for transform in transforms:
        if not isinstance(transform, Mapping) or "plugin" not in transform or transform["plugin"] != "web_scrape":
            continue
        options = transform["options"] if "options" in transform else None
        if not isinstance(options, Mapping):
            continue
        auth = options["auth"] if "auth" in options else None
        if not isinstance(auth, Mapping):
            continue
        credential = auth["credential"] if "credential" in auth else None
        if not isinstance(credential, str) or _EXACT_ENV_SECRET.fullmatch(credential) is None:
            raise ValueError("web_scrape auth.credential must be an exact environment secret reference")


def _plugin_bearing_sections() -> dict[str, str]:
    """Return ``{section_name: container_shape}`` for every plugin-bearing section.

    DERIVED from ``ElspethSettings`` rather than listed. A section is
    plugin-bearing when its entries carry both ``plugin`` and ``options``; the
    shape is ``"dict"`` (name -> entry) or ``"list"``.

    The previous hand-written tuple omitted whichever section was added last —
    ``collectors`` first (elspeth-bc1b2c2959), and ``sources``/``sinks``
    permanently, on a registry argument that ``csv.headers`` falsified
    (elspeth-8f0a6b3391). Discovering the sections removes that failure mode
    rather than correcting one instance of it.
    """
    sections: dict[str, str] = {}
    for name in ElspethSettings.model_fields:
        annotation = ElspethSettings.model_fields[name].annotation
        origin = get_origin(annotation)
        args = get_args(annotation)
        if origin is dict and len(args) == 2:
            element, shape = args[1], "dict"
        elif origin is list and args:
            element, shape = args[0], "list"
        else:
            continue
        if not (isinstance(element, type) and issubclass(element, BaseModel)):
            continue
        if "plugin" in element.model_fields and "options" in element.model_fields:
            sections[name] = shape
    return sections


def _declared_emitted_options(plugin_name: str) -> dict[str, list[tuple[str, str]]]:
    """Return ``{option_name: [(plugin_kind, reason), ...]}`` for ``plugin_name``.

    Literal values that reach output come from ``EmittedToOutput`` metadata on
    plugin config fields. Transform options whose value names a field the
    transform writes come from ``BaseTransform.output_naming_config_keys`` —
    the existing authority whose declarations are checked against actual
    created fields by the transform invariant suite. Those names are output
    too: env expansion can turn ``${VAR}`` into a valid field name, after which
    plugin validation accepts the host value and the transform writes it as a
    row key and downstream artifact header. The union avoids a second
    hand-maintained copy of every output-field option in config annotations.

    Unioned across all three registries, deliberately, because there is no
    name-to-kind lookup: the registries are three disjoint maps, and ``csv``,
    ``json``, ``aws_s3``, ``azure_blob``, ``dataverse``, ``text`` and ``llm``
    each name a plugin in more than one of them.

    Classifying the section instead — "``sinks`` means look in the sink
    registry" — would reintroduce a hand-maintained fact whose failure mode is
    a SILENT FAIL-OPEN: a section mapped to the wrong kind reads the wrong
    declarations, forbids nothing, and reports success. Unioning fails the
    other way. A dual-kind name may import a sibling's restriction and refuse a
    placeholder that would have been harmless, which is loud, happens at config
    load, and is fixed in one line. For a security control those two residuals
    are directions, not a trade-off.

    The lookup is by membership rather than by catching a not-found error, so a
    missing plugin is an ordinary absence here. An unregistered name is left
    alone: naming a plugin that does not exist is a different error, reported
    later by the plugin factory with better context than this guard could give.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.output_naming import output_naming_option_fields

    manager = get_shared_plugin_manager()
    registries: tuple[tuple[str, list[Any]], ...] = (
        ("source", list(manager.get_sources())),
        ("transform", list(manager.get_transforms())),
        ("sink", list(manager.get_sinks())),
    )

    declared: dict[str, list[tuple[str, str]]] = {}
    for kind, plugin_classes in registries:
        for plugin_class in plugin_classes:
            if plugin_class.name != plugin_name:
                continue
            explicitly_emitted = emitted_option_fields(plugin_class.get_config_model())
            for option_name, reason in explicitly_emitted.items():
                declared.setdefault(option_name, []).append((kind, reason))
            if kind == "transform":
                for option_name, reason in output_naming_option_fields(plugin_class).items():
                    declared.setdefault(option_name, []).append((kind, reason))
    return declared


@trust_boundary(
    tier=3,
    source=(
        "raw pipeline configuration mapping — operator YAML via Dynaconf or a web-authored dict — "
        "before env expansion and ElspethSettings validation"
    ),
    source_param="raw_config",
    suppresses=("R5",),
    invariant=(
        "raises ValueError when any plugin-bearing entry holds an environment-variable placeholder in an "
        "option its plugin declares output-reaching through EmittedToOutput or output_naming_config_keys; "
        "entries whose plugin name or options are not the expected scalar/mapping shape are skipped here "
        "and rejected by ElspethSettings validation"
    ),
    test_ref="tests/unit/core/test_config.py::TestEnvPlaceholderGuardIsDerived::test_rejection_message_names_the_declaring_kind",
    test_fingerprint="5423e68f4c1534e2c8c66c5e3a396e890593343f71449e5e436d65616b4649c4",
)
def _reject_sensitive_plugin_env_placeholders_before_expansion(raw_config: Mapping[str, object], *, expand_env_vars: bool = True) -> None:
    """Reject env placeholders in plugin options whose value is written to output.

    Some plugin options are not references or selectors — their literal value is
    rendered into row data or into an artifact's bytes. Reject their raw
    ``${VAR}`` before the loader expands it, so the plugin's own validation
    cannot be bypassed by handing it an already-expanded host value.

    Content marked only for pre-expansion rejection remains literal data when
    ``expand_env_vars`` is False. Ordinary emitted-value restrictions still
    apply on that path, as they do during plugin validation.

    DERIVED, NOT RESTATED. Both the sections and the forbidden fields come from
    the system's own declarations: the sections from ``ElspethSettings``;
    literal output values from
    :class:`~elspeth.contracts.emitted_option.EmittedToOutput` markers on each
    plugin's config model; and transform output-field names from the
    truth-tested ``BaseTransform.output_naming_config_keys`` authority. This
    function names no plugin and no option.

    It replaced a hand-maintained ``{plugin: {field, ...}}`` map that held ONE
    plugin and two fields, and was therefore a no-op for every other plugin.
    ``truncate.suffix`` and ``csv.headers`` both reached artifact bytes through
    the gap (elspeth-8f0a6b3391), and ``collectors`` was not walked at all
    (elspeth-bc1b2c2959). The two artifacts agreed only by luck: one declarer,
    one map entry.

    This guard is NOT redundant with the plugin-side validator. On the CLI/YAML
    path ``_expand_env_vars`` runs first, so the plugin validator sees a clean
    expanded string that no longer matches ``${...}``. Nor is it redundant with
    ``_fingerprint_config_for_audit``, which matches on the option NAME and so
    never trips on a presentation field like ``title``.

    Raises:
        ValueError: An option declared output-reaching through
            ``EmittedToOutput`` or ``output_naming_config_keys`` holds an env
            placeholder. The message names the declaring plugin kind, because
            a union across registries can refuse a source option on a sink's
            declaration and an unexplained refusal is worse than the refusal.
    """
    for section_name, shape in sorted(_plugin_bearing_sections().items()):
        section = raw_config[section_name] if section_name in raw_config else None
        if shape == "dict":
            entries: list[tuple[object, object]] = list(section.items()) if type(section) is dict else []
        else:
            entries = list(enumerate(section)) if type(section) is list else []

        for entry_key, entry in entries:
            if type(entry) is not dict:
                continue
            plugin_name = entry["plugin"] if "plugin" in entry else None
            options = entry["options"] if "options" in entry else None
            if not isinstance(plugin_name, str) or type(options) is not dict:
                continue

            declarations = _declared_emitted_options(plugin_name)
            for option_name in sorted(declarations):
                if option_name not in options or not env_placeholders_in(options[option_name]):
                    continue
                sources = declarations[option_name]
                reason = "; ".join(f"as a {kind} plugin, {why}" for kind, why in sources)
                shared = ""
                if len({kind for kind, _ in sources}) > 1:
                    shared = (
                        f" The name {plugin_name!r} is registered as more than one plugin kind "
                        f"({', '.join(sorted(kind for kind, _ in sources))}) and this option is declared "
                        f"emitted by more than one of them, so the restriction applies here regardless of "
                        f"which kind this section resolves to."
                    )
                raise ValueError(
                    f"{section_name}[{entry_key!r}] {plugin_name} option {option_name!r} "
                    f"must not contain environment-variable placeholders before env expansion: "
                    f"{reason}.{shared} Env expansion runs before plugin validation on this path, so the "
                    f"placeholder would be replaced by the host value and written out verbatim."
                )

            # Keep the top-level declaration API intact for output-name
            # authorities and inspect typed nested models with the same markers.
            # Do not mark a whole container emitted just because a child is.
            from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

            manager = get_shared_plugin_manager()
            for kind, plugins in (
                ("source", manager.get_sources()),
                ("transform", manager.get_transforms()),
                ("sink", manager.get_sinks()),
            ):
                for plugin in plugins:
                    if plugin.name != plugin_name:
                        continue
                    model = plugin.get_config_model()
                    if model is None:
                        continue
                    if not issubclass(model, BaseModel):
                        raise TypeError(f"{plugin_name} configuration model must inherit BaseModel")
                    for path, value, reason in emitted_option_values(
                        model, options, nested_only=not expand_env_vars, for_env_expansion=expand_env_vars
                    ):
                        if env_placeholders_in(value):
                            raise ValueError(
                                f"{section_name}[{entry_key!r}] {plugin_name} option {path!r} "
                                f"must not contain environment-variable placeholders before env expansion: "
                                f"as a {kind} plugin, {reason}. Env expansion runs before plugin validation "
                                f"on this path, so the placeholder would be replaced by the host value and written out verbatim."
                            )


def _plugin_option_override_names() -> frozenset[str]:
    """Return option overrides whose values must wait for model declarations."""
    plugin_sections = frozenset(name.upper() for name in _plugin_bearing_sections())
    names: set[str] = set()
    for variable in os.environ:
        if not variable.startswith("ELSPETH_"):
            continue
        parts = variable.removeprefix("ELSPETH_").replace("__", ".").split(".")
        if (
            parts
            and (parts[0].upper() in plugin_sections or parts[0].upper() == "TELEMETRY")
            and any(part.upper() == "OPTIONS" for part in parts[1:])
        ):
            names.add(variable)
    return frozenset(names)


@trust_boundary(
    tier=3,
    source=(
        "operator pipeline YAML on disk at config_path — parsed for Dynaconf and checked with "
        "yaml.safe_load so that only keys originating from the file are validated"
    ),
    source_param="config_path",
    suppresses=("R5",),
    invariant=(
        "raises ValueError when the YAML document is anything but a mapping (only an empty document is the "
        "empty mapping) or carries unknown top-level keys; never coerces a non-mapping document"
    ),
    test_ref="tests/unit/core/test_config.py::TestLoadSettingsYamlDocumentShape::test_falsy_non_mapping_yaml_file_rejected",
    test_fingerprint="c30d16246c0b43218ae510eacd3a69f39a2d3417fd3f8ddbe41d4deb07c8dcf6",
)
def _merge_file_and_variables(
    config_path: Path,
    *,
    defer_plugin_option_overrides: bool = False,
) -> Settings:
    """Read the settings file and lay the ``ELSPETH_*`` variables over it. Nothing is expanded yet."""
    from dynaconf.base import Settings
    from dynaconf.loaders import env_loader
    from dynaconf.vendor.ruamel import yaml as dynaconf_yaml
    from dynaconf.vendor.ruamel.yaml.constructor import DuplicateKeyError

    requested_path = config_path
    config_path = config_path.absolute()
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {requested_path}")

    # Reject unknown YAML keys before filtering. Only check keys that originate
    # from the YAML file, NOT from environment variables. Dynaconf captures ALL
    # ELSPETH_* env vars (e.g., ELSPETH_LOG_LEVEL → "log_level") and injects
    # them into raw_config. These are legitimate runtime env vars, not typos.
    known_fields = set(ElspethSettings.model_fields.keys())
    try:
        with open(config_path, encoding="utf-8") as stream:
            contents = StringIO(stream.read())
    except OSError as exc:
        exc.filename = str(requested_path)
        raise
    contents.name = str(requested_path)  # Both YAML parsers use this in diagnostics.
    _yaml_loaded = yaml.safe_load(contents)
    # ONLY an empty document (None) means "no keys". Every other falsy document
    # (false, 0, "", []) is a non-mapping that must be REJECTED below — the old
    # `or {}` coerced those into a valid-looking empty mapping (fail-open).
    _yaml_only = {} if _yaml_loaded is None else _yaml_loaded
    if not isinstance(_yaml_only, dict):
        raise ValueError(f"Configuration file {requested_path.name} must be a YAML mapping (key: value), not {type(_yaml_only).__name__}")
    yaml_keys_lower = {str(k).lower() for k in _yaml_only}
    unknown_yaml_keys = sorted(k for k in yaml_keys_lower if k not in known_fields and k not in _DYNACONF_INTERNAL_KEYS)
    if unknown_yaml_keys:
        raise ValueError(
            f"Unknown configuration keys in {requested_path.name}: {unknown_yaml_keys}. Check for typos. Valid top-level keys: {sorted(known_fields)}"
        )

    # Use Dynaconf's YAML scalar semantics on the same text, without its file
    # search, automatic .local overlays, includes or global environment loader.
    dynaconf_settings = Settings(
        dynaconf_skip_loaders=True,
        AUTO_CAST_FOR_DYNACONF=True,  # Unset, the library asks the process environment.
        MERGE_ENABLED_FOR_DYNACONF=True,
        DOTTED_LOOKUP_FOR_DYNACONF=True,
        NESTED_SEPARATOR_FOR_DYNACONF="__",
    )
    if _yaml_only:
        contents.seek(0)
        try:
            document = dynaconf_yaml.safe_load(contents)
        except DuplicateKeyError as exc:
            # The text of the library shows the value.
            line = exc.problem_mark.line + 1
            raise ValueError(
                f"{requested_path.name}: the key in line {line} stands twice in its section; rename or remove one of them"
            ) from None
        # The names of the file are compared before the environment is mixed in: a variable is written in capitals and replaces a value of the file.
        normalized = _lowercase_schema_keys({key: _section_value(key, value) for key, value in document.items()})
        sections = {key.upper(): value for key, value in normalized.items() if key in known_fields}
        dynaconf_settings.update(sections, loader_identifier=str(config_path))
    deferred_overrides = _plugin_option_override_names() if defer_plugin_option_overrides else frozenset()
    _refuse_two_variables_for_one_setting(
        dynaconf_settings,
        deferred_plugin_option_overrides=deferred_overrides,
    )
    # Dynaconf's bulk loader iterates ``os.environ.items()``, which reads every
    # process value before filtering by prefix. Load only the named ELSPETH
    # controls so an unrelated declared secret is not accessed at this parse.
    for variable in os.environ:
        if variable.startswith("ELSPETH_"):
            if variable in deferred_overrides:
                continue
            env_loader.load_from_env(
                dynaconf_settings,
                prefix="ELSPETH",
                key=variable.removeprefix("ELSPETH_"),
            )
    normalized = _lowercase_schema_keys({key: _section_value(key, value) for key, value in dynaconf_settings.as_dict().items()})
    return {key: value for key, value in normalized.items() if key in known_fields}


def load_store_settings(
    config_path: Path,
    *,
    landscape_secret_reader: Callable[[str], str | None] | None = None,
) -> tuple[LandscapeSettings, PayloadStoreSettings]:
    """Say where the audit database and the payloads of :func:`load_settings` are, before any secret is loaded.

    A ``${VAR}`` in a value is still text here.
    """
    document = _StoreSettingsDocument.model_validate(_merge_file_and_variables(config_path, defer_plugin_option_overrides=True))
    landscape_value = document.landscape
    if type(landscape_value) is dict and landscape_secret_reader is not None and "url" in landscape_value:
        raw_url = landscape_value["url"]
        if type(raw_url) is str:
            landscape_value["url"] = _expand_env_string(raw_url, secret_reader=landscape_secret_reader)
    return (
        LandscapeSettings.model_validate(landscape_value),
        PayloadStoreSettings.model_validate(document.payload_store),
    )


def declared_cli_secret_env_paths(config_path: Path) -> frozenset[tuple[str | int, ...]]:
    """Return exact config positions declared secret by owned settings/plugin types.

    This uses declarations on system plugin classes and the owned LLM/store
    settings. It never infers from a field name or from the shape of a value.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    raw_document = _lowercase_schema_keys(_merge_file_and_variables(config_path, defer_plugin_option_overrides=True))
    try:
        document = _DeclaredSecretSettingsDocument.model_validate(raw_document)
    except ValidationError:
        raise ValueError("Plugin configuration sections must be mappings or lists of plugin entries") from None
    manager = get_shared_plugin_manager()
    paths: set[tuple[str | int, ...]] = {("landscape", "url")}
    from elspeth.plugins.infrastructure.secret_declarations import declared_plugin_secret_config_paths

    sections = (
        ("sources", document.sources, manager.get_source_by_name),
        ("transforms", document.transforms, manager.get_transform_by_name),
        ("aggregations", document.aggregations, manager.get_transform_by_name),
        ("collectors", document.collectors, manager.get_transform_by_name),
        ("sinks", document.sinks, manager.get_sink_by_name),
    )
    for section, entries, lookup in sections:
        for entry_position, entry in _positioned_plugin_entries(entries):
            if type(entry.plugin) is not str:
                continue
            plugin_class = lookup(entry.plugin)
            for secret_path in declared_plugin_secret_config_paths(plugin_class):
                paths.add((section, entry_position, "options", *secret_path))
    telemetry = raw_document["telemetry"] if "telemetry" in raw_document else None
    if type(telemetry) is dict:
        exporters = telemetry["exporters"] if "exporters" in telemetry else None
        if type(exporters) is list:
            from elspeth.telemetry.exporters import declared_exporter_secret_option_paths

            for index, exporter in enumerate(exporters):
                if type(exporter) is not dict:
                    continue
                name = exporter["name"] if "name" in exporter else None
                options = exporter["options"] if "options" in exporter else None
                if type(name) is not str or type(options) is not dict:
                    continue
                option_paths: set[tuple[str, ...]] = {(key,) for key in options if type(key) is str}
                for key, value in options.items():
                    if type(key) is str and type(value) is dict:
                        option_paths.update((key, child) for child in value if type(child) is str)
                for secret_path in declared_exporter_secret_option_paths(name, frozenset(option_paths)):
                    paths.add(("telemetry", "exporters", index, "options", *secret_path))
    return frozenset(paths)


def declared_cli_secret_override_env_names(
    declared_paths: frozenset[tuple[str | int, ...]],
) -> frozenset[str]:
    """Return exact ELSPETH option overrides that carry declared fields."""
    names: set[str] = set()
    for variable in _plugin_option_override_names():
        override_path = tuple(part.casefold() for part in variable.removeprefix("ELSPETH_").replace("__", ".").split("."))
        for declared_path in declared_paths:
            normalized = tuple(str(part).casefold() for part in declared_path)
            if len(override_path) <= len(normalized) and override_path == normalized[: len(override_path)]:
                names.add(variable)
                break
    return frozenset(names)


def declared_cli_secret_env_names(config_path: Path) -> frozenset[str]:
    """Return environment names referenced at exact owned secret positions."""
    from elspeth.core.config import _ENV_VAR_PATTERN

    document: object = _lowercase_schema_keys(_merge_file_and_variables(config_path, defer_plugin_option_overrides=True))
    paths = declared_cli_secret_env_paths(config_path)
    names: set[str] = set(declared_cli_secret_override_env_names(paths))
    for path in paths:
        value = document
        try:
            for part in path:
                if type(part) is int:
                    if type(value) is not list:
                        value = None
                        break
                    value = value[part]
                    continue
                if type(part) is str and isinstance(value, dict):
                    value = value[part]
                    continue
                value = None
                break
        except (IndexError, KeyError):
            continue
        if type(value) is str:
            names.update(match.group(1) for match in _ENV_VAR_PATTERN.finditer(value))
    return frozenset(names)


def load_settings(
    config_path: Path,
    *,
    source_settings: object | None = None,
    power_automate_archive: PowerAutomateArchive | None = None,
    secret_env_paths: frozenset[tuple[str | int, ...]] = frozenset(),
    secret_env_reader: Callable[[str], str | None] | None = None,
) -> ElspethSettings:
    """Load settings from YAML file with environment variable overrides.

    Uses Dynaconf for multi-source loading with precedence:
    1. Environment variables (ELSPETH_*) - highest priority
    2. Config file (settings.yaml)
    3. Defaults from Pydantic schema - lowest priority

    Environment variable format: ELSPETH_LANDSCAPE__URL for nested keys.

    Args:
        config_path: Path to YAML configuration file

    Returns:
        Validated ElspethSettings instance

    Raises:
        ValidationError: If configuration fails Pydantic validation
        FileNotFoundError: If config file doesn't exist
    """
    raw_config = _merge_file_and_variables(config_path)
    config_path = config_path.absolute()
    from elspeth.plugins.infrastructure.power_automate_nonlive import has_power_automate_components, project_power_automate_nonlive

    if power_automate_archive is not None:
        raw_config, _ = project_power_automate_nonlive(raw_config, power_automate_archive)
    elif has_power_automate_components(raw_config) and raw_config.get("run_mode", RunMode.LIVE) != RunMode.LIVE:
        raise ValueError("Power Automate nonlive loading requires admitted archive context")
    _reject_sensitive_plugin_env_placeholders_before_expansion(raw_config)
    _reject_web_scrape_auth_literal(raw_config)

    # Lower `llm` source and transform nodes that select an operator profile alias into
    # their private executable provider config, mirroring the web
    # plugin-policy lowering seam (see _lower_llm_profile_nodes docstring).
    raw_config = _lower_llm_profile_nodes(raw_config, materialize=True)

    # Expand ${VAR} and ${VAR:-default} patterns in config values
    raw_config = _expand_env_vars(raw_config, secret_paths=secret_env_paths, secret_reader=secret_env_reader)

    # Expand template files in plugin options before validation
    # NOTE: Secrets are NOT fingerprinted here - they stay available for runtime.
    # Fingerprinting happens in resolve_config() when creating the audit copy.
    run_mode = RunMode(raw_config["run_mode"] if "run_mode" in raw_config else RunMode.LIVE)
    if run_mode is RunMode.LIVE:
        raw_config = _expand_config_templates(raw_config, settings_path=config_path)
    else:
        raw_config = TemplateOptionMaterializer(config_path).materialize_config(
            raw_config,
            run_mode=run_mode,
            source_settings=source_settings,
        )

    settings = ElspethSettings(**raw_config)
    if power_automate_archive is not None:
        _admit_power_automate_effective_settings(settings, power_automate_archive)
    return settings


def load_settings_from_config_dict(
    config_dict: Mapping[str, object],
    *,
    expand_env_vars: bool = False,
    power_automate_archive: PowerAutomateArchive | None = None,
) -> ElspethSettings:
    """Load settings from an already parsed in-memory config dict.

    This is the common post-parse path for web execution and validation.
    It skips Dynaconf (no env var merging) and file I/O, ensuring resolved
    secrets and inline blob contents never need to be serialized back to
    YAML before validation. File-backed template options (template_file,
    lookup_file, system_prompt_file) are rejected because there is no
    trusted settings-file root for resolving them.

    Args:
        config_dict: Parsed YAML configuration mapping.
        expand_env_vars: Whether to expand ``${VAR}`` and ``${VAR:-default}``
            patterns from the host environment. Defaults to ``False`` because
            this in-memory loader is used for web-authored YAML, which is
            user-controlled. Known secret inventory names are resolved via the
            audited resolve_secret_refs() path beforehand, and any remaining
            ``${VAR}`` must stay literal data rather than become a
            host-environment lookup. Trusted in-process callers that intentionally
            want host environment expansion must opt in explicitly.

    Returns:
        Validated ElspethSettings instance.
    """
    raw_config = _lowercase_schema_keys(dict(config_dict))
    known_fields = set(ElspethSettings.model_fields.keys())

    unknown_keys = sorted(k for k in raw_config if k not in known_fields)
    if unknown_keys:
        raise ValueError(f"Unknown configuration keys: {unknown_keys}. Valid top-level keys: {sorted(known_fields)}")

    raw_config = {k: v for k, v in raw_config.items() if k in known_fields}
    from elspeth.plugins.infrastructure.power_automate_nonlive import has_power_automate_components, project_power_automate_nonlive

    if power_automate_archive is not None:
        raw_config, _ = project_power_automate_nonlive(raw_config, power_automate_archive)
    elif has_power_automate_components(raw_config) and raw_config.get("run_mode", RunMode.LIVE) != RunMode.LIVE:
        raise ValueError("Power Automate nonlive loading requires admitted archive context")
    _reject_file_backed_template_options_for_in_memory_loader(raw_config)
    _reject_sensitive_plugin_env_placeholders_before_expansion(raw_config, expand_env_vars=expand_env_vars)
    if expand_env_vars:
        _reject_web_scrape_auth_literal(raw_config)
    # Structural profile-selector checks (unknown alias, ambiguous
    # profile+provider) always run; the credential-materializing rewrite only
    # runs when the caller opted into host environment expansion (see
    # _lower_llm_profile_nodes docstring) — otherwise the ${VAR} template it
    # writes would never be resolved and would reach plugin construction
    # as literal, unexpanded text instead of failing closed at load time.
    raw_config = _lower_llm_profile_nodes(raw_config, materialize=expand_env_vars)
    if expand_env_vars:
        raw_config = _expand_env_vars(raw_config)
    settings = ElspethSettings(**raw_config)
    if power_automate_archive is not None:
        _admit_power_automate_effective_settings(settings, power_automate_archive)
    return settings


@trust_boundary(
    tier=3,
    source=("a web-authored pipeline YAML string — user-controlled content the web execution service loads without touching disk"),
    source_param="yaml_content",
    suppresses=("R5",),
    invariant=(
        "raises ValueError when the bounded YAML load yields anything but a mapping (and, downstream, "
        "when ElspethSettings validation rejects the content); never coerces a non-mapping document"
    ),
    test_ref="tests/unit/core/test_config.py::TestLoadSettingsFromYamlStringBoundary::test_non_mapping_yaml_document_raises",
    test_fingerprint="c7191a8e2aa172c5b106dc0133d7999b2b56178482b5e6a695b88b20a0e3ff8b",
)
def load_settings_from_yaml_string(
    yaml_content: str,
    *,
    expand_env_vars: bool = False,
    power_automate_archive: PowerAutomateArchive | None = None,
) -> ElspethSettings:
    """Load settings from a YAML string without touching disk.

    This is used by the web execution service to load pipeline configs
    that may contain resolved secrets. Unlike load_settings(), this
    skips Dynaconf (no env var merging) and file I/O, ensuring secret
    values never leave process memory. File-backed template options
    (template_file, lookup_file, system_prompt_file) are rejected because
    there is no trusted settings-file root for resolving them.

    Args:
        yaml_content: YAML configuration as a string.
        expand_env_vars: Whether to expand ``${VAR}`` and ``${VAR:-default}``
            patterns from the host environment. Defaults to ``False`` because
            this in-memory loader is used for web-authored YAML, which is
            user-controlled. Known secret inventory names are resolved via the
            audited resolve_secret_refs() path beforehand, and any remaining
            ``${VAR}`` must stay literal data rather than become a
            host-environment lookup. Trusted in-process callers that intentionally
            want host environment expansion must opt in explicitly.

    Returns:
        Validated ElspethSettings instance.
    """
    config_dict = load_bounded_pipeline_yaml(yaml_content)
    if not isinstance(config_dict, dict):
        raise ValueError(f"Configuration must be a YAML mapping (key: value), not {type(config_dict).__name__}")
    return load_settings_from_config_dict(config_dict, expand_env_vars=expand_env_vars, power_automate_archive=power_automate_archive)
