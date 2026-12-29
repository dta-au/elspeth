"""Persisted envelopes cannot authorize deployment auth exports on recovery."""

import threading
from datetime import UTC, datetime
from typing import cast
from unittest.mock import patch
from uuid import uuid4

import pytest
import yaml

from elspeth.contracts.secrets import (
    AdmittedSecretSite,
    AdmittedSecretSites,
    NamedListEntry,
    ResolvedSecret,
    ScopedSecretResolverContract,
    SecretInventoryItem,
    SecretScope,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.secrets import resolve_secret_refs
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.web.coordination.contracts import StartPermitState
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.envelope import capture_execution_envelope, restore_execution_envelope
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from elspeth.web.sessions.protocol import RunStartPermitRecord
from tests.helpers.execution_custody import execution_fixture as execution_fixture
from tests.unit.web.execution.test_auth_event_export_guard import (
    _execute_lease,
    _ReachedSettingsLoad,
)
from tests.unit.web.execution.test_auth_event_export_guard import _live_execute_lease as _live_execute_lease
from tests.unit.web.execution.test_auth_event_export_guard import broadcaster as broadcaster
from tests.unit.web.execution.test_auth_event_export_guard import mock_loop as mock_loop
from tests.unit.web.execution.test_auth_event_export_guard import mock_session_service as mock_session_service
from tests.unit.web.execution.test_auth_event_export_guard import mock_settings as mock_settings
from tests.unit.web.execution.test_auth_event_export_guard import real_loop as real_loop
from tests.unit.web.execution.test_auth_event_export_guard import service as service


@pytest.mark.parametrize("auth_events", ["omitted", "deployment_snapshot"])
def test_restored_envelope_rechecks_auth_export_scope(request: pytest.FixtureRequest, auth_events: str) -> None:
    execution_service = cast(ExecutionServiceImpl, request.getfixturevalue("service"))
    sessions = request.getfixturevalue("mock_session_service")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    config = {
        "sinks": {"audit": {"plugin": "json", "options": {"path": "audit.json", "schema": {"mode": "observed"}}}},
        "landscape": {"export": {"auth_events": auth_events}},
    }
    # Judged sites (none admitted), so the run reaches its resolution step and
    # the test can show the export guard runs before it.
    frozen = FrozenRunSettings(snapshot, config, config, AdmittedSecretSites(()))
    envelope = capture_execution_envelope(
        frozen,
        user_id="alice",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_launch"),
    )
    restored = restore_execution_envelope(
        envelope.to_json(),
        current_snapshot=snapshot,
        user_id="alice",
        auth_provider_type="oidc",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_worker"),
    )
    run_id = str(uuid4())
    sessions.issue_run_start_permit.return_value = RunStartPermitRecord(
        run_id,
        StartPermitState.START_PERMITTED,
        str(uuid4()),
        1,
        "a" * 64,
        datetime.now(UTC),
        None,
    )
    execution_service._plugin_snapshot_factory = lambda _user_id: snapshot
    with (
        LandscapeDB.in_memory() as db,
        patch("elspeth.web.execution.service.open_landscape_db", return_value=db),
        patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=_ReachedSettingsLoad) as load,
        patch("elspeth.core.audit_export_content_store.create_audit_export_content_store") as create_store,
        patch("elspeth.core.secrets.resolve_secret_refs", wraps=resolve_secret_refs) as resolve_secrets,
    ):
        expected = ValueError if auth_events == "deployment_snapshot" else _ReachedSettingsLoad
        match = "deployment_snapshot.*not permitted" if auth_events == "deployment_snapshot" else None
        with pytest.raises(expected, match=match):
            execution_service._run_pipeline(
                run_id,
                "{}",
                threading.Event(),
                frozen_run_settings=restored.settings,
                user_id="alice",
                auth_provider_type="oidc",
                session_operation_lease=_execute_lease(),
                durable_admission=True,
                resume_existing=True,
                restored_envelope=restored,
            )
        assert load.call_count == (0 if auth_events == "deployment_snapshot" else 1)
        create_store.assert_not_called()
        assert resolve_secrets.call_count == (0 if auth_events == "deployment_snapshot" else 1)


class _AccessStore(ScopedSecretResolverContract):
    """One user-scoped secret; every lookup is recorded."""

    def __init__(self) -> None:
        self.lookups: list[str] = []

    def list_refs(self, user_id: str) -> list[SecretInventoryItem]:
        return [SecretInventoryItem("ACCESS", "user", True)]

    def declares_ref(self, user_id: str, name: str, scope: SecretScope | None) -> bool:
        return name == "ACCESS" and (scope is None or scope == "user")

    def has_ref(self, user_id: str, name: str) -> bool:
        return name == "ACCESS"

    def resolve(self, user_id: str, name: str) -> ResolvedSecret | None:
        self.lookups.append(name)
        return ResolvedSecret("ACCESS", "run-canary-value", "user", "a" * 64) if name == "ACCESS" else None

    def resolve_scoped(self, user_id: str, name: str, scope: SecretScope) -> ResolvedSecret | None:
        value = self.resolve(user_id, name)
        return value if value is not None and value.scope == scope else None


