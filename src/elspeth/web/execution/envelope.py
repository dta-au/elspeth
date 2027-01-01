"""Server-only durable execution inputs and fail-closed recovery admission.

Secret fingerprints identify the admitted value version. The current secret
store cannot retrieve historical versions: a rotation therefore refuses
recovery. Verified plaintext lives only in the returned in-memory resolver.
"""

from __future__ import annotations

import hashlib
import json
import platform
import sys
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import distributions
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from elspeth.contracts.aws_s3 import S3ProfiledAuditIdentities
from elspeth.contracts.aws_textract import TextractProfiledAuditIdentities
from elspeth.contracts.blobs_inline import BlobContentResolutionError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import declared_json
from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    FingerprintKeyMissingError,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretDecryptionError,
    SecretInventoryItem,
    SecretScope,
    WebSecretResolver,
)
from elspeth.core.blobs_inline import _discover_blob_content_refs
from elspeth.core.secrets import (
    AdmittedSecretSiteMismatch,
    SecretResolutionError,
    admitted_env_reference_as_marker,
    collect_credential_field_violations,
    replace_at_admitted_sites,
    resolve_secret_refs,
)
from elspeth.plugins.sources.blob_rows import BlobRowsEntry
from elspeth.web.execution._validation_materialization import _runtime_config_plugin_nodes
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.retained_inputs import RetainedInputUnavailable, RetainedRunInput, verify_retained_input
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.secrets.ref_policy import plugin_secret_config_paths

if TYPE_CHECKING:
    from elspeth.core.security.secret_audit import SecretAccessRecorder


class EnvelopeRecoveryReason(StrEnum):
    INVALID_ENVELOPE = "invalid_execution_envelope"
    PRINCIPAL_CHANGED = "admitted_principal_changed"
    POLICY_CHANGED = "admitted_policy_changed"
    BINDING_CHANGED = "admitted_binding_changed"
    IMPLEMENTATION_CHANGED = "implementation_changed"
    DEPLOYMENT_CHANGED = "deployment_generation_changed"
    SECRET_VERSION_UNAVAILABLE = "secret_version_unavailable"
    SECRET_VERSION_CHANGED = "secret_version_changed"
    LITERAL_CREDENTIAL = "literal_credential_not_durable"
    ENVIRONMENT_REFERENCE = "environment_reference_not_durable"
    SOURCE_UNAVAILABLE = "retained_source_unavailable"
    RUNTIME_CHANGED = "runtime_changed"
    SCHEMA_INCOMPATIBLE = "schema_incompatible"
    PROTOCOL_INCOMPATIBLE = "coordination_protocol_incompatible"
    AUTOMATIC_RECOVERY_INELIGIBLE = "automatic_recovery_ineligible"


