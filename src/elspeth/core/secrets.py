"""Secret resolution helpers — tree-walk and error types.

Layer: L1 (core). Imports from L0 (contracts) only.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from typing import TYPE_CHECKING, Any, Literal

from elspeth.contracts import credential_material as _credential_material
from elspeth.contracts.emitted_option import EmittedOptionValue
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    DeferredSecretValueValidation,
    DocumentPathSegment,
    FingerprintKeyMissingError,
    NamedListEntry,
    OptionSecretReference,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretDecryptionError,
    SecretRefMarkerSite,
    SecretRefPlacementViolation,
    SecretScope,
    WebSecretResolver,
)
from elspeth.contracts.trust_boundary import trust_boundary

if TYPE_CHECKING:
    from elspeth.core.security.secret_audit import SecretAccessRecorder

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


class AdmittedSecretSiteMismatch(ValueError):
    """An admitted position is missing, or no longer holds the reference it was admitted with.

    Resolution fails closed: the run never falls back to resolving anything
    it finds elsewhere. The message names the position only, never a value.
    """

    def __init__(self, path: tuple[DocumentPathSegment, ...]) -> None:
        self.document_path = path
        super().__init__(f"Admitted secret position does not hold its admitted reference: {document_path_text(path)}")


def resolve_secret_refs(
    config: dict[str, Any],
    resolver: WebSecretResolver,
    user_id: str,
    *,
    sites: AdmittedSecretSites,
    recorder: SecretAccessRecorder,
) -> tuple[dict[str, Any], list[ResolvedSecret]]:
    """Resolve secrets at the admitted positions of a generated pipeline document, and nowhere else.

    Each admitted site names one exact position, the secret, its requested
    scope and its written form (a ``{secret_ref: NAME}`` mapping or an exact
    ``${NAME}`` string). The value at that position must be exactly that
    reference, or resolution fails closed with ``AdmittedSecretSiteMismatch``.
    A reference anywhere else in the document, whatever its name, stays the
    literal data the author wrote: this function never searches the document.

    Returns (resolved_config, list_of_resolutions).
    Raises SecretResolutionError listing ALL missing refs (not one at a time).
    The returned config is a deep copy — the original is not mutated.
    """
    result = deepcopy(config)
    resolutions: list[ResolvedSecret] = []
    missing: list[str] = []
    from elspeth.contracts.audit import SecretDeclaration

    # Verify every admitted position before beginning any access.
    # A malformed document is refused without creating records for lookups that
    # never started.
    replace_at_admitted_sites(result, sites, lambda _site, _held: None)

    def resolve(site: AdmittedSecretSite, _held: object) -> str | None:
        if isinstance(resolver, ScopedSecretResolverContract) and not resolver.declares_ref(
            user_id, site.secret_name, site.requested_scope
        ):
            missing.append(site.secret_name)
            return None
        attempt = recorder.begin(SecretDeclaration(env_var_name=site.secret_name, source=None, principal_id=user_id))
        try:
            resolved = _resolve_marker(resolver, user_id, site.secret_name, site.requested_scope)
        except (FingerprintKeyMissingError, SecretDecryptionError):
            attempt.failure("invalid_response", source=None)
            missing.append(site.secret_name)
            return None
        except Exception:
            attempt.failure("invalid_response", source=None)
            raise
        if resolved is None:
            attempt.failure("not_found", source=None)
            missing.append(site.secret_name)
            return None
        if resolved.scope == "org":
            attempt.failure("invalid_response", source=None)
            raise ValueError("Organization-scoped secret references have no configured store")
        source: Literal["user", "env"] = "user" if resolved.scope == "user" else "env"
        attempt.success(source=source, fingerprint=resolved.fingerprint)
        resolutions.append(resolved)
        return resolved.value

    replace_at_admitted_sites(result, sites, resolve)
    if missing:
        raise SecretResolutionError(missing)
    return result, resolutions


def admitted_env_reference_as_marker(site: AdmittedSecretSite, _held: object) -> dict[str, str] | None:
    """The replacement that writes an admitted ``${NAME}`` site as the equivalent marker mapping.

    Applied with ``replace_at_admitted_sites``, it leaves an exact ``${NAME}``
    string only at positions that were never admitted, so a check run over
    the document with no names treats each as the literal text it is: the
    check becomes position aware without searching for names.
    """
    if site.form == "env":
        return {"secret_ref": site.secret_name}
    return None


def exact_env_reference_as_marker(site: AdmittedSecretSite, held: object) -> dict[str, str] | None:
    """As ``admitted_env_reference_as_marker``, but only for exactly ``${NAME}``.

    A string with fallback text (``${NAME:-text}``) is not a deferred secret a
    run can pin, so it stays the literal text it is.
    """
    if held != "${" + site.secret_name + "}":
        return None
    return admitted_env_reference_as_marker(site, held)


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


def deferred_secret_names() -> frozenset[str]:
    """The secret names the active deferred validation was given; none outside one."""
    context = _DEFERRED_SECRET_VALUE_VALIDATION.get()
    return frozenset() if context is None else context.secret_names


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
    return [reference.marker_site() for reference in collect_option_secret_references(options, env_ref_names)]


def collect_option_secret_references(
    options: Any,
    env_ref_names: Collection[str] = frozenset(),
) -> list[OptionSecretReference]:
    """Return every wired deferred-secret use in an options tree, with typed paths.

    The single marker-walk authority: ``collect_secret_ref_marker_sites``,
    the placement check and secret-site admission all derive from it. Names
    and paths only, never values.
    """
    references: list[OptionSecretReference] = []
    _collect_secret_ref_marker_sites(options, env_ref_names, path=(), addressable=True, references=references)
    return references


def option_key_reads_as_one_step(key: str) -> bool:
    """Whether a mapping key reads back as itself in the dotted path the wiring allowlist matches.

    A key with a dot reads as nested keys, and a key spelled ``[N]`` reads as
    the list item at index ``N``: no rule can name either one alone. Admission
    and ``wire_secret_ref`` both judge option keys with this one rule.
    """
    if "." in key:
        return False
    # The renderer writes a list index as ``[N]``: ASCII decimal digits, no
    # leading zero except "0" itself. Decided without int(), which refuses a
    # long enough digit string and would make this walk raise.
    index = key[1:-1]
    spells_an_index = key[:1] == "[" and key[-1:] == "]" and index.isascii() and index.isdecimal() and (index == "0" or index[:1] != "0")
    return not spells_an_index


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
    path: tuple[str | int, ...],
    addressable: bool,
    references: list[OptionSecretReference],
) -> None:
    # A reference standing for the whole options value is never addressable:
    # its path reads as "<root>", as a top-level key of that name does.
    at_named_position = addressable and bool(path)
    marker = parse_secret_ref_marker(obj)
    if marker is not None:
        references.append(
            OptionSecretReference(
                option_path=path, addressable=at_named_position, secret_name=marker[0], requested_scope=marker[1], form="marker"
            )
        )
        return
    env_name = _is_secret_env_ref(obj, env_ref_names)
    if env_name is not None:
        references.append(
            OptionSecretReference(option_path=path, addressable=at_named_position, secret_name=env_name, requested_scope=None, form="env")
        )
        return

    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str):
                _collect_secret_ref_marker_sites(
                    value,
                    env_ref_names,
                    path=(*path, key),
                    addressable=addressable and option_key_reads_as_one_step(key),
                    references=references,
                )
            else:
                _collect_secret_ref_marker_sites(
                    value, env_ref_names, path=(*path, f"<{type(key).__name__}>"), addressable=False, references=references
                )
    elif isinstance(obj, (list, tuple)):
        for index, item in enumerate(obj):
            _collect_secret_ref_marker_sites(item, env_ref_names, path=(*path, index), addressable=addressable, references=references)


def document_path_text(path: tuple[DocumentPathSegment, ...]) -> str:
    """Render a document path for diagnostics: names and positions only, never values."""
    parts: list[str] = []
    for segment in path:
        if type(segment) is NamedListEntry:
            parts.append(f"[name={segment.name}]")
        elif type(segment) is int:
            parts.append(f"[{segment}]")
        else:
            parts.append(str(segment))
    return ".".join(parts)


AdmittedSiteReplacement = Callable[[AdmittedSecretSite, object], str | dict[str, str] | None]
"""What to write at one verified admitted site, given the site and the reference it holds; ``None`` leaves it in place."""


@trust_boundary(
    tier=3,
    source="a generated pipeline document held as raw config data (a dict at its root) — an untyped config tree ELSPETH does not own",
    source_param="document",
    suppresses=("R5",),
    invariant=(
        "visits only the admitted positions, in site order; each must exist and hold exactly the reference "
        "its site was admitted with, or AdmittedSecretSiteMismatch is raised before anything is written there; "
        "a missing step, a step of the wrong container type, or a named list entry that is absent or repeated "
        "is a mismatch, as is a document whose root is not a dict; nothing is created or defaulted; a write first "
        "replaces each container on the site's path with a shallow copy, so no value outside the admitted "
        "positions changes even where containers are shared"
    ),
    test_ref="tests/unit/core/test_resolve_secret_refs.py::test_the_admitted_site_walk_refuses_a_malformed_document_before_writing",
    test_fingerprint="dd334ba15728c3d7801a6b04d691dd831445eecac785344959c5c422ff1a6fa5",
)
def replace_at_admitted_sites(
    document: object,
    sites: AdmittedSecretSites,
    replacement: AdmittedSiteReplacement,
) -> None:
    """Verify each admitted site of ``document`` in place, and write ``replacement(site, held)`` there.

    The one walk over admitted positions: resolution and the envelope's
    position-aware checks both go through it. It never searches the
    document; it follows each site's path and fails closed with
    ``AdmittedSecretSiteMismatch`` when the position does not hold the
    reference the site was admitted with.
    """
    for site in sites.sites:
        path = site.document_path
        if type(document) is not dict:
            raise AdmittedSecretSiteMismatch(path)
        current: Any = document
        steps: list[str | int] = []
        for segment in path[:-1]:
            if type(segment) is str:
                if type(current) is not dict or segment not in current:
                    raise AdmittedSecretSiteMismatch(path)
                steps.append(segment)
                current = current[segment]
            elif type(segment) is int:
                if type(current) is not list or not 0 <= segment < len(current):
                    raise AdmittedSecretSiteMismatch(path)
                steps.append(segment)
                current = current[segment]
            elif type(segment) is NamedListEntry:
                if type(current) is not list:
                    raise AdmittedSecretSiteMismatch(path)
                matches = [
                    index
                    for index, entry in enumerate(current)
                    if type(entry) is dict and "name" in entry and entry["name"] == segment.name
                ]
                if len(matches) != 1:
                    raise AdmittedSecretSiteMismatch(path)
                steps.append(matches[0])
                current = current[matches[0]]
            else:
                raise AdmittedSecretSiteMismatch(path)
        last = path[-1]
        if type(last) is str:
            if type(current) is not dict or last not in current:
                raise AdmittedSecretSiteMismatch(path)
        elif type(last) is int:
            if type(current) is not list or not 0 <= last < len(current):
                raise AdmittedSecretSiteMismatch(path)
        else:
            raise AdmittedSecretSiteMismatch(path)
        held = current[last]
        if not _holds_admitted_reference(held, site):
            raise AdmittedSecretSiteMismatch(path)
        value = replacement(site, held)
        if value is None:
            continue
        # Detach the path before writing: a container shared with another
        # position is copied here, so only this position changes.
        container: Any = document
        for step in steps:
            container[step] = copy(container[step])
            container = container[step]
        container[last] = value


@trust_boundary(
    tier=3,
    source="the value found at an admitted position of a generated pipeline document — untyped config data",
    source_param="value",
    suppresses=("R5",),
    invariant="returns True only when the value is exactly the reference the site was admitted with; never raises",
    non_raising=True,
)
def _holds_admitted_reference(value: Any, site: AdmittedSecretSite) -> bool:
    if site.form == "marker":
        return parse_secret_ref_marker(value) == (site.secret_name, site.requested_scope)
    if type(value) is not str:
        return False
    match = _EXACT_ENV_VAR_REF_PATTERN.fullmatch(value)
    return match is not None and match.group(1) == site.secret_name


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
