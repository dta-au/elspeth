"""Secret resolution contracts — shared across CLI and web.

Layer: L0 (contracts). No upward imports.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from elspeth.contracts.literal_values import literal_values

SecretScope = Literal["user", "server", "org"]
_ALLOWED_SECRET_SCOPES = frozenset(literal_values(SecretScope))
_LOWERCASE_HEX = frozenset("0123456789abcdef")

SecretUnavailabilityReason = Literal[
    "fingerprint_resolver_not_configured",
    "env_var_not_set",
    "value_decryption_failed",
]
"""Closed-list reasons a secret is unavailable through the inventory API.

The taxonomy is deliberately structural — every value names a deployment-
or row-level failure mode that the store can decide *without inspecting
secret material*.  Free-form reason strings are forbidden: a ``Literal``
prevents any code path from interpolating env-var or candidate-secret
values into the response, mechanically enforcing the audit-hygiene
constraint that ``/api/secrets`` must not echo secret content.

When adding a reason, widen this Literal and update the relevant
``SecretInventoryItem`` producers in the same commit. Runtime admission
follows this Literal.
"""

_ALLOWED_UNAVAILABILITY_REASONS = frozenset(literal_values(SecretUnavailabilityReason))


@dataclass(frozen=True, slots=True)
class DeferredSecretValueValidation:
    """Owned authority for checks that require a deferred secret value.

    ``secret_names`` are the author's own secret names, never values. They
    decide which exact ``${NAME}`` strings name a secret at an admitted
    credential position. Without them such a string is ordinary text.
    """

    secret_names: frozenset[str] = frozenset()


def _validate_secret_scope(owner: str, scope: SecretScope) -> None:
    if scope not in _ALLOWED_SECRET_SCOPES:
        raise ValueError(f"{owner}: scope must be one of {sorted(_ALLOWED_SECRET_SCOPES)}, got {scope!r}")


def _validate_secret_fingerprint(owner: str, fingerprint: str) -> None:
    if len(fingerprint) != 64 or any(ch not in _LOWERCASE_HEX for ch in fingerprint):
        raise ValueError(f"{owner}: fingerprint must be 64-char lowercase hex, got {fingerprint!r}")


class SecretsError(Exception):
    """Base for all secrets-subsystem errors.

    Raised by stores/services and caught by the HTTP application layer
    (web/app.py exception handlers) or the pipeline resolution path
    (core/secrets.resolve_secret_refs).  Callers that want a generic
    "something about secrets went wrong" catch should target this base
    class; tests that need to discriminate failure modes should target
    the specific subclasses below.
    """


class SecretsConfigurationError(SecretsError):
    """Deployment-level misconfiguration preventing a secret operation.

    Semantically distinct from user-input errors: the operator must fix
    server configuration, not the API consumer.  HTTP handlers map this
    family to 503 Service Unavailable so clients know the request was
    well-formed and retrying won't help until configuration changes.
    """


class FingerprintKeyMissingError(SecretsConfigurationError):
    """``ELSPETH_FINGERPRINT_KEY`` is not set.

    Without the fingerprint key, audit fingerprints cannot be computed.
    Audit primacy requires the audit record to precede any persistent write
    (see the ``logging-telemetry-policy`` skill §The Primacy Test), so a
    secret write that cannot be fingerprinted must fail atomically rather
    than store an unfingerprinted row.
    """


class SecretDecryptionError(SecretsError):
    """Stored ciphertext cannot be decrypted with the current master key.

    Typical causes: master-key rotation, row corruption, or tampering.
    HTTP handlers map this to 409 Conflict — the request was well-formed
    but the stored state conflicts with current server configuration;
    the caller recovers by re-saving the secret.

    The pipeline resolution path (WebSecretService.resolve) continues to
    translate this into ``None`` so batched secret resolution treats the
    row as missing rather than propagating a 500 through run startup;
    HTTP callers see the explicit error only on direct validate/create
    endpoints where the explicit failure is actionable.
    """


@dataclass(frozen=True, slots=True)
class CreateSecretResult:
    """Outcome of a successful ``WebSecretService.set_user_secret`` call.

    Eager-fingerprint design guarantees that if this value is returned
    (rather than an exception being raised), the secret is both persisted
    AND immediately resolvable — closing the TOCTOU window that the
    prior two-step ``set_secret`` + ``has_ref`` check suffered.

    ``fingerprint`` is safe to surface — it is an HMAC digest, not the
    secret value, and is already recorded in the Landscape audit trail
    for correlation.
    """

    name: str
    scope: SecretScope
    fingerprint: str

    def __post_init__(self) -> None:
        _validate_secret_scope(type(self).__name__, self.scope)
        _validate_secret_fingerprint(type(self).__name__, self.fingerprint)


@dataclass(frozen=True, slots=True)
class ResolvedSecret:
    """A resolved secret value with provenance metadata.

    The value field carries plaintext for in-process runtime use ONLY.
    It must NEVER be persisted, logged, or returned in any API response.
    """

    name: str
    value: str
    scope: SecretScope
    fingerprint: str

    def __post_init__(self) -> None:
        _validate_secret_scope(type(self).__name__, self.scope)
        _validate_secret_fingerprint(type(self).__name__, self.fingerprint)

    def __repr__(self) -> str:
        return f"ResolvedSecret(name={self.name!r}, scope={self.scope!r}, fingerprint={self.fingerprint!r})"

    def __str__(self) -> str:
        return f"ResolvedSecret({self.name}, scope={self.scope})"


@dataclass(frozen=True, slots=True)
class SecretInventoryItem:
    """Browser-safe secret metadata — no value, no masked derivative.

    ``scope`` is narrowed to the production domain so it matches
    ``CreateSecretResult.scope`` and ``ResolvedSecret.scope``: type-checked
    callers cannot pass an invented scope value through the inventory
    without first widening this Literal and every sibling schema.

    ``reason`` carries the structural failure mode when ``available`` is
    False so an operator inspecting ``/api/secrets`` can act on the cause
    without consulting source code or runtime errors.  The biconditional
    ``available ⟺ reason is None`` is enforced in ``__post_init__``: an
    available secret with a reason is incoherent, an unavailable secret
    without a reason is the operator-hostile shape this field exists to
    eliminate.
    """

    name: str
    scope: SecretScope
    available: bool
    source_kind: str = ""
    reason: SecretUnavailabilityReason | None = None

    def __post_init__(self) -> None:
        _validate_secret_scope(type(self).__name__, self.scope)
        if self.available and self.reason is not None:
            raise ValueError(f"{type(self).__name__}: reason must be None when available=True, got {self.reason!r}")
        if not self.available and self.reason is None:
            raise ValueError(
                f"{type(self).__name__}: reason is required when available=False; "
                f"valid values are {sorted(_ALLOWED_UNAVAILABILITY_REASONS)}"
            )
        if self.reason is not None and self.reason not in _ALLOWED_UNAVAILABILITY_REASONS:
            raise ValueError(f"{type(self).__name__}: reason must be one of {sorted(_ALLOWED_UNAVAILABILITY_REASONS)}, got {self.reason!r}")


@dataclass(frozen=True, slots=True)
class SecretRefPlacementViolation:
    """A deferred secret marker appeared outside a credential-bearing field.

    ``emitted_reason`` is set when the marker sits inside a plugin option whose
    value is written to output (an ``EmittedToOutput`` declaration). It carries
    that declaration's reason, so the refusal can say why the field is not a
    credential field even though its own key looks like one.
    """

    field_path: str
    secret_name: str
    emitted_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SecretRefMarkerSite:
    """One wired deferred-secret use: which secret, at which option path.

    Names and paths only — never values. Produced by
    ``collect_secret_ref_marker_sites``, the single marker-walk authority:
    the secret-wiring authorization gate (elspeth-f3c1aafd25) consumes every
    site regardless of which entry path (wire tool, patch tool,
    set_pipeline, YAML paste) introduced it, and the placement check derives
    its violations from the same walk. ``field_name`` is the immediate
    containing key (exact, not parsed back out of ``field_path`` — keys may
    contain dots); empty for a root-level marker.
    """

    field_path: str
    field_name: str
    secret_name: str


SecretReferenceForm = Literal["marker", "env"]
"""How a deferred secret is written: a ``{secret_ref: NAME}`` mapping, or an exact ``${NAME}`` string."""

SecretSiteOrigin = Literal["authored", "operator_profile"]
"""Who placed a secret reference: the pipeline's author, or operator-profile lowering on the server."""

