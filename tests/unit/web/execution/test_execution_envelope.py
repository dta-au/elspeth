"""Durable run inputs retain authority and pin secret versions without values."""

import json
import platform
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    DocumentPathSegment,
    FingerprintKeyMissingError,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretDecryptionError,
    SecretInventoryItem,
    SecretScope,
    SecretSiteOrigin,
)
from elspeth.core.secrets import resolve_secret_refs
from elspeth.web.execution.envelope import (
    EXECUTION_INPUT_SCHEMA_VERSION,
    EnvelopeRecoveryReason,
    EnvironmentReferenceEnvelopeRefused,
    ExecutionEnvelope,
    ExecutionEnvelopeRefused,
    LiteralCredentialEnvelopeRefused,
    RetainedBlobInput,
    RunExecutionInput,
    build_run_execution_input,
    discover_execution_blob_inputs,
    read_cancelled_execution_envelope,
    validate_run_execution_input,
)
from elspeth.web.execution.envelope import (
    capture_execution_envelope as _capture_execution_envelope,
)
from elspeth.web.execution.envelope import (
    restore_execution_envelope as _restore_execution_envelope,
)
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.retained_inputs import retain_execution_inputs, retain_source_file
from elspeth.web.plugin_policy.models import PluginAvailability, PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from tests.helpers.secret_audit import recorded_secret_accesses


def capture_execution_envelope(*args: Any, **kwargs: Any) -> ExecutionEnvelope:
    with recorded_secret_accesses("web_launch") as recorder:
        kwargs["secret_recorder"] = recorder
        return _capture_execution_envelope(*args, **kwargs)


def restore_execution_envelope(*args: Any, **kwargs: Any) -> Any:
    with recorded_secret_accesses("web_launch") as recorder:
        kwargs["secret_recorder"] = recorder
        return _restore_execution_envelope(*args, **kwargs)


class SecretStore(ScopedSecretResolverContract):
    def __init__(self) -> None:
        self.secret: ResolvedSecret | None = ResolvedSecret("ACCESS", "private-runtime-material", "server", "a" * 64)

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem("ACCESS", "server", self.secret is not None)]

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return name == "ACCESS" and (scope is None or scope == "server")

    def has_ref(self, user_id: str, name: str) -> bool:
        return self.resolve(user_id, name) is not None

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        return self.secret if name == "ACCESS" else None

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        value = self.resolve(user_id, name)
        return value if value is not None and value.scope == scope else None


def marker_sites(path: tuple[DocumentPathSegment, ...], name: str, *, origin: SecretSiteOrigin = "authored") -> AdmittedSecretSites:
    return AdmittedSecretSites((AdmittedSecretSite(path, name, None, "marker", origin),))


def env_sites(path: tuple[DocumentPathSegment, ...], name: str) -> AdmittedSecretSites:
    return AdmittedSecretSites((AdmittedSecretSite(path, name, None, "env", "authored"),))


def snapshot() -> PluginAvailabilitySnapshot:
    return PluginAvailabilitySnapshot.create(
        policy_hash="b" * 64,
        principal_scope="oidc:user",
        available=frozenset({PluginId("source", "csv")}),
        unavailable=(),
        selected=(),
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="c" * 64,
    )


def test_envelope_preserves_field_mapper_labels_in_actual_generated_runtime_configs() -> None:
    from elspeth.web.composer.state import CompositionState
    from elspeth.web.composer.yaml_generator import generate_pipeline_dict
    from elspeth.web.dependencies import create_catalog_service

    state = CompositionState.from_dict(
        {
            "sources": {},
            "nodes": [
                {
                    "id": "rename_customer",
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "rows",
                    "on_success": "output",
                    "on_error": "discard",
                    "options": {"mapping": {"customer_key": "customer_id"}, "schema": {"mode": "observed"}},
                }
            ],
            "edges": [],
            "outputs": [],
            "metadata": {"name": "synthetic", "description": ""},
            "version": 1,
        }
    )
    generated = generate_pipeline_dict(state)
    assert generated["transforms"][0]["options"]["mapping"] == {"customer_key": "customer_id"}
    frozen = FrozenRunSettings(PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service()), generated, generated, None)
    before = deep_thaw(frozen.executable_config)
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="local",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    payload = json.loads(envelope.to_json())
    assert payload["executable_config"] == payload["audit_safe_config"] == before == generated
    assert deep_thaw(frozen.executable_config) == deep_thaw(frozen.audit_safe_config) == before


