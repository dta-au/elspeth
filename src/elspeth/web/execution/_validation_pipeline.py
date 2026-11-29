"""Dependency carrier and runner for execution validation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.secrets import WebSecretResolver
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution._validation_model import InstantiatedRuntime, PhaseTermination
from elspeth.web.execution._validation_runtime import (
    _DictSettingsLoader,
    _GraphBuilder,
    _PluginInstantiator,
    _RouteValidator,
    _YamlLoader,
)
from elspeth.web.execution.protocol import ValidationSettings, YamlGenerator
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy


class _ValidationRunImpl(Protocol):
    """One full execution-validation run, terminated phases already applied."""

    def __call__(
        self,
        state: CompositionState,
        settings: ValidationSettings,
        yaml_generator: YamlGenerator,
        *,
        plugin_snapshot: PluginAvailabilitySnapshot,
        profile_registry: OperatorProfileRegistry | None,
        catalog: CatalogService,
        secret_service: WebSecretResolver | None = None,
        secret_wiring_policy: SecretWiringPolicy | None = None,
        user_id: str | None = None,
        blob_get_metadata: Callable[[UUID], BlobRecord | None] | None = None,
        blob_get_content: Callable[[UUID], tuple[BlobRecord, bytes]] | None = None,
        allow_pending_interpretation_placeholders: bool = False,
        session_id: str | None = None,
        mcp_root_authority: McpConfiguredRootAuthority | None = None,
        dependencies: ValidationDependencies,
        on_instantiated: Callable[[InstantiatedRuntime], None] | None = None,
    ) -> ValidationResult: ...


@dataclass(frozen=True, slots=True)
class ValidationDependencies:
    """Runtime functions captured from the compatibility facade per call."""

    load_yaml: _YamlLoader
    load_settings_dict: _DictSettingsLoader
    instantiate_plugins: _PluginInstantiator
    build_graph: _GraphBuilder
    validate_routes: _RouteValidator


@dataclass(frozen=True, slots=True)
class ValidationPipeline:
    """Own one execution-validation run without changing legacy behavior.

    The implementation is injected at construction (the facade passes its
    ``_validate_pipeline_impl``) so this module never imports back into the
    facade — imports stay top-level in both directions.
    """

    dependencies: ValidationDependencies
    run_impl: _ValidationRunImpl

    def run(
        self,
        state: CompositionState,
        settings: ValidationSettings,
        yaml_generator: YamlGenerator,
        *,
        plugin_snapshot: PluginAvailabilitySnapshot,
        profile_registry: OperatorProfileRegistry | None,
        catalog: CatalogService,
        secret_service: WebSecretResolver | None = None,
        secret_wiring_policy: SecretWiringPolicy | None = None,
        user_id: str | None = None,
        blob_get_metadata: Callable[[UUID], BlobRecord | None] | None = None,
        blob_get_content: Callable[[UUID], tuple[BlobRecord, bytes]] | None = None,
        allow_pending_interpretation_placeholders: bool = False,
        session_id: str | None = None,
        mcp_root_authority: McpConfiguredRootAuthority | None = None,
        on_instantiated: Callable[[InstantiatedRuntime], None] | None = None,
    ) -> ValidationResult:
        """Delegate to the injected implementation, converting terminations.

        Only :class:`PhaseTermination` is converted. ``ValidationLedger``'s
        invariant guards raise bare ``RuntimeError`` (out-of-order core
        check, non-passed pass record, unregistered advisory, reuse after
        finish); those deliberately propagate — a ledger-ordering bug is a
        Tier-1 invariant break that must surface as a 500 through the
        composer failure path (W18 posture), never be converted into a
        ValidationResult.
        """
        try:
            return self.run_impl(
                state,
                settings,
                yaml_generator,
                plugin_snapshot=plugin_snapshot,
                profile_registry=profile_registry,
                catalog=catalog,
                secret_service=secret_service,
                secret_wiring_policy=secret_wiring_policy,
                user_id=user_id,
                blob_get_metadata=blob_get_metadata,
                blob_get_content=blob_get_content,
                allow_pending_interpretation_placeholders=allow_pending_interpretation_placeholders,
                session_id=session_id,
                mcp_root_authority=mcp_root_authority,
                dependencies=self.dependencies,
                on_instantiated=on_instantiated,
            )
        except PhaseTermination as termination:
            return termination.result