class ExecutionEnvelopeRefused(ValueError):
    def __init__(self, reason: EnvelopeRecoveryReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class LiteralCredentialEnvelopeRefused(ExecutionEnvelopeRefused):
    """Pipeline content contains a literal credential that cannot be retained."""

    def __init__(self) -> None:
        super().__init__(EnvelopeRecoveryReason.LITERAL_CREDENTIAL)


class EnvironmentReferenceEnvelopeRefused(ExecutionEnvelopeRefused):
    """Pipeline content contains an environment reference that cannot be retained."""

    def __init__(self) -> None:
        super().__init__(EnvelopeRecoveryReason.ENVIRONMENT_REFERENCE)


class SecretVersionReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    requested_scope: SecretScope | None
    scope: SecretScope
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class ExecutionBlobReference:
    """A closed executable reference slot, excluding all content bytes."""

    blob_id: UUID
    content_hash: str
    expected_size_bytes: int | None
    field_path: str
    kind: Literal["inline_content", "blob_rows"]
    filename: str | None = None
    mime_type: str | None = None


@dataclass(frozen=True, slots=True)
class RetainedBlobInput:
    reference: ExecutionBlobReference
    retained: RetainedRunInput
    size_bytes: int
    filename: str
    mime_type: str


EXECUTION_INPUT_SCHEMA_VERSION: Literal[2] = 2
"""The one version of the execution-input row and its envelope payload.

Version 2 records the admitted secret sites in place of the principal's
secret names. A row or payload of any other version is refused as
SCHEMA_INCOMPATIBLE before its payload is parsed: an envelope is never read in
a second format.
"""


class _EnvelopeVersion(BaseModel):
    """Only the payload's version, read before anything else in it."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    schema_version: int


def _parse_envelope_payload(serialized: str) -> _EnvelopePayload:
    """Refuse any other payload version before parsing the payload itself."""
    try:
        version = _EnvelopeVersion.model_validate_json(serialized).schema_version
    except ValidationError:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
    if version != EXECUTION_INPUT_SCHEMA_VERSION:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE)
    try:
        return _EnvelopePayload.model_validate_json(serialized)
    except ValidationError:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None


class _EnvelopePayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[2] = EXECUTION_INPUT_SCHEMA_VERSION
    user_id: str | None
    auth_provider_type: str | None
    implementation_fingerprint: str
    deployment_generation: str
    plugin_snapshot: PluginAvailabilitySnapshot
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None
    executable_config: dict[str, JsonValue]
    audit_safe_config: dict[str, JsonValue]
    profiled_s3_audit_identities: S3ProfiledAuditIdentities
    profiled_textract_audit_identities: TextractProfiledAuditIdentities
    secret_versions: tuple[SecretVersionReference, ...]
    admitted_secret_sites: AdmittedSecretSites | None
    # The secret wiring allowlist the admitted sites were judged under. A run
    # restores only under the same allowlist.
    secret_wiring_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    retained_inputs: tuple[RetainedRunInput, ...]
    openrouter_catalog_sha256: str | None
    openrouter_catalog_source: Literal["live", "bundled"] | None
    blob_inputs: tuple[RetainedBlobInput, ...]


@dataclass(frozen=True, slots=True)
class ExecutionEnvelope:
    """Immutable serialized server-only configuration, never an export DTO."""

    serialized: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.serialized.encode()).hexdigest()

    def to_json(self) -> str:
        return self.serialized


@dataclass(frozen=True, slots=True)
class CancelledExecutionEnvelope:
    """Admission evidence for cancellation; never executable settings."""

    audit_safe_config: Mapping[str, Any]
    plugin_snapshot: PluginAvailabilitySnapshot
    user_id: str | None
    auth_provider_type: str | None
    openrouter_catalog_sha256: str
    openrouter_catalog_source: Literal["live", "bundled"]
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None

    def __post_init__(self) -> None:
        freeze_fields(self, "audit_safe_config")


def read_cancelled_execution_envelope(execution_input: RunExecutionInput) -> CancelledExecutionEnvelope:
    """Cancellation needs admitted identity, without resolving executable inputs.

    The row's version is read first: a row of another version is refused as
    SCHEMA_INCOMPATIBLE before its payload is parsed.
    """
    if ExecutionEnvelope(execution_input.envelope_json).digest != execution_input.canonical_input_digest:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
    if execution_input.schema_version != EXECUTION_INPUT_SCHEMA_VERSION:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE)
    payload = _parse_envelope_payload(execution_input.envelope_json)
    if payload.openrouter_catalog_sha256 is None or payload.openrouter_catalog_source is None:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
    return CancelledExecutionEnvelope(
        payload.audit_safe_config,
        payload.plugin_snapshot,
        payload.user_id,
        payload.auth_provider_type,
        payload.openrouter_catalog_sha256,
        payload.openrouter_catalog_source,
        payload.web_plugin_policy_evidence,
    )


@dataclass(frozen=True, slots=True)
class RunExecutionInput:
    """Immutable Sessions execution-input row, without database dependencies."""

    schema_version: int
    envelope_json: str
    canonical_input_digest: str
    topology_digest: str
    source_manifest_digest: str
    application_fingerprint: str
    plugin_registry_fingerprint: str
    configuration_fingerprint: str
    graph_fingerprint: str
    runtime_fingerprint: str
    implementation_fingerprint: str
    deployment_generation: str
    session_epoch: int
    landscape_epoch: int
    coordination_protocol: int
    automatic_recovery_eligible: bool


class PinnedSecretResolver(ScopedSecretResolverContract):
    """A single principal's verified versions; no fallback to mutable storage."""

    def __init__(self, user_id: str | None, values: tuple[tuple[SecretVersionReference, ResolvedSecret], ...]) -> None:
        self._user_id = user_id
        self._values = values

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        if user_id != self._user_id:
            return []
        return [SecretInventoryItem(ref.name, ref.scope, True) for ref, _ in self._values]

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        if user_id != self._user_id:
            return False
        return any(ref.name == name and ref.requested_scope == scope for ref, _ in self._values)

    def has_ref(self, user_id: str, name: str) -> bool:
        return self.resolve(user_id, name) is not None

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        if user_id != self._user_id:
            return None
        for ref, value in self._values:
            if ref.name == name and ref.requested_scope is None:
                return value
        return None

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        if user_id != self._user_id:
            return None
        for ref, value in self._values:
            if ref.name == name and ref.scope == scope:
                return value
        return None


@dataclass(frozen=True, slots=True)
class RestoredExecutionEnvelope:
    settings: FrozenRunSettings
    secret_resolver: PinnedSecretResolver
    retained_inputs: tuple[RetainedRunInput, ...]
    openrouter_catalog_sha256: str | None
    openrouter_catalog_source: Literal["live", "bundled"] | None
    blob_inputs: tuple[RetainedBlobInput, ...]
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None


class _RecordingResolver(ScopedSecretResolverContract):
    def __init__(self, resolver: WebSecretResolver | None) -> None:
        self._resolver = resolver
        self.references: list[SecretVersionReference] = []

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [] if self._resolver is None else self._resolver.list_refs(user_id)

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        resolver = self._resolver
        return isinstance(resolver, ScopedSecretResolverContract) and resolver.declares_ref(user_id, name, scope)

    def has_ref(self, user_id: str, name: str) -> bool:
        return self.resolve(user_id, name) is not None

    def _record(self, value: ResolvedSecret | None, scope: SecretScope | None) -> ResolvedSecret | None:
        if value is not None:
            reference = SecretVersionReference(name=value.name, requested_scope=scope, scope=value.scope, fingerprint=value.fingerprint)
            for previous in self.references:
                if previous.name == reference.name and previous.scope == reference.scope and previous.fingerprint != reference.fingerprint:
                    raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_CHANGED)
                if previous.name == reference.name and previous.requested_scope == scope:
                    if previous != reference:
                        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_CHANGED)
                    return value
            self.references.append(reference)
        return value

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self._record(None if self._resolver is None else self._resolver.resolve(user_id, name), None)

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        resolver: object = self._resolver
        if not isinstance(resolver, ScopedSecretResolverContract):
            return None
        return self._record(resolver.resolve_scoped(user_id, name, scope), scope)