_ALLOWED_SECRET_REFERENCE_FORMS = frozenset(literal_values(SecretReferenceForm))
_ALLOWED_SECRET_SITE_ORIGINS = frozenset(literal_values(SecretSiteOrigin))


@dataclass(frozen=True, slots=True)
class OptionSecretReference:
    """One wired deferred-secret use inside an options tree, with its typed path.

    ``option_path`` steps are mapping keys (``str``) and list indexes
    (``int``). ``addressable`` is False when a step is a non-string mapping
    key, which no generated document position can name, or a string key
    the dotted ``field_path`` the wiring allowlist matches cannot tell apart
    from another path (one containing a dot reads as nested keys, one spelled
    ``[N]`` as a list item), or the whole options value, whose path reads as
    ``<root>``; admission refuses such a reference rather than guess where it
    lands.
    """

    option_path: tuple[str | int, ...]
    addressable: bool
    secret_name: str
    requested_scope: SecretScope | None
    form: SecretReferenceForm

    @property
    def field_path(self) -> str:
        """The dotted path the wiring allowlist and placement messages match (``[i]`` for list steps)."""
        if not self.option_path:
            return "<root>"
        return ".".join(self._display_steps())

    @property
    def field_name(self) -> str:
        """The immediate containing key, exact (``[i]`` for a list item); empty for a root-level reference."""
        if not self.option_path:
            return ""
        return self._display_steps()[-1]

    def _display_steps(self) -> tuple[str, ...]:
        return tuple(step if isinstance(step, str) else f"[{step}]" for step in self.option_path)

    def marker_site(self) -> SecretRefMarkerSite:
        return SecretRefMarkerSite(field_path=self.field_path, field_name=self.field_name, secret_name=self.secret_name)