def test_a_restored_run_resolves_only_its_admitted_site(request: pytest.FixtureRequest) -> None:
    """Capture, restore and the run itself: the same name elsewhere in the run's config stays the literal marker."""
    execution_service = cast(ExecutionServiceImpl, request.getfixturevalue("service"))
    sessions = request.getfixturevalue("mock_session_service")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    marker = {"secret_ref": "ACCESS"}
    config = {
        "sinks": {"audit": {"plugin": "json", "options": {"path": "audit.json", "schema": {"mode": "observed"}}}},
        "transforms": [{"name": "step", "plugin": "passthrough", "options": {"api_key": marker, "note": marker, "items": [marker]}}],
        "landscape": {"export": {"auth_events": "omitted"}},
    }
    sites = AdmittedSecretSites(
        (AdmittedSecretSite(("transforms", NamedListEntry("step"), "options", "api_key"), "ACCESS", None, "marker", "authored"),)
    )
    store = _AccessStore()
    envelope = capture_execution_envelope(
        FrozenRunSettings(snapshot, config, config, sites),
        user_id="alice",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_launch"),
    )
    restored = restore_execution_envelope(
        envelope.to_json(),
        current_snapshot=snapshot,
        user_id="alice",
        auth_provider_type="oidc",
        resolver=store,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_worker"),
    )
    assert store.lookups == ["ACCESS", "ACCESS"]  # one at capture, one at restore
    run_id = str(uuid4())
    sessions.issue_run_start_permit.return_value = RunStartPermitRecord(
        run_id, StartPermitState.START_PERMITTED, str(uuid4()), 1, "a" * 64, datetime.now(UTC), None
    )
    execution_service._plugin_snapshot_factory = lambda _user_id: snapshot
    loaded: list[dict[str, object]] = []

    def load(config_dict: dict[str, object], **_kwargs: object) -> None:
        loaded.append(config_dict)
        raise _ReachedSettingsLoad

    with (
        LandscapeDB.in_memory() as db,
        patch("elspeth.web.execution.service.open_landscape_db", return_value=db),
        patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
        pytest.raises(_ReachedSettingsLoad),
    ):
        execution_service._run_pipeline(
            run_id,
            "{}",
            threading.Event(),
            frozen_run_settings=restored.settings,
            user_id="alice",
            auth_provider_type="oidc",
            session_operation_lease=_execute_lease(),
            durable_admission=True,
            resume_existing=True,
            restored_envelope=restored,
        )
    (run_config,) = loaded
    assert store.lookups == ["ACCESS", "ACCESS"]  # the run uses the pinned value, no live lookup
    assert run_config["transforms"] == [
        {"name": "step", "plugin": "passthrough", "options": {"api_key": "run-canary-value", "note": marker, "items": [marker]}}
    ]


def test_a_trained_operator_run_without_judged_sites_resolves_nothing(request: pytest.FixtureRequest) -> None:
    """With no frozen settings no secret evidence was judged, so every reference stays the literal marker."""
    execution_service = cast(ExecutionServiceImpl, request.getfixturevalue("service"))
    sessions = request.getfixturevalue("mock_session_service")
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    marker = {"secret_ref": "ACCESS"}
    config = {
        "sinks": {"audit": {"plugin": "json", "options": {"path": "audit.json", "schema": {"mode": "observed"}}}},
        "transforms": [{"name": "step", "plugin": "passthrough", "options": {"api_key": marker, "token": "${ACCESS}"}}],
        "landscape": {"export": {"auth_events": "omitted"}},
    }
    store = _AccessStore()
    execution_service._trained_operator_mode = True
    execution_service._secret_service = store
    run_id = str(uuid4())
    sessions.issue_run_start_permit.return_value = RunStartPermitRecord(
        run_id, StartPermitState.START_PERMITTED, str(uuid4()), 1, "a" * 64, datetime.now(UTC), None
    )
    execution_service._plugin_snapshot_factory = lambda _user_id: snapshot
    loaded: list[dict[str, object]] = []

    def load(config_dict: dict[str, object], **_kwargs: object) -> None:
        loaded.append(config_dict)
        raise _ReachedSettingsLoad

    with (
        LandscapeDB.in_memory() as db,
        patch("elspeth.web.execution.service.open_landscape_db", return_value=db),
        patch("elspeth.web.execution.service.load_settings_from_config_dict", side_effect=load),
        pytest.raises(_ReachedSettingsLoad),
    ):
        execution_service._run_pipeline(
            run_id,
            yaml.safe_dump(config),
            threading.Event(),
            frozen_run_settings=None,
            user_id="alice",
            auth_provider_type="oidc",
            session_operation_lease=_execute_lease(),
        )
    (run_config,) = loaded
    assert store.lookups == []
    assert run_config["transforms"] == config["transforms"]