def _validate_environment_refs(value: JsonValue) -> None:
    """Refuse any ``${...}`` text: an admitted ``${NAME}`` site has already been written as a marker."""
    if isinstance(value, dict):
        for child in value.values():
            _validate_environment_refs(child)
    elif isinstance(value, list):
        for child in value:
            _validate_environment_refs(child)
    elif isinstance(value, str) and "${" in value:
        raise EnvironmentReferenceEnvelopeRefused()


def _exact_env_reference_as_marker(site: AdmittedSecretSite, held: object) -> dict[str, str] | None:
    """Write an admitted ``${NAME}`` site as its marker; refuse one written with fallback text.

    An admitted site holds exactly ``${NAME}``. Fallback syntax (``${NAME:-text}``)
    is not a deferred secret a run can pin, so it is refused here, as before.
    """
    if site.form == "env" and held != "${" + site.secret_name + "}":
        raise EnvironmentReferenceEnvelopeRefused()
    return admitted_env_reference_as_marker(site, held)


def capture_execution_envelope(
    frozen: FrozenRunSettings,
    *,
    user_id: str | None,
    auth_provider_type: str | None,
    resolver: WebSecretResolver | None,
    implementation_fingerprint: str,
    deployment_generation: str,
    secret_wiring_hash: str,
    secret_recorder: SecretAccessRecorder,
    retained_inputs: tuple[RetainedRunInput, ...] = (),
    openrouter_catalog_sha256: str | None = None,
    openrouter_catalog_source: Literal["live", "bundled"] | None = None,
    blob_inputs: tuple[RetainedBlobInput, ...] = (),
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
) -> ExecutionEnvelope:
    """Capture admitted references and policy; never persist resolved values."""
    if user_id is None and not frozen.plugin_snapshot.is_trained_operator:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.PRINCIPAL_CHANGED)
    _verify_blob_manifest(discover_execution_blob_inputs(frozen), blob_inputs)
    executable = deep_thaw(frozen.executable_config)
    audit_safe = deep_thaw(frozen.audit_safe_config)
    sites = frozen.admitted_secret_sites
    # Both checks are position aware. Each admitted ``${NAME}`` site is first
    # written as its marker, so a ``${...}`` string left anywhere else, or a
    # credential field holding one, is the literal text it is. The authored
    # (audit-safe) document holds only the author's sites; the operator
    # profile's sites exist only in the executable document.
    authored_sites = None if sites is None else AdmittedSecretSites(tuple(site for site in sites.sites if site.origin == "authored"))
    for config, config_sites in ((executable, sites), (audit_safe, authored_sites)):
        try:
            # A separate copy: ``executable`` itself must keep each admitted
            # ``${NAME}`` for the version capture below.
            checked = deepcopy(config)
            if config_sites is not None:
                replace_at_admitted_sites(checked, config_sites, _exact_env_reference_as_marker)
        except AdmittedSecretSiteMismatch:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
        for node in _runtime_config_plugin_nodes(checked, sources_and_sinks=True):
            if collect_credential_field_violations(node.options, plugin_secret_config_paths(node.plugin_type, node.plugin)):
                raise LiteralCredentialEnvelopeRefused()
        _validate_environment_refs(checked)
    recording = _RecordingResolver(resolver)
    if sites is not None:
        try:
            # The resolved copy is deliberately discarded; only version metadata
            # crosses the durable boundary. No YAML expansion runs during capture.
            resolve_secret_refs(executable, recording, user_id or "", sites=sites, recorder=secret_recorder)
        except SecretResolutionError:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE) from None
        except AdmittedSecretSiteMismatch:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
    payload = _EnvelopePayload(
        user_id=user_id,
        auth_provider_type=auth_provider_type,
        implementation_fingerprint=implementation_fingerprint,
        deployment_generation=deployment_generation,
        plugin_snapshot=frozen.plugin_snapshot,
        web_plugin_policy_evidence=web_plugin_policy_evidence,
        executable_config=executable,
        audit_safe_config=audit_safe,
        profiled_s3_audit_identities=frozen.profiled_s3_audit_identities,
        profiled_textract_audit_identities=frozen.profiled_textract_audit_identities,
        secret_versions=tuple(sorted(recording.references, key=lambda ref: (ref.name, ref.requested_scope or ""))),
        admitted_secret_sites=sites,
        secret_wiring_hash=secret_wiring_hash,
        retained_inputs=retained_inputs,
        openrouter_catalog_sha256=openrouter_catalog_sha256,
        openrouter_catalog_source=openrouter_catalog_source,
        blob_inputs=blob_inputs,
    )
    document = payload.model_dump(mode="json")
    document["plugin_snapshot"]["available"] = sorted(
        document["plugin_snapshot"]["available"], key=lambda plugin: (plugin["kind"], plugin["name"])
    )
    return ExecutionEnvelope(declared_json(document))


