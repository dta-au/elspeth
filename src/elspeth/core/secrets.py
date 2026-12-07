"""Secret resolution helpers — tree-walk and error types.

Layer: L1 (core). Imports from L0 (contracts) only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any

from elspeth.contracts import credential_material as _credential_material
from elspeth.contracts.emitted_option import EmittedOptionValue
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.secrets import (
    DeferredSecretValueValidation,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretRefMarkerSite,
    SecretRefPlacementViolation,
    SecretScope,
    WebSecretResolver,
)
from elspeth.contracts.trust_boundary import trust_boundary

SECRET_FIELD_NAMES = _credential_material.SECRET_FIELD_NAMES
SECRET_FIELD_SUFFIXES = _credential_material.SECRET_FIELD_SUFFIXES
STRUCTURAL_FIELD_EXEMPTIONS = _credential_material.STRUCTURAL_FIELD_EXEMPTIONS
is_secret_field = _credential_material.is_secret_field

_EXACT_ENV_VAR_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")


class SecretResolutionError(Exception):
    """Raised when one or more secret refs cannot be resolved."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        names = ", ".join(missing)
        super().__init__(f"Cannot resolve secret references: {names}")


def resolve_secret_refs(
    config: dict[str, Any],
    resolver: WebSecretResolver,
    user_id: str,
    *,
    env_ref_names: Collection[str] = frozenset(),
) -> tuple[dict[str, Any], list[ResolvedSecret]]:
    """Walk a config dict tree and replace {"secret_ref": "NAME"} with resolved values.

    Exact ``${NAME}`` / ``${NAME:-default}`` strings are also treated as
    secret refs when ``NAME`` is supplied in ``env_ref_names``. This lets
    web-authored pipelines route known secret inventory names through the
    same resolver/audit path instead of falling through to blind config
    env-var expansion. Embedded strings such as ``"prefix-${NAME}"`` are
    intentionally left alone.

    Returns (resolved_config, list_of_resolutions).
    Raises SecretResolutionError listing ALL missing refs (not one at a time).
    The returned config is a deep copy — the original is not mutated.
    """
    result = deepcopy(config)
    resolutions: list[ResolvedSecret] = []
    missing: list[str] = []
    _walk(result, resolver, user_id, resolutions, missing, env_ref_names)
    if missing:
        raise SecretResolutionError(missing)
    return result, resolutions


@trust_boundary(
    tier=3,
    source="one node of a web-authored or YAML-authored config tree — an untyped value ELSPETH does not own",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "returns the (name, scope) marker tuple only for an exact well-formed {'secret_ref': ...} "
        "mapping; every other shape returns None; never raises on malformed input"
    ),
    non_raising=True,
)
def parse_secret_ref_marker(value: Any) -> tuple[str, SecretScope | None] | None:
    """Return the typed deferred-secret marker, if *value* is exactly one."""
    if isinstance(value, Mapping) and set(value) in ({"secret_ref"}, {"secret_ref", "secret_scope"}):
        ref = value["secret_ref"]
        if "secret_scope" in value:
            scope = value["secret_scope"]
        else:
            scope = None
        if isinstance(ref, str) and (scope is None or scope in ("user", "server", "org")):
            return ref, scope
    return None


# A non-empty, obviously-non-secret stand-in substituted for wired
# ``{secret_ref: NAME}`` markers when a config is validated WITHOUT a secret
# resolver (the YAML-export preflight, which deliberately withholds the
# resolver so resolved secret values can never reach plugin error prose).
# Long enough not to trip a plausible credential-field min-length check, and
# self-describing so it can never be mistaken for a real credential.
SECRET_REF_VALIDATION_PLACEHOLDER = "elspeth-preflight-secret-placeholder"


_DEFERRED_SECRET_VALUE_VALIDATION: ContextVar[DeferredSecretValueValidation | None] = ContextVar(
    "deferred_secret_value_validation", default=None
)


@contextmanager
def deferred_secret_value_validation(context: DeferredSecretValueValidation) -> Iterator[None]:
    if type(context) is not DeferredSecretValueValidation:
        raise TypeError("Deferred secret validation requires its owned context")
    token = _DEFERRED_SECRET_VALUE_VALIDATION.set(context)
    try:
        yield
    finally:
        _DEFERRED_SECRET_VALUE_VALIDATION.reset(token)


def is_deferred_secret_value(value: object) -> bool:
    return (
        type(_DEFERRED_SECRET_VALUE_VALIDATION.get()) is DeferredSecretValueValidation
        and type(value) is str
        and value == SECRET_REF_VALIDATION_PLACEHOLDER
    )


