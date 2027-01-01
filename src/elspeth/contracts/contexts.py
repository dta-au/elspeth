"""Phase-based protocol interfaces for PluginContext decomposition.

These protocols define what each plugin category actually needs from the
execution context. The concrete PluginContext class (in plugin_context.py)
satisfies all four protocols.

Protocol design rationale (D2 revision):
    The original D2 decision proposed field-category grouping
    (IdentityContext / AuditContext / ExecutionContext). Three independent
    code analyses mapped every field access across all 42 plugin files and
    found this doesn't match actual usage — most complex plugins need fields
    from all three categories. The revised split groups by consumer role.

Engine-internal methods not in any protocol:
    record_transform_error() — called by engine executors/processor, not by plugins. [R4]

See: docs/plans/2026-02-26-t17-plugincontext-protocol-split-design.md
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from types import TracebackType
from typing import TYPE_CHECKING, Any, Protocol

from elspeth.contracts.events import TelemetryEvent

if TYPE_CHECKING:
    from elspeth.contracts import Call, CallEffect, CallStatus, CallType
    from elspeth.contracts.audit import ValidationErrorSchemaMode
    from elspeth.contracts.audit_protocols import PluginAuditWriter
    from elspeth.contracts.call_data import CallPayload
    from elspeth.contracts.call_governance import LLMCallGovernance
    from elspeth.contracts.call_mode import CallModeSession
    from elspeth.contracts.config.runtime import RuntimeConcurrencyConfig, RuntimeRetryConfig
    from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
    from elspeth.contracts.enums import RunMode
    from elspeth.contracts.errors import RejectedAttempt
    from elspeth.contracts.identity import TokenInfo
    from elspeth.contracts.node_state_context import AggregationBatchContext
    from elspeth.contracts.payload_store import PayloadStore
    from elspeth.contracts.plugin_context import ValidationErrorToken
    from elspeth.contracts.scheduler import TokenWorkItem
    from elspeth.contracts.schema_contract import SchemaContract


class LimiterProtocol(Protocol):
    """Behavior-level limiter surface shared by concrete and no-op limiters."""

    def acquire(self, weight: int = 1, timeout: float | None = None, *, shutdown_event: threading.Event | None = None) -> None:
        """Acquire rate-limit capacity, blocking until available or timeout."""
        ...

    def try_acquire(self, weight: int = 1) -> bool:
        """Try to acquire rate-limit capacity without blocking."""
        ...

    def close(self) -> None:
        """Release limiter resources."""
        ...

    def __enter__(self) -> LimiterProtocol:
        """Enter a limiter context manager."""
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit a limiter context manager."""
        ...


class RateLimitRegistryProtocol(Protocol):
    """Minimal rate-limit registry surface exposed to plugins."""

    def get_limiter(self, service_name: str) -> LimiterProtocol:
        """Return a limiter object for the named external service."""
        ...


class SourceContext(Protocol):
    """What source plugins need during load().

    Sources operate at the Tier 3 boundary (external data). They need:
    - Identity: run_id, node_id for audit attribution
    - Recording: record_validation_error() for quarantined rows,
      record_call() for external API calls (e.g., Azure Blob download)
    - Telemetry: telemetry_emit for operational visibility
    """

    def require_coordination_token(self) -> CoordinationToken: ...

    @property
    def run_id(self) -> str: ...

    @property
    def run_mode(self) -> RunMode: ...

    @property
    def call_mode_session(self) -> CallModeSession | None: ...

    @property
    def node_id(self) -> str | None: ...

    @property
    def operation_id(self) -> str | None: ...

    @property
    def landscape(self) -> PluginAuditWriter | None: ...

    @property
    def telemetry_emit(self) -> Callable[[TelemetryEvent], None]: ...

    @property
    def shutdown_event(self) -> threading.Event | None: ...

    @property
    def retry_config(self) -> RuntimeRetryConfig: ...

    def record_validation_error(
        self,
        row: Any,
        error: str,
        schema_mode: ValidationErrorSchemaMode,
        destination: str,
        *,
        contract_violation: Any | None = None,
    ) -> ValidationErrorToken: ...

    def record_call(
        self,
        call_type: CallType,
        status: CallStatus,
        request_data: dict[str, Any],
        response_data: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        provider: str = "unknown",
    ) -> Call | None: ...