def _credential_is_away(
    admitted: PluginAvailabilitySnapshot, current: PluginAvailabilitySnapshot, configured_profiles: frozenset[tuple[PluginId, str]]
) -> bool:
    """Whether the snapshots differ because a credential is missing now, and can be equal again once it is back.

    A plugin says so itself. The snapshot does not say why a profile cannot be
    used: while the operator still configures its name, its credential or a
    local package that it needs is missing, and either can come back. A name
    that is gone from the settings is a change that does not come back by itself.
    """
    usable = dict(current.usable_profile_aliases)
    lost = {
        (plugin_id, alias)
        for plugin_id, aliases in admitted.usable_profile_aliases
        for alias in aliases
        if plugin_id not in usable or alias not in usable[plugin_id]
    }
    if not lost <= configured_profiles:
        return False
    without_credential = {item.plugin_id for item in current.unavailable if item.reason is PluginUnavailableReason.CREDENTIAL_MISSING}
    return bool(lost) or not admitted.available.isdisjoint(without_credential)


def restore_execution_envelope(
    serialized: str,
    *,
    current_snapshot: PluginAvailabilitySnapshot,
    user_id: str | None,
    auth_provider_type: str | None,
    resolver: WebSecretResolver | None,
    implementation_fingerprint: str,
    deployment_generation: str,
    secret_wiring_hash: str,
    secret_recorder: SecretAccessRecorder,
    configured_profiles: frozenset[tuple[PluginId, str]] = frozenset(),
    blob_verifier: Callable[[RetainedBlobInput], None] | None = None,
) -> RestoredExecutionEnvelope:
    """Re-admit current authority and pin exact admitted credential versions."""
    payload = _parse_envelope_payload(serialized)
    admitted = payload.plugin_snapshot
    if (payload.user_id, payload.auth_provider_type) != (
        user_id,
        auth_provider_type,
    ) or admitted.principal_scope != current_snapshot.principal_scope:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.PRINCIPAL_CHANGED)
    if admitted.policy_hash != current_snapshot.policy_hash:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.POLICY_CHANGED)
    if payload.secret_wiring_hash != secret_wiring_hash:
        # The admitted sites were judged under another wiring allowlist.
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.POLICY_CHANGED)
    if admitted != current_snapshot:
        if _credential_is_away(admitted, current_snapshot, configured_profiles):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE)
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.BINDING_CHANGED)
    if payload.implementation_fingerprint != implementation_fingerprint:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED)
    if payload.deployment_generation != deployment_generation:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.DEPLOYMENT_CHANGED)
    try:
        for retained in payload.retained_inputs:
            verify_retained_input(retained)
    except RetainedInputUnavailable:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE) from None
    frozen = FrozenRunSettings(
        plugin_snapshot=admitted,
        executable_config=payload.executable_config,
        audit_safe_config=payload.audit_safe_config,
        admitted_secret_sites=payload.admitted_secret_sites,
        profiled_s3_audit_identities=payload.profiled_s3_audit_identities,
        profiled_textract_audit_identities=payload.profiled_textract_audit_identities,
    )
    _verify_blob_manifest(discover_execution_blob_inputs(frozen), payload.blob_inputs)
    if payload.blob_inputs and blob_verifier is None:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE)
    if blob_verifier is not None:
        for blob in payload.blob_inputs:
            blob_verifier(blob)
    # The version records are exactly the admitted references, one each, as
    # capture writes them: none when nothing was admitted. Anything else is
    # refused before any lookup.
    admitted_identities = (
        set()
        if payload.admitted_secret_sites is None
        else {(site.secret_name, site.requested_scope) for site in payload.admitted_secret_sites.sites}
    )
    recorded_identities = [(reference.name, reference.requested_scope) for reference in payload.secret_versions]
    if len(set(recorded_identities)) != len(recorded_identities) or set(recorded_identities) != admitted_identities:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
    pinned: list[tuple[SecretVersionReference, ResolvedSecret]] = []
    for reference in payload.secret_versions:
        if resolver is None or user_id is None:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE)
        from elspeth.contracts.audit import SecretDeclaration

        attempt = secret_recorder.begin(SecretDeclaration(env_var_name=reference.name, source=None, principal_id=user_id))
        try:
            if isinstance(resolver, ScopedSecretResolverContract):
                value = resolver.resolve_scoped(user_id, reference.name, reference.scope)
            else:
                value = resolver.resolve(user_id, reference.name)
        except FingerprintKeyMissingError:
            attempt.failure("invalid_response", source=None)
            structlog.get_logger(__name__).error(
                "secret_fingerprint_key_missing",
                occurrence_kind=secret_recorder.activity.occurrence_kind,
                principal_id=user_id,
            )
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE) from None
        except SecretDecryptionError:
            attempt.failure("invalid_response", source=None)
            structlog.get_logger(__name__).error(
                "secret_decryption_failed",
                occurrence_kind=secret_recorder.activity.occurrence_kind,
                principal_id=user_id,
            )
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE) from None
        except Exception:
            attempt.failure("invalid_response", source=None)
            raise
        if value is None:
            attempt.failure("not_found", source=None)
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE)
        if value.scope == "org":
            attempt.failure("invalid_response", source=None)
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE)
        attempt.success(source="user" if value.scope == "user" else "env", fingerprint=value.fingerprint)
        if (value.name, value.scope, value.fingerprint) != (reference.name, reference.scope, reference.fingerprint):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SECRET_VERSION_CHANGED)
        pinned.append((reference, value))
    pinned_resolver = PinnedSecretResolver(user_id, tuple(pinned))
    try:
        if payload.admitted_secret_sites is not None:
            resolve_secret_refs(
                payload.executable_config,
                pinned_resolver,
                user_id or "",
                sites=payload.admitted_secret_sites,
                recorder=secret_recorder,
            )
    except (SecretResolutionError, AdmittedSecretSiteMismatch):
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
    return RestoredExecutionEnvelope(
        settings=frozen,
        secret_resolver=pinned_resolver,
        retained_inputs=payload.retained_inputs,
        openrouter_catalog_sha256=payload.openrouter_catalog_sha256,
        openrouter_catalog_source=payload.openrouter_catalog_source,
        blob_inputs=payload.blob_inputs,
        web_plugin_policy_evidence=payload.web_plugin_policy_evidence,
    )