def refuse_deferred_secret_validation_in_run() -> None:
    if _DEFERRED_SECRET_VALUE_VALIDATION.get() is not None:
        raise FrameworkBugError("A run cannot start during deferred secret validation")


def redact_secret_refs_for_validation(config: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``config`` with every wired ``{secret_ref: NAME}``
    marker replaced by :data:`SECRET_REF_VALIDATION_PLACEHOLDER`.

    For validation paths that run without a secret resolver. An unresolved
    marker is *valid wiring*, not a config error — but plugin config models
    type credential fields as ``str`` (e.g. OpenRouter ``api_key: str``), so an
    unsubstituted marker dict fails instantiation with "Input should be a valid
    string". Substituting a placeholder lets such a path validate pipeline
    *structure* without the real secret. The original ``config`` is not mutated;
    the caller serialises this copy for the settings loader only.
    """
    result = deepcopy(config)
    _walk_redact(result)
    return result


@trust_boundary(
    tier=3,
    source="one node of a deep-copied web-authored config tree — an untyped value ELSPETH does not own",
    source_param="obj",
    suppresses=("R5",),
    invariant=(
        "replaces wired secret-ref markers with the validation placeholder inside recognized "
        "Mapping/list shapes and leaves every other node untouched; never raises on malformed input"
    ),
    non_raising=True,
)
def _walk_redact(obj: Any) -> None:
    """Recursively replace ``{secret_ref: NAME}`` markers with the placeholder.

    Mirrors :func:`_walk`'s traversal. After ``deepcopy`` every Mapping is a
    plain ``dict``, so in-place ``obj[key] = ...`` assignment is safe.
    """
    if isinstance(obj, Mapping):
        for key in list(obj.keys()):
            if parse_secret_ref_marker(obj[key]) is not None:
                obj[key] = SECRET_REF_VALIDATION_PLACEHOLDER  # type: ignore[index]  # safe: deepcopy produces dict
            else:
                _walk_redact(obj[key])
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if parse_secret_ref_marker(item) is not None:
                obj[i] = SECRET_REF_VALIDATION_PLACEHOLDER
            else:
                _walk_redact(item)


@trust_boundary(
    tier=3,
    source="one node of a web-authored or YAML-authored config tree — an untyped value ELSPETH does not own",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "returns the declared secret name only for an exact ${NAME} string whose NAME is in the "
        "caller-supplied inventory; every other value returns None; never raises on malformed input"
    ),
    non_raising=True,
)
def _is_secret_env_ref(value: Any, env_ref_names: Collection[str]) -> str | None:
    """If value is an exact ${NAME} string for a declared secret, return NAME."""
    if not isinstance(value, str) or not env_ref_names:
        return None
    match = _EXACT_ENV_VAR_REF_PATTERN.fullmatch(value)
    if match is None:
        return None
    ref_name = match.group(1)
    if ref_name in env_ref_names:
        return ref_name
    return None


def secret_env_ref_name(value: Any, env_ref_names: Collection[str]) -> str | None:
    """Return a declared secret name from an exact env marker, if present."""
    return _is_secret_env_ref(value, env_ref_names)


def is_secret_ref_marker(value: Any) -> bool:
    """Return True when value is exactly a wired ``{"secret_ref": NAME}`` marker."""
    return parse_secret_ref_marker(value) is not None


@trust_boundary(
    tier=3,
    source="one node of a web-authored or YAML-authored config tree — an untyped value ELSPETH does not own",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "returns True only for an exact secret-ref marker mapping or a declared exact ${NAME} string; "
        "every other shape returns False; never raises on malformed input"
    ),
    non_raising=True,
)
def is_wired_secret_value(value: Any, env_ref_names: Collection[str] = frozenset()) -> bool:
    """Return True when value uses an approved deferred-secret syntax.

    Valid wired forms are:
    - ``{"secret_ref": "NAME"}``
    - exact ``${NAME}`` / ``${NAME:-default}`` strings where NAME is present
      in the caller-provided secret inventory.
    """
    if is_secret_ref_marker(value):
        return True
    if isinstance(value, str):
        return _is_secret_env_ref(value, env_ref_names) is not None
    return False


def collect_credential_field_violations(
    options: Any,
    env_ref_names: Collection[str] = frozenset(),
    *,
    additional_credential_fields: Collection[str] = frozenset(),
) -> list[str]:
    """Return credential-bearing field names that contain literal strings.

    The returned list intentionally names fields only, never values. It uses
    the same field-name predicate as runtime fingerprinting, and treats only
    deferred-secret markers as provisioned. Missing, empty, ``None``, and
    non-string values are left for plugin config validation to classify.
    Callers may pass plugin-specific exact field names, such as the database
    sink's whole-DSN ``url`` field.
    """
    credential_exact = frozenset(field.lower() for field in additional_credential_fields)
    return _collect_credential_field_violations(
        options,
        env_ref_names,
        credential_exact,
    )


@trust_boundary(
    tier=3,
    source=(
        "a raw plugin-options tree from a pipeline author's settings YAML or a web-authored config "
        "dict — an untyped value ELSPETH does not own"
    ),
    source_param="options",
    suppresses=("R5",),
    invariant=(
        "returns the credential field names holding literal strings; unrecognized shapes and non-str "
        "keys are skipped, never coerced; never raises on malformed input"
    ),
    non_raising=True,
)
def _collect_credential_field_violations(
    options: Any,
    env_ref_names: Collection[str],
    additional_credential_fields: Collection[str],
) -> list[str]:
    violations: list[str] = []
    if isinstance(options, Mapping):
        if is_secret_ref_marker(options):
            return violations
        for key, value in options.items():
            if isinstance(key, str) and _field_allows_secret_ref(key, additional_credential_fields):
                if is_wired_secret_value(value, env_ref_names):
                    continue
                if value is None or value == "":
                    continue
                if isinstance(value, str):
                    violations.append(key)
                    continue
                continue
            violations.extend(_collect_credential_field_violations(value, env_ref_names, additional_credential_fields))
    elif isinstance(options, (list, tuple)):
        for item in options:
            violations.extend(_collect_credential_field_violations(item, env_ref_names, additional_credential_fields))
    return violations


def collect_disallowed_secret_ref_markers(
    options: Any,
    env_ref_names: Collection[str] = frozenset(),
    *,
    additional_allowed_fields: Collection[str] = frozenset(),
    emitted_option_values: Iterable[EmittedOptionValue],
) -> list[SecretRefPlacementViolation]:
    """Return secret-ref markers placed outside credential-bearing fields.

    The returned objects name field paths and secret names only. They never
    include secret values. A marker is allowed when its immediate containing
    field is credential-bearing according to ``is_secret_field`` or is listed in
    ``additional_allowed_fields`` by the caller for plugin-specific credentials
    such as the database sink's whole-DSN ``url`` field.

    A marker is never allowed inside an option the plugin declares as written
    to output, whatever its own key is. ``emitted_option_values`` holds the
    :class:`~elspeth.contracts.emitted_option.EmittedOptionValue` entries for
    these ``options``: the options the plugin declares as written to output. It is required, so a caller states which emitted
    options apply rather than inheriting an empty default. Pass an empty tuple
    only for a plugin that declares no emitted options: a transform without a
    config model can still declare output-naming entries.
    """
    allowed_exact = frozenset(field.lower() for field in additional_allowed_fields)
    # DERIVED from the single marker-walk authority; the placement decision
    # is a filter over its sites, never a second traversal.
    violations = [
        SecretRefPlacementViolation(field_path=site.field_path, secret_name=site.secret_name)
        for site in collect_secret_ref_marker_sites(options, env_ref_names)
        if not _field_allows_secret_ref(site.field_name, allowed_exact)
    ]
    # Each emitted option's value is walked by the same site walker. A site
    # whose own key is not credential-shaped is already refused above under
    # the whole-options walk, so only the sites the key rule admitted are
    # added. A site at the option itself is judged by the key it was written
    # under. An option declared through more than one union member is walked
    # once per member, so repeated refusals are dropped.
    emitted_violations = [
        SecretRefPlacementViolation(
            field_path=f"{entry.path}.{site.field_path}" if site.field_name else entry.path,
            secret_name=site.secret_name,
            emitted_reason=entry.reason,
        )
        for entry in emitted_option_values
        for site in collect_secret_ref_marker_sites(entry.value, env_ref_names)
        if _field_allows_secret_ref(site.field_name or entry.authored_key, allowed_exact)
    ]
    violations.extend(dict.fromkeys(emitted_violations))
    return violations


def _field_allows_secret_ref(field_name: str, additional_allowed_fields: Collection[str]) -> bool:
    return is_secret_field(field_name) or field_name.lower() in additional_allowed_fields


def collect_secret_ref_marker_sites(
    options: Any,
    env_ref_names: Collection[str] = frozenset(),
) -> list[SecretRefMarkerSite]:
    """Return every wired deferred-secret use with its dotted option path.

    Unlike ``collect_disallowed_secret_ref_markers`` this collects ALL
    marker and exact-``${NAME}`` env-ref sites, not just misplaced ones —
    it feeds the secret-wiring authorization gate (elspeth-f3c1aafd25),
    which must adjudicate every secret→destination pairing however the
    marker entered the composition. Names and paths only, never values.
    """
    sites: list[SecretRefMarkerSite] = []
    _collect_secret_ref_marker_sites(options, env_ref_names, path=(), sites=sites)
    return sites


@trust_boundary(
    tier=3,
    source=("one node of a raw web-authored or YAML-authored config tree — an untyped value ELSPETH does not own"),
    source_param="obj",
    suppresses=("R5",),
    invariant=(
        "appends a site record for every wired marker or declared env ref and recurses through "
        "recognized Mapping/list/tuple shapes; unrecognized nodes are skipped; never raises on "
        "malformed input"
    ),
    non_raising=True,
)
def _collect_secret_ref_marker_sites(
    obj: Any,
    env_ref_names: Collection[str],
    *,
    path: tuple[str, ...],
    sites: list[SecretRefMarkerSite],
) -> None:
    marker = parse_secret_ref_marker(obj)
    ref_name = marker[0] if marker is not None else _is_secret_env_ref(obj, env_ref_names)
    if ref_name is not None:
        sites.append(
            SecretRefMarkerSite(
                field_path=".".join(path) if path else "<root>",
                field_name=path[-1] if path else "",
                secret_name=ref_name,
            )
        )
        return

    if isinstance(obj, Mapping):
        for key, value in obj.items():
            next_path = (*path, key) if isinstance(key, str) else (*path, f"<{type(key).__name__}>")
            _collect_secret_ref_marker_sites(value, env_ref_names, path=next_path, sites=sites)
    elif isinstance(obj, (list, tuple)):
        for index, item in enumerate(obj):
            _collect_secret_ref_marker_sites(item, env_ref_names, path=(*path, f"[{index}]"), sites=sites)


@trust_boundary(
    tier=3,
    source=("one node of a deep-copied web-authored config tree being resolved — an untyped value ELSPETH does not own"),
    source_param="obj",
    suppresses=("R5",),
    invariant=(
        "resolves wired markers in-place inside recognized Mapping/list shapes; unresolvable refs are "
        "accumulated in `missing` for the caller's SecretResolutionError; unrecognized nodes are left "
        "untouched; never raises on malformed input"
    ),
    non_raising=True,
)
def _walk(
    obj: Any,
    resolver: WebSecretResolver,
    user_id: str,
    resolutions: list[ResolvedSecret],
    missing: list[str],
    env_ref_names: Collection[str],
) -> None:
    """Recursively walk and replace secret refs in-place.

    Uses Mapping for isinstance checks to cover dict, MappingProxyType,
    OrderedDict, etc. After deepcopy(), MappingProxyType becomes dict,
    so in-place mutation via obj[key] is safe at runtime.
    """
    if isinstance(obj, Mapping):
        for key in list(obj.keys()):
            marker = parse_secret_ref_marker(obj[key])
            ref_name = marker[0] if marker is not None else _is_secret_env_ref(obj[key], env_ref_names)
            if ref_name is not None:
                resolved = _resolve_marker(resolver, user_id, ref_name, None if marker is None else marker[1])
                if resolved is None:
                    missing.append(ref_name)
                else:
                    obj[key] = resolved.value  # type: ignore[index]  # safe: deepcopy produces dict
                    resolutions.append(resolved)
            else:
                _walk(obj[key], resolver, user_id, resolutions, missing, env_ref_names)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            marker = parse_secret_ref_marker(item)
            ref_name = marker[0] if marker is not None else _is_secret_env_ref(item, env_ref_names)
            if ref_name is not None:
                resolved = _resolve_marker(resolver, user_id, ref_name, None if marker is None else marker[1])
                if resolved is None:
                    missing.append(ref_name)
                else:
                    obj[i] = resolved.value
                    resolutions.append(resolved)
            else:
                _walk(item, resolver, user_id, resolutions, missing, env_ref_names)


def _resolve_marker(
    resolver: WebSecretResolver,
    user_id: str,
    name: str,
    scope: SecretScope | None,
) -> ResolvedSecret | None:
    if scope is None:
        return resolver.resolve(user_id, name)
    # ADR-032: nominal admission against the owned ABC, never the
    # runtime_checkable Protocol (structural — an impostor would pass).
    if not isinstance(resolver, ScopedSecretResolverContract):
        raise TypeError("Scoped secret marker requires a resolver inheriting ScopedSecretResolverContract")
    return resolver.resolve_scoped(user_id, name, scope)