def test_cancellation_reads_admission_without_secret_version_or_runtime() -> None:
    store = SecretStore()
    frozen = FrozenRunSettings(
        snapshot(),
        {"api_key": {"secret_ref": "ACCESS"}},
        {"profile": {"aliases": ["safe"]}},
        marker_sites(("api_key",), "ACCESS", origin="operator_profile"),
    )
    admitted_evidence = WebPluginPolicyEvidence(
        schema_version=1,
        policy_hash=frozen.plugin_snapshot.policy_hash,
        snapshot_hash=frozen.plugin_snapshot.snapshot_hash,
        authorized_plugin_ids=("source:csv",),
        available_plugin_ids=("source:csv",),
        control_modes=(),
        selected_implementations=(),
        selected_profile_aliases=(),
        plugin_code_identities=(("source:csv", "1.0.0", "sha256:" + "a" * 16),),
        binding_generation_fingerprint=frozen.plugin_snapshot.binding_generation_fingerprint,
        decision_codes=("admitted",),
    )
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="old-image",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        openrouter_catalog_sha256="e" * 64,
        openrouter_catalog_source="bundled",
        web_plugin_policy_evidence=admitted_evidence,
    )
    execution_input = build_run_execution_input(envelope, frozen, "d" * 64, "old-image", ())
    store.secret = None
    metadata = read_cancelled_execution_envelope(replace(execution_input, runtime_fingerprint="f" * 64))
    assert deep_thaw(metadata.audit_safe_config) == {"profile": {"aliases": ["safe"]}}
    with pytest.raises(TypeError):
        metadata.audit_safe_config["profile"] = "changed"
    with pytest.raises(TypeError):
        metadata.audit_safe_config["profile"]["aliases"] = ["changed"]
    with pytest.raises(TypeError):
        metadata.audit_safe_config["profile"]["aliases"][0] = "changed"
    mutable_copy = deep_thaw(metadata.audit_safe_config)
    detached = replace(metadata, audit_safe_config=mutable_copy)
    mutable_copy["profile"]["aliases"][0] = "changed"
    assert deep_thaw(metadata.audit_safe_config) == {"profile": {"aliases": ["safe"]}}
    assert detached.audit_safe_config == metadata.audit_safe_config
    assert read_cancelled_execution_envelope(execution_input).audit_safe_config == metadata.audit_safe_config
    assert metadata.user_id == "user"
    assert metadata.openrouter_catalog_sha256 == "e" * 64
    assert metadata.web_plugin_policy_evidence == admitted_evidence
    assert "private-runtime-material" not in envelope.to_json()