def runtime_implementation_fingerprint(snapshot: PluginAvailabilitySnapshot) -> str:
    """Bind actual application source, installed dependencies, and plugin IDs.

    Deployment images must remain immutable while workers are running. This
    measures shared helpers and engine code as well as individual plugin files.
    """
    digest = hashlib.sha256()
    package_root = Path(__file__).resolve().parents[2]
    for source in sorted(package_root.rglob("*.py")):
        digest.update(source.relative_to(package_root).as_posix().encode())
        digest.update(b"\0")
        digest.update(hashlib.sha256(source.read_bytes()).digest())
    dependencies = sorted((distribution.metadata["Name"], distribution.version) for distribution in distributions())
    digest.update(json.dumps(dependencies, separators=(",", ":")).encode())
    digest.update(json.dumps(sorted(map(str, snapshot.available)), separators=(",", ":")).encode())
    return digest.hexdigest()


def _digest_json(value: JsonValue) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def current_runtime_fingerprint() -> str:
    """The installed runtime that an admitted run must continue on.

    It names what can change a result: the interpreter with its own build, the
    machine type, and the C library with its version. The host's kernel, its
    name and the distribution's name are left out. They belong to the host and
    not to the installation: one image runs on hosts with different kernels,
    and a server replaced on another host continues the same work.
    """
    libc_name, libc_version = platform.libc_ver()
    return _digest_json(
        {
            "python": sys.version,
            "implementation": sys.implementation.name,
            "machine": platform.machine(),
            "libc": [libc_name, libc_version],
        }
    )