@dataclass(frozen=True, slots=True)
class NamedListEntry:
    """A document path step into a list: the one element whose ``name`` key equals ``name``.

    Node sections of a generated pipeline document (``transforms``,
    ``aggregations``, ``collectors``) are lists filtered by node type, so a
    position in the composer's node list is not a position in the document.
    A site names its node, never an index.
    """

    name: str

    def __post_init__(self) -> None:
        if type(self.name) is not str or not self.name:
            raise ValueError("NamedListEntry.name must be a non-empty string")


DocumentPathSegment = str | int | NamedListEntry
"""One step of a path in a generated pipeline document: a mapping key, a list index, or a named list entry."""


def _document_segment_sort_key(segment: DocumentPathSegment) -> tuple[int, str, int]:
    if type(segment) is str:
        return (0, segment, 0)
    if type(segment) is int:
        return (1, "", segment)
    if type(segment) is NamedListEntry:
        return (2, segment.name, 0)
    raise TypeError(f"Unsupported document path segment type {type(segment).__name__}")


@dataclass(frozen=True, slots=True)
class AdmittedSecretSite:
    """One position in a generated pipeline document where a secret may be resolved.

    Names, paths and forms only, never values. A site is admitted when the
    secret evidence gate accepted the reference at that exact option of that
    exact component; nothing elsewhere in the document is ever resolved.
    """

    document_path: tuple[DocumentPathSegment, ...]
    secret_name: str
    requested_scope: SecretScope | None
    form: SecretReferenceForm
    origin: SecretSiteOrigin

    def __post_init__(self) -> None:
        if type(self.document_path) is not tuple or not self.document_path:
            raise ValueError("AdmittedSecretSite.document_path must be a non-empty tuple")
        for segment in self.document_path:
            _document_segment_sort_key(segment)
        if type(self.secret_name) is not str or not self.secret_name:
            raise ValueError("AdmittedSecretSite.secret_name must be a non-empty string")
        if self.requested_scope is not None:
            _validate_secret_scope("AdmittedSecretSite", self.requested_scope)
        if self.form not in _ALLOWED_SECRET_REFERENCE_FORMS:
            raise ValueError(f"AdmittedSecretSite.form must be one of {sorted(_ALLOWED_SECRET_REFERENCE_FORMS)}")
        if self.origin not in _ALLOWED_SECRET_SITE_ORIGINS:
            raise ValueError(f"AdmittedSecretSite.origin must be one of {sorted(_ALLOWED_SECRET_SITE_ORIGINS)}")
        if self.form == "env" and self.requested_scope is not None:
            raise ValueError("An exact ${NAME} secret reference carries no requested scope")

    def sort_key(self) -> tuple[tuple[tuple[int, str, int], ...], str]:
        return (tuple(_document_segment_sort_key(segment) for segment in self.document_path), self.secret_name)