def test_round_trip_pins_secret_material_in_memory_only() -> None:
    store = SecretStore()
    admitted = FrozenRunSettings(
        snapshot(),
        {"source": {"api_key": {"secret_ref": "ACCESS"}}},
        {"source": {"profile": "safe"}},
        marker_sites(("source", "api_key"), "ACCESS", origin="operator_profile"),
    )
    envelope = capture_execution_envelope(
        admitted,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    serialized = envelope.to_json()
    assert "private-runtime-material" not in serialized
    assert "a" * 64 in serialized
    restored = restore_execution_envelope(
        serialized,
        current_snapshot=snapshot(),
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert restored.settings == admitted
    store.secret = ResolvedSecret("ACCESS", "rotated-value", "server", "e" * 64)
    assert restored.settings.admitted_secret_sites is not None
    with recorded_secret_accesses() as recorder:
        config, secrets = resolve_secret_refs(
            deep_thaw(restored.settings.executable_config),
            restored.secret_resolver,
            "user",
            sites=restored.settings.admitted_secret_sites,
            recorder=recorder,
        )
    assert config["source"]["api_key"] == "private-runtime-material"
    assert secrets[0].fingerprint == "a" * 64
    assert restored.secret_resolver.resolve("other-user", "ACCESS") is None


@pytest.mark.parametrize(
    "change,reason",
    [
        ("secret", EnvelopeRecoveryReason.SECRET_VERSION_CHANGED),
        ("missing", EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE),
        ("principal", EnvelopeRecoveryReason.PRINCIPAL_CHANGED),
        ("provider", EnvelopeRecoveryReason.PRINCIPAL_CHANGED),
        ("policy", EnvelopeRecoveryReason.POLICY_CHANGED),
        ("implementation", EnvelopeRecoveryReason.IMPLEMENTATION_CHANGED),
        ("deployment", EnvelopeRecoveryReason.DEPLOYMENT_CHANGED),
        ("wiring", EnvelopeRecoveryReason.POLICY_CHANGED),
    ],
)
def test_restore_refuses_changed_admission(change: str, reason: EnvelopeRecoveryReason) -> None:
    store = SecretStore()
    admitted = FrozenRunSettings(
        snapshot(), {"api_key": {"secret_ref": "ACCESS"}}, {"api_key": {"secret_ref": "ACCESS"}}, marker_sites(("api_key",), "ACCESS")
    )
    envelope = capture_execution_envelope(
        admitted,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    if change == "secret":
        store.secret = ResolvedSecret("ACCESS", "rotated-value", "server", "e" * 64)
    elif change == "missing":
        store.secret = None
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            envelope.to_json(),
            current_snapshot=replace(snapshot(), policy_hash="f" * 64) if change == "policy" else snapshot(),
            user_id="other" if change == "principal" else "user",
            auth_provider_type="other" if change == "provider" else "oidc",
            resolver=store,
            implementation_fingerprint="f" * 64 if change == "implementation" else "d" * 64,
            deployment_generation="image-2" if change == "deployment" else "image-1",
            secret_wiring_hash="f" * 64 if change == "wiring" else EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is reason


@pytest.mark.parametrize(
    ("failure", "operator_event"),
    (
        (FingerprintKeyMissingError(), "secret_fingerprint_key_missing"),
        (SecretDecryptionError(), "secret_decryption_failed"),
    ),
)
def test_restore_classifies_owned_secret_read_failures(failure: Exception, operator_event: str) -> None:
    store = SecretStore()
    admitted = FrozenRunSettings(
        snapshot(),
        {"api_key": {"secret_ref": "ACCESS"}},
        {},
        marker_sites(("api_key",), "ACCESS", origin="operator_profile"),
    )
    envelope = capture_execution_envelope(
        admitted,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )

    class UnreadableStore(SecretStore):
        def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
            raise failure

    with recorded_secret_accesses("web_worker") as recorder, capture_logs() as logs:
        with pytest.raises(ExecutionEnvelopeRefused) as caught:
            _restore_execution_envelope(
                envelope.to_json(),
                current_snapshot=snapshot(),
                user_id="user",
                auth_provider_type="oidc",
                resolver=UnreadableStore(),
                implementation_fingerprint="d" * 64,
                deployment_generation="image-1",
                secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
                secret_recorder=recorder,
            )
        assert caught.value.reason is EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE
        assert recorder.repository is not None
        [row] = recorder.repository.get_for_occurrence(recorder.activity.occurrence_id)
        assert (row.outcome, row.failure_class) == ("failure", "invalid_response")
    assert [(entry["event"], entry["occurrence_kind"], entry["principal_id"]) for entry in logs] == [(operator_event, "web_worker", "user")]


def test_capture_does_not_record_an_undeclared_reference_name() -> None:
    undeclared = "ordinary copied value 4711"
    frozen = FrozenRunSettings(
        snapshot(),
        {"api_key": {"secret_ref": undeclared}},
        {},
        marker_sites(("api_key",), undeclared, origin="operator_profile"),
    )
    with recorded_secret_accesses("web_launch") as recorder:
        with pytest.raises(ExecutionEnvelopeRefused) as caught:
            _capture_execution_envelope(
                frozen,
                user_id="user",
                auth_provider_type="oidc",
                resolver=SecretStore(),
                implementation_fingerprint="d" * 64,
                deployment_generation="image-1",
                secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
                secret_recorder=recorder,
            )
        assert caught.value.reason is EnvelopeRecoveryReason.SECRET_VERSION_UNAVAILABLE
        assert undeclared not in str(caught.value)
        assert recorder.repository is not None
        assert recorder.repository.get_for_occurrence(recorder.activity.occurrence_id) == []


_SHIELD, _LLM = PluginId("transform", "shield"), PluginId("transform", "llm")


def _offer(*, shield: PluginUnavailableReason | None = None, aliases: tuple[str, ...] = ("house", "spare")) -> PluginAvailabilitySnapshot:
    """What a server offers: a plugin with a key of its own, and one with the operator's profiles ``aliases``."""
    away = [] if shield is None else [PluginAvailability(_SHIELD, shield)]
    if not aliases:
        away.append(PluginAvailability(_LLM, PluginUnavailableReason.PROFILE_UNAVAILABLE))
    return PluginAvailabilitySnapshot.create(
        policy_hash="b" * 64,
        principal_scope="oidc:user",
        available=frozenset({_SHIELD, _LLM} - {item.plugin_id for item in away}),
        unavailable=tuple(away),
        selected=(),
        usable_profile_aliases=((_LLM, aliases),),
        selected_profile_aliases=(),
        binding_generation_fingerprint=("c" if not away and len(aliases) == 2 else "e") * 64,
    )


_KEY_MISSING = PluginUnavailableReason.CREDENTIAL_MISSING


@pytest.mark.parametrize(
    ("admitted", "current", "configured", "reason"),
    [
        pytest.param(_offer(), _offer(shield=_KEY_MISSING), ("house", "spare"), "secret_version_unavailable", id="key-of-a-plugin"),
        pytest.param(_offer(), _offer(aliases=("spare",)), ("house", "spare"), "secret_version_unavailable", id="key-of-one-profile"),
        pytest.param(_offer(), _offer(aliases=()), ("house", "spare"), "secret_version_unavailable", id="key-of-every-profile"),
        pytest.param(_offer(), _offer(aliases=("spare",)), ("spare",), "admitted_binding_changed", id="profile-removed"),
        pytest.param(
            _offer(),
            _offer(shield=_KEY_MISSING, aliases=("spare",)),
            ("spare",),
            "admitted_binding_changed",
            id="profile-removed-and-key-away",
        ),
        pytest.param(
            _offer(),
            _offer(shield=PluginUnavailableReason.NOT_INSTALLED),
            ("house", "spare"),
            "admitted_binding_changed",
            id="plugin-not-installed",
        ),
        pytest.param(
            _offer(shield=_KEY_MISSING), _offer(), ("house", "spare"), "admitted_binding_changed", id="key-that-was-missing-at-the-start"
        ),
        pytest.param(
            _offer(shield=_KEY_MISSING, aliases=("spare",)),
            _offer(shield=_KEY_MISSING),
            ("house", "spare"),
            "admitted_binding_changed",
            id="key-missing-then-and-now",
        ),
        pytest.param(
            _offer(),
            replace(_offer(), binding_generation_fingerprint="f" * 64),
            ("house", "spare"),
            "admitted_binding_changed",
            id="replaced",
        ),
    ],
)
def test_a_missing_credential_is_told_from_a_changed_binding(
    admitted: PluginAvailabilitySnapshot, current: PluginAvailabilitySnapshot, configured: tuple[str, ...], reason: str
) -> None:
    envelope = capture_execution_envelope(
        FrozenRunSettings(admitted, {}, {}, None),
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            envelope.to_json(),
            current_snapshot=current,
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
            configured_profiles=frozenset((_LLM, alias) for alias in configured),
        )
    assert caught.value.reason == reason


def test_restore_refuses_missing_version_metadata_before_dispatch() -> None:
    store = SecretStore()
    admitted = FrozenRunSettings(
        snapshot(), {"api_key": {"secret_ref": "ACCESS"}}, {"api_key": {"secret_ref": "ACCESS"}}, marker_sites(("api_key",), "ACCESS")
    )
    envelope = capture_execution_envelope(
        admitted,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    payload = json.loads(envelope.to_json())
    payload["secret_versions"] = []
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            json.dumps(payload),
            current_snapshot=snapshot(),
            user_id="user",
            auth_provider_type="oidc",
            resolver=store,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is EnvelopeRecoveryReason.INVALID_ENVELOPE


@pytest.mark.parametrize(
    ("config", "refusal"),
    [
        pytest.param({"token": "${ACCESS}", "path": "${UNBOUND_PATH}"}, EnvironmentReferenceEnvelopeRefused, id="unbound-environment"),
        pytest.param({"token": "${ACCESS:-literal-fallback}"}, EnvironmentReferenceEnvelopeRefused, id="fallback-at-admitted-site"),
        # An admitted name at a position that was never admitted is literal text, not a reference.
        pytest.param({"token": "${ACCESS}", "note": "${ACCESS}"}, EnvironmentReferenceEnvelopeRefused, id="admitted-name-elsewhere"),
    ],
)
def test_capture_rejects_literal_credentials_and_unpinned_environment(
    config: dict[str, str], refusal: type[ExecutionEnvelopeRefused]
) -> None:
    # The executable and authored documents match, so each case is refused for
    # its own reason, never for a missing admitted position.
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        capture_execution_envelope(
            FrozenRunSettings(snapshot(), config, config, env_sites(("token",), "ACCESS")),
            user_id="user",
            auth_provider_type="oidc",
            resolver=SecretStore(),
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert type(caught.value) is refusal


@pytest.mark.parametrize(
    "config",
    (
        {"sources": {"input": {"plugin": "llm", "options": {"api_key": "literal-not-permitted"}}}},
        {"transforms": [{"name": "ask", "plugin": "llm", "options": {"api_key": "literal-not-permitted"}}]},
        {
            "sinks": {
                "main": {
                    "plugin": "database",
                    "options": {"url": "literal-not-permitted", "table": "records", "schema": {"mode": "observed"}},
                }
            }
        },
    ),
    ids=("source", "transform", "sink"),
)
def test_capture_rejects_literal_at_a_plugin_declared_path(config: dict[str, object]) -> None:
    with pytest.raises(LiteralCredentialEnvelopeRefused):
        capture_execution_envelope(
            FrozenRunSettings(snapshot(), config, config, None),
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )


def test_control_capture_accepts_the_same_documents_without_the_defect() -> None:
    config = {"token": "${ACCESS}", "path": "data.csv"}
    envelope = capture_execution_envelope(
        FrozenRunSettings(snapshot(), config, config, env_sites(("token",), "ACCESS")),
        user_id="user",
        auth_provider_type="oidc",
        resolver=SecretStore(),
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert [reference["name"] for reference in json.loads(envelope.to_json())["secret_versions"]] == ["ACCESS"]


class _CountingStore(SecretStore):
    def __init__(self) -> None:
        super().__init__()
        self.lookups: list[str] = []

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        self.lookups.append(name)
        return super().resolve(user_id, name)


@pytest.mark.parametrize("tamper", ["extra-record", "duplicate-record", "no-sites", "empty-sites"])
def test_restore_refuses_version_records_that_are_not_the_admitted_references(tamper: str) -> None:
    """Restore looks up only what admission admitted: other version records are refused before any lookup."""
    store = _CountingStore()
    admitted = FrozenRunSettings(
        snapshot(), {"api_key": {"secret_ref": "ACCESS"}}, {"api_key": {"secret_ref": "ACCESS"}}, marker_sites(("api_key",), "ACCESS")
    )
    envelope = capture_execution_envelope(
        admitted,
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    payload = json.loads(envelope.to_json())
    (record,) = payload["secret_versions"]
    if tamper == "extra-record":
        payload["secret_versions"].append({**record, "name": "OTHER"})
    elif tamper == "duplicate-record":
        payload["secret_versions"].append(dict(record))
    elif tamper == "no-sites":
        payload["admitted_secret_sites"] = None
    else:
        payload["admitted_secret_sites"] = {"sites": []}
    store.lookups.clear()
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            json.dumps(payload),
            current_snapshot=snapshot(),
            user_id="user",
            auth_provider_type="oidc",
            resolver=store,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is EnvelopeRecoveryReason.INVALID_ENVELOPE
    assert store.lookups == []


def test_capture_and_restore_each_ask_once_per_admitted_reference() -> None:
    """A same-name reference outside the admitted sites is never looked up, even though its value would be discarded."""
    store = _CountingStore()
    config = {"api_key": {"secret_ref": "ACCESS"}, "note": {"secret_ref": "ACCESS"}, "items": [{"secret_ref": "ACCESS"}]}
    envelope = capture_execution_envelope(
        FrozenRunSettings(snapshot(), config, config, marker_sites(("api_key",), "ACCESS")),
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert store.lookups == ["ACCESS"]
    store.lookups.clear()
    restored = restore_execution_envelope(
        envelope.to_json(),
        current_snapshot=snapshot(),
        user_id="user",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert store.lookups == ["ACCESS"]
    assert restored.settings.admitted_secret_sites is not None
    with recorded_secret_accesses() as recorder:
        resolved, _ = resolve_secret_refs(
            deep_thaw(restored.settings.executable_config),
            restored.secret_resolver,
            "user",
            sites=restored.settings.admitted_secret_sites,
            recorder=recorder,
        )
    assert resolved == {"api_key": "private-runtime-material", "note": {"secret_ref": "ACCESS"}, "items": [{"secret_ref": "ACCESS"}]}


def test_capture_accepts_an_exact_reference_at_its_admitted_position() -> None:
    envelope = capture_execution_envelope(
        FrozenRunSettings(snapshot(), {"api_key": "${ACCESS}"}, {"api_key": "${ACCESS}"}, env_sites(("api_key",), "ACCESS")),
        user_id="user",
        auth_provider_type="oidc",
        resolver=SecretStore(),
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert "private-runtime-material" not in envelope.to_json()
    assert json.loads(envelope.to_json())["secret_versions"][0]["name"] == "ACCESS"


class CountingStore(SecretStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        self.calls += 1
        return super().resolve(user_id, name)

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        self.calls += 1
        return super().resolve_scoped(user_id, name, scope)


def test_capture_with_no_judged_sites_asks_the_resolver_for_nothing() -> None:
    # No secret evidence was judged (``None``): nothing resolves, and no value
    # or version is read for a reference anywhere in the document, including
    # a marker outside any options and under an empty principal.
    from elspeth.web.dependencies import create_catalog_service

    store = CountingStore()
    trained = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    envelope = capture_execution_envelope(
        FrozenRunSettings(trained, {"gates": [{"name": "g", "condition": {"secret_ref": "ACCESS"}}]}, {}, None),
        user_id=None,
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert store.calls == 0
    assert json.loads(envelope.to_json())["secret_versions"] == []


def test_capture_refuses_rotation_between_scoped_and_unscoped_uses() -> None:
    class RotatingStore(SecretStore):
        def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
            value = super().resolve(user_id, name)
            self.secret = ResolvedSecret("ACCESS", "rotated-value", "server", "e" * 64)
            return value

    frozen = FrozenRunSettings(
        snapshot(),
        {
            "api_key": {"secret_ref": "ACCESS"},
            "token": {"secret_ref": "ACCESS", "secret_scope": "server"},
        },
        {
            "api_key": {"secret_ref": "ACCESS"},
            "token": {"secret_ref": "ACCESS", "secret_scope": "server"},
        },
        AdmittedSecretSites(
            (
                AdmittedSecretSite(("api_key",), "ACCESS", None, "marker", "authored"),
                AdmittedSecretSite(("token",), "ACCESS", "server", "marker", "authored"),
            )
        ),
    )
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        capture_execution_envelope(
            frozen,
            user_id="user",
            auth_provider_type="oidc",
            resolver=RotatingStore(),
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is EnvelopeRecoveryReason.SECRET_VERSION_CHANGED


def test_retained_source_and_catalog_survive_source_edit(tmp_path: Path) -> None:
    source = tmp_path / "source.csv"
    source.write_text("value\nadmitted\n")
    original = FrozenRunSettings(snapshot(), {"source": {"plugin": "csv", "options": {"path": str(source)}}}, {}, None)
    frozen, retained = retain_execution_inputs(original, root=tmp_path / "retained", source_blobs={})
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        retained_inputs=retained,
        openrouter_catalog_sha256="e" * 64,
        openrouter_catalog_source="bundled",
    )
    inputs = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", retained)
    assert inputs.canonical_input_digest == envelope.digest
    assert inputs.automatic_recovery_eligible
    source.write_text("value\nchanged\n")
    restored = restore_execution_envelope(
        envelope.to_json(),
        current_snapshot=snapshot(),
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    assert restored.openrouter_catalog_sha256 == "e" * 64
    assert restored.openrouter_catalog_source == "bundled"
    assert Path(restored.retained_inputs[0].retained_path).read_text() == "value\nadmitted\n"
    Path(restored.retained_inputs[0].retained_path).unlink()
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            envelope.to_json(),
            current_snapshot=snapshot(),
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is EnvelopeRecoveryReason.SOURCE_UNAVAILABLE


@pytest.mark.parametrize(
    "changed_field", ["runtime_fingerprint", "session_epoch", "landscape_epoch", "coordination_protocol", "canonical_input_digest"]
)
def test_persisted_runtime_and_schema_must_match_current_process(changed_field: str) -> None:
    frozen = FrozenRunSettings(snapshot(), {}, {}, AdmittedSecretSites(()))
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    original = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())
    validate_run_execution_input(original)
    changed = {
        "runtime_fingerprint": replace(original, runtime_fingerprint="0" * 64),
        "session_epoch": replace(original, session_epoch=original.session_epoch + 1),
        "landscape_epoch": replace(original, landscape_epoch=original.landscape_epoch + 1),
        "coordination_protocol": replace(original, coordination_protocol=original.coordination_protocol + 1),
        "canonical_input_digest": replace(original, canonical_input_digest="0" * 64),
    }[changed_field]
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        validate_run_execution_input(changed)
    assert (
        caught.value.reason.value
        == {
            "runtime_fingerprint": "runtime_changed",
            "session_epoch": "schema_incompatible",
            "landscape_epoch": "schema_incompatible",
            "coordination_protocol": "coordination_protocol_incompatible",
            "canonical_input_digest": "invalid_execution_envelope",
        }[changed_field]
    )


def _admitted_here() -> RunExecutionInput:
    frozen = FrozenRunSettings(snapshot(), {}, {}, AdmittedSecretSites(()))
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
    )
    return build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())


def _report_host(monkeypatch: pytest.MonkeyPatch, **changed: str) -> None:
    """This process reads another ``uname``; the text ``platform`` may already have built from the first is dropped."""
    there = platform.uname()._replace(**changed)
    monkeypatch.setattr(platform, "uname", lambda: there)
    monkeypatch.setattr(platform, "_platform_cache", {})


def test_a_run_admitted_on_one_host_validates_on_a_host_with_another_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    admitted = _admitted_here()
    _report_host(monkeypatch, release="6.1.0-another-host", version="#1 another kernel build", node="another-host")
    assert platform.release() == "6.1.0-another-host" and "6.1.0-another-host" in platform.platform()

    validate_run_execution_input(admitted)


@pytest.mark.parametrize("changed", ["python", "implementation", "machine", "c-library", "c-library-version"])
def test_a_runtime_that_can_change_a_result_is_still_refused(changed: str, monkeypatch: pytest.MonkeyPatch) -> None:
    admitted = _admitted_here()
    library, version = platform.libc_ver()
    _report_host(monkeypatch)
    validate_run_execution_input(admitted)
    if changed == "python":
        monkeypatch.setattr(sys, "version", "3.99.0 (main, Jan  1 2026, 00:00:00) [GCC 15.2.0]")
    elif changed == "implementation":
        monkeypatch.setattr(sys, "implementation", SimpleNamespace(**{**vars(sys.implementation), "name": "another"}))
    elif changed == "machine":
        _report_host(monkeypatch, machine="another-machine")
    elif changed == "c-library":
        monkeypatch.setattr(platform, "libc_ver", lambda: ("another-libc", version))
        _report_host(monkeypatch)
    else:
        monkeypatch.setattr(platform, "libc_ver", lambda: (library, "9.99"))
        _report_host(monkeypatch)

    with pytest.raises(ExecutionEnvelopeRefused) as refused:
        validate_run_execution_input(admitted)
    assert refused.value.reason is EnvelopeRecoveryReason.RUNTIME_CHANGED


def _pre_upgrade_execution_input() -> tuple[RunExecutionInput, str]:
    """A row and payload as the previous build wrote them: version 1, the principal's names, no sites."""
    frozen = FrozenRunSettings(snapshot(), {}, {}, AdmittedSecretSites(()))
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        openrouter_catalog_sha256="e" * 64,
        openrouter_catalog_source="bundled",
    )
    current = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())
    payload = json.loads(envelope.to_json())
    payload["schema_version"] = 1
    del payload["admitted_secret_sites"]
    payload["env_ref_names"] = ["ACCESS"]
    old_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    old_row = replace(current, schema_version=1, envelope_json=old_json, canonical_input_digest=ExecutionEnvelope(old_json).digest)
    return old_row, old_json


def test_execution_input_version_is_the_envelope_version() -> None:
    old_row, _ = _pre_upgrade_execution_input()
    assert EXECUTION_INPUT_SCHEMA_VERSION == 2
    assert old_row.schema_version == 1


def test_pre_upgrade_execution_input_is_refused_by_version_before_its_payload_is_parsed() -> None:
    old_row, _ = _pre_upgrade_execution_input()
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        validate_run_execution_input(old_row)
    assert caught.value.reason is EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE


def test_pre_upgrade_cancel_reads_the_version_first_and_never_parses_the_old_payload() -> None:
    old_row, _ = _pre_upgrade_execution_input()
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        read_cancelled_execution_envelope(old_row)
    assert caught.value.reason is EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE


def test_pre_upgrade_payload_is_refused_by_version_at_restore() -> None:
    _, old_json = _pre_upgrade_execution_input()
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        restore_execution_envelope(
            old_json,
            current_snapshot=snapshot(),
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    assert caught.value.reason is EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE


def test_cancel_trusts_the_row_version_over_a_current_payload() -> None:
    """A row recorded as another version is refused as SCHEMA_INCOMPATIBLE even if its payload reads as current."""
    frozen = FrozenRunSettings(snapshot(), {}, {}, AdmittedSecretSites(()))
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        openrouter_catalog_sha256="e" * 64,
        openrouter_catalog_source="bundled",
    )
    current = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())
    read_cancelled_execution_envelope(current)  # control: the current row reads
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        read_cancelled_execution_envelope(replace(current, schema_version=1))
    assert caught.value.reason is EnvelopeRecoveryReason.SCHEMA_INCOMPATIBLE


def test_a_current_version_payload_in_the_old_shape_is_invalid_not_incompatible() -> None:
    # Control: the version, not the old shape, is what yields SCHEMA_INCOMPATIBLE.
    old_row, old_json = _pre_upgrade_execution_input()
    payload = json.loads(old_json)
    payload["schema_version"] = EXECUTION_INPUT_SCHEMA_VERSION
    mislabelled = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    row = replace(
        old_row,
        schema_version=EXECUTION_INPUT_SCHEMA_VERSION,
        envelope_json=mislabelled,
        canonical_input_digest=ExecutionEnvelope(mislabelled).digest,
    )
    with pytest.raises(ExecutionEnvelopeRefused) as caught:
        read_cancelled_execution_envelope(row)
    assert caught.value.reason is EnvelopeRecoveryReason.INVALID_ENVELOPE


@pytest.mark.parametrize("kind", ["blob_rows", "inline_content"])
def test_blob_manifest_requires_retained_bytes_and_current_custody(tmp_path: Path, kind: str) -> None:
    source = tmp_path / "document.txt"
    source.write_bytes(b"admitted-document")
    retained = retain_source_file(source, root=tmp_path / "retained")
    blob_id = "ec376271-e53e-46eb-a308-c243002dfd80"
    if kind == "blob_rows":
        config = {
            "source": {
                "plugin": "blob_rows",
                "options": {
                    "blobs": [
                        {
                            "blob_id": blob_id,
                            "payload_ref": retained.content_hash,
                            "size_bytes": retained.size_bytes,
                            "filename": "document.txt",
                            "mime_type": "text/plain",
                        }
                    ]
                },
            }
        }
    else:
        config = {
            "transforms": [
                {
                    "name": "prompt",
                    "plugin": "llm",
                    "options": {
                        "prompt": {
                            "blob_ref": blob_id,
                            "mode": "inline_content",
                            "sha256": retained.content_hash,
                        }
                    },
                }
            ]
        }
    frozen = FrozenRunSettings(snapshot(), config, {}, None)
    references = discover_execution_blob_inputs(frozen)
    assert len(references) == 1
    assert str(references[0].blob_id) == blob_id
    with pytest.raises(ExecutionEnvelopeRefused):
        capture_execution_envelope(
            frozen,
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
    blob_inputs = (RetainedBlobInput(references[0], retained, retained.size_bytes, "document.txt", "text/plain"),)
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        blob_inputs=blob_inputs,
    )
    execution_input = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())
    validate_run_execution_input(execution_input)
    source.unlink()
    verified: list[RetainedBlobInput] = []
    restored = restore_execution_envelope(
        envelope.to_json(),
        current_snapshot=snapshot(),
        user_id="user",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        blob_verifier=verified.append,
    )
    assert restored.blob_inputs == blob_inputs
    assert verified == list(blob_inputs)
    with pytest.raises(ExecutionEnvelopeRefused):
        restore_execution_envelope(
            envelope.to_json(),
            current_snapshot=snapshot(),
            user_id="user",
            auth_provider_type="oidc",
            resolver=None,
            implementation_fingerprint="d" * 64,
            deployment_generation="image-1",
            secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        )