def discover_execution_blob_inputs(frozen: FrozenRunSettings) -> tuple[ExecutionBlobReference, ...]:
    """Extract inline markers and blob_rows entries from the executable tree."""
    config = deep_thaw(frozen.executable_config)
    try:
        inline = _discover_blob_content_refs(config)
    except BlobContentResolutionError:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
    references = [ExecutionBlobReference(ref.blob_id, ref.sha256, None, ref.field_path, "inline_content") for ref in inline]
    sources: list[tuple[str, JsonValue]] = []
    if "source" in config:
        sources.append(("source", config["source"]))
    if "sources" in config:
        named = config["sources"]
        if not isinstance(named, dict):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        sources.extend((f"source:{name}", source) for name, source in named.items())
    for label, source in sources:
        if not isinstance(source, dict) or "plugin" not in source or source["plugin"] != "blob_rows":
            continue
        if "options" not in source:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        options = source["options"]
        if not isinstance(options, dict) or "blobs" not in options:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        entries = options["blobs"]
        if not isinstance(entries, list) or not entries:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        for index, raw in enumerate(entries):
            try:
                entry = BlobRowsEntry.model_validate(raw)
            except ValidationError:
                raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE) from None
            references.append(
                ExecutionBlobReference(
                    UUID(entry.blob_id),
                    entry.payload_ref,
                    entry.size_bytes,
                    f"{label}.options.blobs[{index}]",
                    "blob_rows",
                    entry.filename,
                    entry.mime_type,
                )
            )
    return tuple(sorted(references, key=lambda ref: ref.field_path))


