"""Fail-closed secret→destination wiring authorization (elspeth-f3c1aafd25).

Adjudicated policy: deny all secret wiring by default. A wiring is authorized
only when a server-authored allowlist rule matches the exact
``(secret, component_type, plugin, option_key)`` destination; managed identity
rules omit the secret, and destinations
with a separate authored address also require its exact normalized origin.
This is deliberately
distinct from the *placement* heuristic (``ref_policy.py`` /
``is_secret_field``), which answers "may a marker sit in this field shape" —
this module answers "may THIS secret be sent to THIS destination", which no
placement heuristic can.

The allowlist is server-authored (``WebSettings.secret_wiring_allowlist``);
nothing an LLM writes through the composer tool channel can extend it, and an
absent or empty allowlist denies everything — including server-scoped and
high-sensitivity refs, which are covered structurally by exact-name matching
rather than by a separate sensitivity tier.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from elspeth.contracts.hashing import stable_hash
from elspeth.plugins.infrastructure.power_automate import PowerAutomateProtocolError, normalize_allowed_origin
from elspeth.web.validation import validate_secret_name

SecretWiringComponentType = Literal["source", "transform", "sink"]

SECRET_WIRING_COMPONENT_TYPES: tuple[SecretWiringComponentType, ...] = (
    "source",
    "transform",
    "sink",
)

_SECRET_WIRING_ADDRESS_OPTIONS: dict[tuple[str, str, str], tuple[str, bool]] = {
    ("source", "azure_blob", "sas_token"): ("account_url", True),
    ("source", "azure_blob", "client_secret"): ("account_url", True),
    ("source", "azure_blob", "use_managed_identity"): ("account_url", False),
    ("sink", "azure_blob", "sas_token"): ("account_url", True),
    ("sink", "azure_blob", "client_secret"): ("account_url", True),
    ("sink", "azure_blob", "use_managed_identity"): ("account_url", False),
}


def secret_wiring_address_option(component_type: str, plugin: str, option_key: str) -> str | None:
    """Return the authored address option bound to this credential destination."""
    destination = _SECRET_WIRING_ADDRESS_OPTIONS.get((component_type, plugin, option_key))
    return None if destination is None else destination[0]


def _normalize_secret_wiring_origin(value: str) -> str:
    """Canonical bare HTTPS origin; a DNS root dot is equivalent here."""
    try:
        return normalize_allowed_origin(
            value[:-1] if value.endswith("/") and not value.endswith("//") else value, permit_nondefault_port=True
        )
    except PowerAutomateProtocolError:
        raise ValueError(
            "secret_wiring_allowlist origin must be HTTPS with a valid host, optional port and optional single trailing slash, and no user info, wildcard, path, query or fragment"
        ) from None


@dataclass(frozen=True, slots=True)
class SecretWiringRule:
    """One server-authored authorization: this secret may reach this destination.

    ``option_key`` is the full dotted field path within the component's
    options (top-level keys are the common case; nested markers introduced
    through patch paths carry their dotted path). Matching is exact on every
    axis — no wildcards, no prefixes.
    """

    secret: str | None
    component_type: SecretWiringComponentType
    plugin: str
    option_key: str
    origin: str | None = None


@dataclass(frozen=True, slots=True)
class SecretWiringPolicy:
    """The server-authored destination allowlist, in declaration order."""

    rules: tuple[SecretWiringRule, ...]

    @property
    def canonical_hash(self) -> str:
        """Bind effective destinations without retaining secret names in evidence."""
        return stable_hash(
            {
                "schema_version": 1,
                "rules": sorted(
                    {(rule.secret, rule.component_type, rule.plugin, rule.option_key, rule.origin) for rule in self.rules},
                    key=lambda row: tuple(part or "" for part in row),
                ),
            }
        )

    def matching_rules(
        self,
        *,
        secret_name: str | None,
        component_type: str,
        plugin: str,
        option_key: str,
    ) -> tuple[SecretWiringRule, ...]:
        return tuple(
            rule
            for rule in self.rules
            if rule.secret == secret_name
            and rule.component_type == component_type
            and rule.plugin == plugin
            and rule.option_key == option_key
        )


EMPTY_SECRET_WIRING_POLICY = SecretWiringPolicy(rules=())


class SecretWiringRuleSettings(BaseModel):
    """Operator-facing settings shape for one secret-wiring allowlist rule.

    Converted immediately to the owned :class:`SecretWiringRule` via
    :func:`runtime_secret_wiring_policy` before consumption — the same
    settings→runtime split every other web plugin policy uses.
    """

    secret: str | None = None
    component_type: SecretWiringComponentType
    plugin: str
    option_key: str
    origin: str | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("secret")
    @classmethod
    def _validate_secret(cls, value: str | None) -> str | None:
        return None if value is None else validate_secret_name(value, field_name="secret_wiring_allowlist secret")

    @field_validator("plugin", "option_key")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("secret_wiring_allowlist rule fields must be non-empty")
        return value

    @field_validator("origin")
    @classmethod
    def _validate_origin(cls, value: str | None) -> str | None:
        return None if value is None else _normalize_secret_wiring_origin(value)

    @model_validator(mode="after")
    def _validate_origin_binding(self) -> Self:
        destination = _SECRET_WIRING_ADDRESS_OPTIONS.get((self.component_type, self.plugin, self.option_key))
        address_option = None if destination is None else destination[0]
        secret_required = destination is None or destination[1]
        rule = f"secret {self.secret!r}, {self.component_type} plugin '{self.plugin}', option_key '{self.option_key}'"
        if secret_required and self.secret is None:
            raise ValueError(f"secret_wiring_allowlist rule ({rule}) requires secret")
        if not secret_required and self.secret is not None:
            raise ValueError(f"secret_wiring_allowlist rule ({rule}) must omit secret")
        if address_option is not None and self.origin is None:
            raise ValueError(
                f"secret_wiring_allowlist rule ({rule}) requires origin; add origin: 'https://host' for option '{address_option}'."
            )
        if address_option is None and self.origin is not None:
            raise ValueError(f"secret_wiring_allowlist rule ({rule}) does not use an author-chosen address; remove origin.")
        return self

    @model_validator(mode="after")
    def _refuse_emitted_option_destination(self) -> Self:
        """Refuse a rule whose destination lies inside an option written to output.

        Secret placement refuses such a site whatever the allowlist says, so a
        rule for it can never authorize anything. Refusing it at settings load
        tells the operator so, instead of leaving a rule that looks effective.
        Only top-level option declarations are known without option values;
        placement also refuses sites inside nested declarations.
        """
        from elspeth.web.secrets.ref_policy import emitted_option_names_for_secret_placement

        declared = emitted_option_names_for_secret_placement(self.component_type, self.plugin)
        for option_name in sorted(declared):
            if self.option_key == option_name or self.option_key.startswith(f"{option_name}."):
                raise ValueError(
                    f"secret_wiring_allowlist rule (secret '{self.secret}', {self.component_type} plugin "
                    f"'{self.plugin}', option_key '{self.option_key}') is inside option '{option_name}', whose value "
                    f"is written to output "
                    f"({declared[option_name]}). A secret cannot be wired there; remove this rule."
                )
        return self


def runtime_secret_wiring_policy(
    rules: tuple[SecretWiringRuleSettings, ...],
) -> SecretWiringPolicy:
    """Convert validated settings rules into the owned runtime policy."""
    return SecretWiringPolicy(
        rules=tuple(
            SecretWiringRule(
                secret=rule.secret,
                component_type=rule.component_type,
                plugin=rule.plugin,
                option_key=rule.option_key,
                origin=rule.origin,
            )
            for rule in rules
        )
    )


def secret_wiring_authorization_error(
    policy: SecretWiringPolicy | None,
    *,
    secret_name: str | None,
    component_type: str,
    plugin: str,
    option_key: str,
    component_id: str | None = None,
    component_options: Mapping[str, object] | None = None,
    allow_missing_address: bool = False,
) -> str | None:
    """Return the fail-closed denial for an unauthorized wiring, or ``None``.

    ``None`` policy is the deny-by-default posture: a caller that has no
    server-authored allowlist to consult may not wire anything.
    """
    matching = (
        ()
        if policy is None
        else policy.matching_rules(secret_name=secret_name, component_type=component_type, plugin=plugin, option_key=option_key)
    )
    step = component_id if component_id is not None else component_type
    address_option = secret_wiring_address_option(component_type, plugin, option_key)
    address = component_options[address_option] if address_option and component_options and address_option in component_options else None
    try:
        normalized = _normalize_secret_wiring_origin(address.strip()) if type(address) is str else None
    except ValueError:
        normalized = None
    if address_option and normalized is None and (address is not None or (matching and not allow_missing_address)):
        return f"Secret wiring denied: step '{step}' option '{address_option}' must be a bare HTTPS address such as https://name.blob.core.windows.net."
    if not matching:
        if secret_name is None:
            return (
                f"Secret wiring denied: step '{step}' option '{option_key}' requires a matching secret_wiring_allowlist rule, "
                f'for example {{"component_type":"{component_type}","plugin":"{plugin}",'
                f'"option_key":"{option_key}","origin":"https://storage.example"}}.'
            )
        return (
            f"Secret wiring denied: secret '{secret_name}' is not authorized for "
            f"{component_type} plugin '{plugin}' option '{option_key}'. Secret wiring "
            "is deny-by-default; the deployment's server-authored "
            "secret_wiring_allowlist must contain a rule matching this exact "
            "secret/component/plugin/option destination before it can be wired."
        )
    if address_option is None:
        return None
    if address is None and allow_missing_address:
        return None
    if normalized is not None and any(rule.origin == normalized for rule in matching):
        return None
    if secret_name is None:
        return (
            f"Secret wiring denied: step '{step}' option '{option_key}' has no permitted '{address_option}' in secret_wiring_allowlist; "
            f'add a rule such as {{"component_type":"{component_type}","plugin":"{plugin}","option_key":"{option_key}","origin":"https://storage.example"}}.'
        )
    return (
        f"Secret wiring denied: step '{step}' option '{address_option}' must be a bare HTTPS origin permitted by "
        "the matching secret_wiring_allowlist rule."
    )