@dataclass(frozen=True, slots=True)
class AdmittedSecretSites:
    """The complete set of document positions a run may resolve secrets at.

    Held by a run's frozen settings as ``AdmittedSecretSites | None``: ``None``
    means the secret evidence gate never ran, so nothing resolves; an empty
    set means it ran and admitted nothing. Sites are kept in one canonical
    order so a serialized envelope round-trips to the same digest.
    """

    sites: tuple[AdmittedSecretSite, ...]

    def __post_init__(self) -> None:
        if type(self.sites) is not tuple:
            raise TypeError("AdmittedSecretSites.sites must be a tuple")
        for site in self.sites:
            if type(site) is not AdmittedSecretSite:
                raise TypeError("AdmittedSecretSites.sites must contain AdmittedSecretSite values")
        ordered = tuple(sorted(self.sites, key=AdmittedSecretSite.sort_key))
        paths = [site.document_path for site in ordered]
        if len(set(paths)) != len(paths):
            raise ValueError("AdmittedSecretSites admits each document position at most once")
        object.__setattr__(self, "sites", ordered)

    @property
    def secret_names(self) -> frozenset[str]:
        return frozenset(site.secret_name for site in self.sites)


@runtime_checkable
class WebSecretResolver(Protocol):
    """Protocol for web-facing secret resolution and inventory."""

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]: ...

    def has_ref(self, user_id: str, name: str) -> bool:
        """Check whether *name* is resolvable — not merely whether it exists.

        Implementations MUST return True only when all prerequisites for
        ``resolve()`` are met: the secret exists, any required encryption
        keys are available, and any deployment-level configuration (e.g.
        ELSPETH_FINGERPRINT_KEY for audit fingerprints) is present.

        Callers (pipeline validation, composer tools) treat ``has_ref()``
        as a preflight guarantee that ``resolve()`` will succeed.  If
        ``has_ref()`` returns True but ``resolve()`` later fails, the
        pipeline passes validation and fails at execution — a contract
        violation.
        """
        ...

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None: ...


@runtime_checkable
class ScopedWebSecretResolver(WebSecretResolver, Protocol):
    """Web resolver that can honour an operator-pinned credential scope."""

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None: ...


class ScopedSecretResolverContract(ABC):
    """Nominal admission anchor for scoped secret resolution (ADR-032).

    ``isinstance`` against this class is the security control at the
    scoped-marker resolution boundary (``core/secrets._resolve_marker``).
    The ``runtime_checkable`` Protocols above remain typing surface only:
    they are structural, so an impostor with a matching method name passes
    them, and since Python 3.12 they silently reject dynamic-attribute
    objects such as pydantic ``extra="allow"`` models. A real scoped
    resolver must INHERIT this class; lookalikes are not admitted.
    """

    @abstractmethod
    def list_refs(self, user_id: str) -> list[SecretInventoryItem]: ...

    @abstractmethod
    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        """Whether an owned store declares the reference before any value access."""
        ...

    @abstractmethod
    def has_ref(self, user_id: str, name: str) -> bool: ...

    @abstractmethod
    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None: ...

    @abstractmethod
    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None: ...