def _verify_blob_manifest(references: tuple[ExecutionBlobReference, ...], retained: tuple[RetainedBlobInput, ...]) -> None:
    if tuple(sorted((item.reference for item in retained), key=lambda ref: ref.field_path)) != references:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE)
    for blob in retained:
        ref = blob.reference
        if (
            ref.content_hash != blob.retained.content_hash
            or blob.size_bytes != blob.retained.size_bytes
            or (ref.expected_size_bytes is not None and ref.expected_size_bytes != blob.size_bytes)
            or (ref.filename is not None and ref.filename != blob.filename)
            or (ref.mime_type is not None and ref.mime_type != blob.mime_type)
        ):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE)
        try:
            verify_retained_input(blob.retained)
        except RetainedInputUnavailable:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE) from None


def _declared_source_paths(config: dict[str, JsonValue]) -> tuple[str, ...]:
    sources: list[JsonValue] = []
    if "source" in config:
        sources.append(config["source"])
    if "sources" in config:
        named = config["sources"]
        if not isinstance(named, dict):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        sources.extend(named.values())
    paths: list[str] = []
    for source in sources:
        if not isinstance(source, dict) or "options" not in source:
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        options = source["options"]
        if not isinstance(options, dict):
            raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
        if "path" in options:
            path = options["path"]
            if not isinstance(path, str):
                raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
            paths.append(path)
    return tuple(paths)


