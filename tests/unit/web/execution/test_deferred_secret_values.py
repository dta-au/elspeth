"""Deferred secret values are authoring context, never run authority."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError as PydanticValidationError

from elspeth import cli
from elspeth.contracts.database_url import InvalidDatabaseURL
from elspeth.contracts.errors import FrameworkBugError, SinkEffectCapabilityError
from elspeth.contracts.secrets import DeferredSecretValueValidation, WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.core.config import ElspethSettings
from elspeth.core.secrets import (
    SECRET_REF_VALIDATION_PLACEHOLDER,
    deferred_secret_value_validation,
    is_deferred_secret_value,
)
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.power_automate import PowerAutomateSourceConfig
from elspeth.plugins.sinks.database_sink import DatabaseSink, DatabaseSinkConfig
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import _prevalidate_plugin_options
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.preflight import _require_metered_web_sink_storage, build_validated_runtime_graph
from elspeth.web.execution.protocol import ValidationSettings, YamlGenerator
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.execution.validation import validate_pipeline
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.protocol import RunRecord


def _deferred() -> DeferredSecretValueValidation:
    return DeferredSecretValueValidation()


def test_owned_scope_resets_and_literal_placeholder_is_strict() -> None:
    value = SECRET_REF_VALIDATION_PLACEHOLDER
    assert not is_deferred_secret_value(value)
    with deferred_secret_value_validation(_deferred()):
        assert is_deferred_secret_value(value)
        with pytest.raises(FrameworkBugError, match="run cannot start"):
            cli.bootstrap_and_run(Path("unused.yaml"))
    assert not is_deferred_secret_value(value)


def test_scope_resets_after_exception() -> None:
    with pytest.raises(RuntimeError, match="probe"), deferred_secret_value_validation(_deferred()):
        raise RuntimeError("probe")
    assert not is_deferred_secret_value(SECRET_REF_VALIDATION_PLACEHOLDER)


def test_resolving_validation_refuses_deferred_context() -> None:
    with pytest.raises(FrameworkBugError, match="cannot use a secret resolver"):
        validate_pipeline(
            cast(CompositionState, object()),
            cast(ValidationSettings, object()),
            cast(YamlGenerator, object()),
            plugin_snapshot=cast(PluginAvailabilitySnapshot, object()),
            profile_registry=None,
            catalog=cast(CatalogService, object()),
            secret_service=cast(WebSecretResolver, object()),
            deferred_secret_values=_deferred(),
        )


def test_web_storage_site_defers_only_under_owned_scope() -> None:
    settings = cast(
        ElspethSettings,
        SimpleNamespace(sinks={"main": SimpleNamespace(plugin="database", options={"url": SECRET_REF_VALIDATION_PLACEHOLDER})}),
    )
    with pytest.raises(PluginConfigError):
        _require_metered_web_sink_storage(settings, "main")
    with deferred_secret_value_validation(_deferred()):
        _require_metered_web_sink_storage(settings, "main")
    settings.sinks["main"].options["url"] = "sqlite:///local.db"
    with deferred_secret_value_validation(_deferred()), pytest.raises(PluginConfigError):
        _require_metered_web_sink_storage(settings, "main")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://role@host:PortMarker/db",
        "postgresql://role:first@host:PortMarker@second/db",  # secret-scan: allow-this-line
        "postgresql://RoleX8:SinkNeedleX8@HostX8:SinkNeedleX8/StoreX8",  # secret-scan: allow-this-line
    ],
)
def test_bad_port_uses_database_sink_validation_detail(url: str) -> None:
    settings = cast(ElspethSettings, SimpleNamespace(sinks={"main": SimpleNamespace(plugin="database", options={"url": url})}))
    with pytest.raises(PluginConfigError) as caught:
        _require_metered_web_sink_storage(settings, "main")
    assert caught.value.cause == "The database sink URL is invalid (bad_port). Configure a remote PostgreSQL target."
    assert "SinkNeedleX8" not in str(caught.value)
    assert caught.value.__context__ is None


def test_database_effect_site_keeps_ledger_requirement_and_run_strictness() -> None:
    cfg = cast(DatabaseSinkConfig, SimpleNamespace(url=SECRET_REF_VALIDATION_PLACEHOLDER, effect_ledger=object()))
    with pytest.raises(InvalidDatabaseURL):
        DatabaseSink._validate_effect_config(cfg)
    with deferred_secret_value_validation(_deferred()):
        DatabaseSink._validate_effect_config(cfg)
    cfg = cast(DatabaseSinkConfig, SimpleNamespace(url=SECRET_REF_VALIDATION_PLACEHOLDER, effect_ledger=None))
    with deferred_secret_value_validation(_deferred()), pytest.raises(SinkEffectCapabilityError):
        DatabaseSink._validate_effect_config(cfg)


def _sas_options(secret: object) -> dict[str, object]:
    return {
        "schema": {"mode": "observed"},
        "auth": {"method": "sas_url", "trigger_url_secret": secret},
        "allowed_origin": "https://flow.example.invalid",
        "on_validation_failure": "discard",
    }


def test_sas_site_defers_only_standin_and_keeps_origin_strict() -> None:
    with pytest.raises(PydanticValidationError):
        PowerAutomateSourceConfig.model_validate(_sas_options(SECRET_REF_VALIDATION_PLACEHOLDER))
    with deferred_secret_value_validation(_deferred()):
        PowerAutomateSourceConfig.model_validate(_sas_options(SECRET_REF_VALIDATION_PLACEHOLDER))
        with pytest.raises(PydanticValidationError):
            PowerAutomateSourceConfig.model_validate(_sas_options("https://outside.example.invalid/trigger?sig=abc"))


def test_nested_sas_marker_retries_under_owned_scope() -> None:
    assert _prevalidate_plugin_options("source", "power_automate", _sas_options({"secret_ref": "FLOW_URL"})) is None
    assert _prevalidate_plugin_options("source", "power_automate", _sas_options({"secret_ref": 3})) is not None


def test_run_entry_points_refuse_active_deferral_before_io() -> None:
    service = cast(ExecutionServiceImpl, object())
    with deferred_secret_value_validation(_deferred()):
        with pytest.raises(FrameworkBugError):
            cli.run(settings="unused.yaml")
        with pytest.raises(FrameworkBugError):
            cli.resume(run_id="unused")
        with pytest.raises(FrameworkBugError):
            cli.join(run_id="unused")
        with pytest.raises(FrameworkBugError):
            cli._join_after_follower_sink_preflight(cast(Any, None), "unused", cast(Any, None), cast(Any, None), cast(Any, None))
        with pytest.raises(FrameworkBugError):
            cli._bootstrap_and_run_impl(Path("unused.yaml"))
        with pytest.raises(FrameworkBugError):
            cli._execute_pipeline_with_instances(cast(Any, None), cast(Any, None), cast(Any, None))
        with pytest.raises(FrameworkBugError):
            cli._execute_resume_with_instances(
                cast(Any, None), cast(Any, None), cast(Any, None), cast(Any, None), cast(Any, None), cast(Any, None)
            )
        with pytest.raises(FrameworkBugError):
            build_validated_runtime_graph(cast(ElspethSettings, object()), plugin_snapshot=cast(PluginAvailabilitySnapshot, object()))
        with pytest.raises(FrameworkBugError):
            asyncio.run(ExecutionServiceImpl.execute(service, UUID(int=0), session_operation_lease=cast(SessionOperationLease, None)))
        # recover_run refuses right after its obligation check and before its own I/O:
        # the stand-in service offers only that check, so touching anything else first
        # fails differently. The real check's own behaviour is not exercised here.
        obligation_checks: list[object] = []
        recovering = cast(ExecutionServiceImpl, SimpleNamespace(_execution_obligation=obligation_checks.append))
        with pytest.raises(FrameworkBugError):
            asyncio.run(
                ExecutionServiceImpl.recover_run(
                    recovering, cast(RunRecord, None), cast(SessionOperationLease, None), resume_existing=False
                )
            )
        assert obligation_checks == [None]
        with pytest.raises(FrameworkBugError):
            asyncio.run(
                ExecutionServiceImpl._restore_admitted_run(
                    service,
                    cast(RunRecord, None),
                    user_id=None,
                    auth_provider_type=None,
                    session_operation_context=cast(SessionOperationContext, None),
                )
            )
        with pytest.raises(FrameworkBugError):
            ExecutionServiceImpl._run_pipeline(
                service, "unused", "", threading.Event(), session_operation_lease=cast(SessionOperationLease, None)
            )