class TransformContext(Protocol):
    """What transform plugins need during process()/accept().

    Transforms operate on Tier 2 pipeline data. They need:
    - Per-row identity: state_id, token, batch_token_ids for audit attribution
    - Schema: contract for field resolution
    - Recording: record_call() for external API calls (LLM, HTTP)
    - Checkpoint: get/set/clear_checkpoint for crash recovery (batch transforms)
    """

    def require_member_token(self) -> WorkerMembershipToken: ...

    def require_work_item(self) -> TokenWorkItem: ...

    @property
    def max_attempts(self) -> int: ...

    @property
    def rejected_attempts(self) -> tuple[RejectedAttempt, ...]: ...

    def allocate_call_index(self) -> int: ...

    def record_row_call(
        self,
        *,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        source_call_id: str | None = None,
    ) -> Call: ...

    @property
    def landscape(self) -> PluginAuditWriter | None: ...

    @property
    def run_id(self) -> str: ...

    @property
    def run_mode(self) -> RunMode: ...

    @property
    def call_mode_session(self) -> CallModeSession | None: ...

    @property
    def state_id(self) -> str | None: ...

    @property
    def node_id(self) -> str | None: ...

    @property
    def token(self) -> TokenInfo | None: ...

    @property
    def batch_token_ids(self) -> tuple[str, ...] | None: ...

    @property
    def aggregation_batch(self) -> AggregationBatchContext | None: ...

    @property
    def contract(self) -> SchemaContract | None: ...

    @property
    def shutdown_event(self) -> threading.Event | None: ...

    def record_call(
        self,
        call_type: CallType,
        status: CallStatus,
        request_data: dict[str, Any],
        response_data: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        provider: str = "unknown",
    ) -> Call | None: ...


class SinkContext(Protocol):
    """What sink plugins need during write().

    Sinks output Tier 2 pipeline data. They need:
    - Identity: run_id for landscape queries
    - Schema: contract for display header resolution
    - Audit: landscape for field resolution queries
    - Recording: record_call() for external calls (SQL, blob upload)
    """

    @property
    def run_id(self) -> str: ...

    @property
    def run_mode(self) -> RunMode: ...

    @property
    def call_mode_session(self) -> CallModeSession | None: ...

    @property
    def contract(self) -> SchemaContract | None: ...

    @property
    def landscape(self) -> PluginAuditWriter | None: ...

    @property
    def operation_id(self) -> str | None: ...

    def record_call(
        self,
        call_type: CallType,
        status: CallStatus,
        request_data: dict[str, Any],
        response_data: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        latency_ms: float | None = None,
        *,
        effect_class: CallEffect | None = None,
        limiter_wait_ms: float | None = None,
        provider: str = "unknown",
    ) -> Call | None: ...


class LifecycleContext(Protocol):
    """What plugins need during on_start()/on_complete().

    Lifecycle hooks capture infrastructure references that persist for the
    run. Complex transforms store these as instance variables in on_start()
    and use them throughout processing.

    This protocol is wider than the per-row protocols because lifecycle
    hooks need access to infrastructure (rate limiters, concurrency config)
    that per-row processing doesn't need directly.
    """

    @property
    def run_id(self) -> str: ...

    @property
    def run_mode(self) -> RunMode: ...

    @property
    def call_mode_session(self) -> CallModeSession | None: ...

    @property
    def llm_call_governance(self) -> LLMCallGovernance | None: ...

    @property
    def node_id(self) -> str | None: ...  # [R1] Set by orchestrator before on_start()

    @property
    def operation_id(self) -> str | None: ...

    @property
    def landscape(self) -> PluginAuditWriter | None: ...

    @property
    def coordination_token(self) -> CoordinationToken | None: ...

    def require_coordination_token(self) -> CoordinationToken: ...

    def require_member_token(self) -> WorkerMembershipToken: ...

    def record_readiness_check(
        self,
        *,
        name: str,
        collection: str,
        reachable: bool,
        count: int | None,
        message: str,
    ) -> None: ...

    @property
    def payload_store(self) -> PayloadStore | None: ...

    @property
    def rate_limit_registry(self) -> RateLimitRegistryProtocol | None: ...

    @property
    def telemetry_emit(self) -> Callable[[TelemetryEvent], None]: ...

    @property
    def concurrency_config(self) -> RuntimeConcurrencyConfig | None: ...

    @property
    def shutdown_event(self) -> threading.Event | None: ...