def build_run_execution_input(
    envelope: ExecutionEnvelope,
    frozen: FrozenRunSettings,
    implementation_fingerprint: str,
    deployment_generation: str,
    retained_inputs: tuple[RetainedRunInput, ...],
) -> RunExecutionInput:
    """Derive Sessions identities from actual admitted material.

    The graph/topology identity describes the declared executable pipeline.
    Engine checkpoint topology remains independently verified against the
    instantiated ExecutionGraph by the engine's normal resume admission.
    """
    from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
    from elspeth.web.coordination.contracts import WEB_COORDINATION_PROTOCOL_VERSION
    from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH

    payload = _parse_envelope_payload(envelope.to_json())
    if (
        payload.executable_config != deep_thaw(frozen.executable_config)
        or payload.audit_safe_config != deep_thaw(frozen.audit_safe_config)
        or payload.admitted_secret_sites != frozen.admitted_secret_sites
        or payload.plugin_snapshot != frozen.plugin_snapshot
        or payload.implementation_fingerprint != implementation_fingerprint
        or payload.deployment_generation != deployment_generation
        or payload.retained_inputs != retained_inputs
    ):
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
    retained_paths = {item.retained_path for item in retained_inputs}
    if not set(_declared_source_paths(payload.executable_config)).issubset(retained_paths):
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE)
    try:
        for item in retained_inputs:
            verify_retained_input(item)
    except RetainedInputUnavailable:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SOURCE_UNAVAILABLE) from None
    _verify_blob_manifest(discover_execution_blob_inputs(frozen), payload.blob_inputs)
    graph_digest = _digest_json(payload.executable_config)
    document = payload.model_dump(mode="json")
    registry_ids: list[JsonValue] = [str(plugin_id) for plugin_id in sorted(frozen.plugin_snapshot.available)]
    return RunExecutionInput(
        schema_version=EXECUTION_INPUT_SCHEMA_VERSION,
        envelope_json=envelope.to_json(),
        canonical_input_digest=envelope.digest,
        topology_digest=graph_digest,
        source_manifest_digest=_digest_json({"files": document["retained_inputs"], "blobs": document["blob_inputs"]}),
        application_fingerprint=implementation_fingerprint,
        plugin_registry_fingerprint=_digest_json(registry_ids),
        configuration_fingerprint=_digest_json({"executable": payload.executable_config, "audit": payload.audit_safe_config}),
        graph_fingerprint=graph_digest,
        runtime_fingerprint=current_runtime_fingerprint(),
        implementation_fingerprint=implementation_fingerprint,
        deployment_generation=deployment_generation,
        session_epoch=SESSION_SCHEMA_EPOCH,
        landscape_epoch=SQLITE_SCHEMA_EPOCH,
        coordination_protocol=WEB_COORDINATION_PROTOCOL_VERSION,
        automatic_recovery_eligible=True,
    )


def validate_run_execution_input(execution_input: RunExecutionInput) -> None:
    """Verify the persisted admission identities against this worker before use."""
    from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
    from elspeth.web.coordination.contracts import WEB_COORDINATION_PROTOCOL_VERSION
    from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH

    envelope = ExecutionEnvelope(execution_input.envelope_json)
    if envelope.digest != execution_input.canonical_input_digest:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
    if execution_input.schema_version != EXECUTION_INPUT_SCHEMA_VERSION or (
        execution_input.session_epoch,
        execution_input.landscape_epoch,
    ) != (
        SESSION_SCHEMA_EPOCH,
        SQLITE_SCHEMA_EPOCH,
    ):
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE)
    if execution_input.coordination_protocol != WEB_COORDINATION_PROTOCOL_VERSION:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.PROTOCOL_INCOMPATIBLE)
    if execution_input.runtime_fingerprint != current_runtime_fingerprint():
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.RUNTIME_CHANGED)
    if not execution_input.automatic_recovery_eligible:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.AUTOMATIC_RECOVERY_INELIGIBLE)
    payload = _parse_envelope_payload(envelope.to_json())
    frozen = FrozenRunSettings(
        plugin_snapshot=payload.plugin_snapshot,
        executable_config=payload.executable_config,
        audit_safe_config=payload.audit_safe_config,
        admitted_secret_sites=payload.admitted_secret_sites,
        profiled_s3_audit_identities=payload.profiled_s3_audit_identities,
        profiled_textract_audit_identities=payload.profiled_textract_audit_identities,
    )
    expected = build_run_execution_input(
        envelope,
        frozen,
        payload.implementation_fingerprint,
        payload.deployment_generation,
        payload.retained_inputs,
    )
    if execution_input != expected:
        raise ExecutionEnvelopeRefused(EnvelopeRecoveryReason.INVALID_ENVELOPE)
