"""Base class for Azure safety transforms.

Provides shared infrastructure for Azure Content Safety and Azure Prompt Shield:
- Batch processing lifecycle (connect_output, accept, process, close)
- Audited HTTP client management with per-state_id caching
- Rate limiting integration
- Recorder/telemetry capture from LifecycleContext
- Field scanning loop with shared error handling

Subclasses implement _analyze_field() for their specific Azure API.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from threading import Event, Lock
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
import structlog
from pydantic import Field, field_validator

from elspeth.contracts import Determinism
from elspeth.contracts.audit_protocols import PluginAuditWriter
from elspeth.contracts.call_dispatch import InvalidCallRequest
from elspeth.contracts.contexts import LifecycleContext, LimiterProtocol, TransformContext
from elspeth.contracts.enums import CallEffect, CallType
from elspeth.contracts.errors import (
    CapacityError,
    FrameworkBugError,
    LimiterWaitExceeded,
    PluginRetryableError,
    TransformErrorReason,
    TransformSuccessReason,
    is_capacity_error,
)
from elspeth.contracts.events import TelemetryEvent
from elspeth.contracts.http_header_values import require_http_header_value
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.limiter_wait import exclude_limiter_waits
from elspeth.contracts.malformed_response import MalformedResponseError as ContractResponseError
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedError
from elspeth.contracts.open_mappings import PluginOptions
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.url_validation import validate_credential_safe_https_url
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.batching import BatchTransformMixin, OutputPort
from elspeth.plugins.infrastructure.clients.fingerprinting import safe_http_error_text
from elspeth.plugins.infrastructure.clients.http import HTTPResponseBodyRefused
from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError, decode_response_text
from elspeth.plugins.infrastructure.config_base import TransformDataConfig
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.infrastructure.telemetry import make_warn_telemetry_before_start
from elspeth.plugins.transforms.azure.errors import MalformedResponseError
from elspeth.plugins.transforms.safety_utils import (
    add_safety_text_part_position,
    iter_safety_text_parts,
    unscanned_value_warning,
    value_text,
)
from elspeth.plugins.transforms.safety_utils import (
    validate_fields_not_empty as _validate_fields,
)

logger = structlog.get_logger(__name__)

_CAPACITY_RETRY_INITIAL_DELAY_SECONDS = 0.05
_CAPACITY_RETRY_MAX_DELAY_SECONDS = 1.0
# The batch deadline excludes limiter admission and covers one final HTTP call.
_AZURE_HTTP_TIMEOUT_SECONDS = 30.0
# Leave the same fixed scheduling headroom as the Azure document steps so a
# waiter cannot expire while the final in-flight request is being published.
_HTTP_TIMEOUT_HEADROOM_SECONDS = 30.0
_AZURE_CONTENT_SAFETY_ENDPOINT_SUFFIXES = (
    ".cognitiveservices.azure.com",
    ".api.cognitive.microsoft.com",
    ".cognitiveservices.azure.us",
    ".api.cognitive.microsoft.us",
)


_warn_telemetry_before_start = make_warn_telemetry_before_start(logger)


def _validate_azure_content_safety_endpoint(v: str) -> str:
    """Return a credential-safe Azure Content Safety endpoint URL.

    Azure safety transforms send the configured API key as an
    ``Ocp-Apim-Subscription-Key`` header.  Constrain user-provided endpoints to
    Azure AI Services hosts so a server-scoped Content Safety key cannot be
    exfiltrated to arbitrary HTTPS infrastructure.
    """
    stripped = validate_credential_safe_https_url(v, field_name="endpoint")
    parsed = urlparse(stripped)
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError("endpoint must include a hostname")
    normalized = hostname.casefold().rstrip(".")
    if not any(normalized.endswith(suffix) and bool(normalized.removesuffix(suffix)) for suffix in _AZURE_CONTENT_SAFETY_ENDPOINT_SUFFIXES):
        raise ValueError("endpoint must be an Azure Content Safety endpoint")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint must use a valid HTTPS port") from exc
    if port not in (None, 443):
        raise ValueError("endpoint must use the standard HTTPS port 443")
    if parsed.query:
        raise ValueError("endpoint must not include a query string")
    if parsed.fragment:
        raise ValueError("endpoint must not include a fragment")
    return stripped


class BaseAzureSafetyConfig(TransformDataConfig):
    """Shared configuration fields for Azure safety transforms.

    Subclass to add transform-specific fields (thresholds, analysis_type, etc.).
    """

    endpoint: str = Field(..., description="Azure Content Safety endpoint URL", repr=False)
    api_key: str = Field(
        ...,
        description="Azure Content Safety API key",
        repr=False,
        json_schema_extra={"elspeth_secret_config": True},
    )
    fields: str | list[str] = Field(
        ...,
        description=(
            "Field name(s) to analyze, or 'all' for all text in the row, including keys and text inside objects and lists. "
            "Longer text is checked in overlapping parts, and every part must pass."
        ),
    )
    max_capacity_retry_seconds: int = Field(3600, gt=0, description="Max seconds to retry capacity errors")
    batch_wait_timeout_seconds: int = Field(3600, gt=0, description="Max seconds to wait for a batch row result")

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint_url(cls, v: str) -> str:
        return _validate_azure_content_safety_endpoint(v)

    @field_validator("api_key")
    @classmethod
    def _reject_empty_api_key(cls, v: str) -> str:
        require_http_header_value(v, "Ocp-Apim-Subscription-Key", config_field="api_key")
        if not v.strip():
            raise ValueError("api_key must not be empty")
        return v

    @field_validator("fields")
    @classmethod
    def validate_fields_not_empty(cls, v: str | list[str]) -> str | list[str]:
        """Reject empty fields — security transform must scan at least one field."""
        return _validate_fields(v)


class BaseAzureSafetyTransform(BaseTransform, BatchTransformMixin):
    """Base class for Azure safety transforms with shared batch infrastructure.

    Handles:
    - Batch processing lifecycle (connect_output, accept, flush, close)
    - Per-state_id AuditedHTTPClient caching for audit trail integrity
    - Rate limiting, recorder, and telemetry capture
    - Field scanning loop with shared error handling

    Subclasses must:
    - Set class attribute ``name`` (used for rate limiter lookup and plugin registration)
    - Override ``__init__`` to parse their config and call ``super().__init__``
    - Implement ``_analyze_field()`` for API-specific analysis and result checking
    """

    determinism = Determinism.EXTERNAL_CALL
    plugin_version = "1.0.0"
    creates_tokens = False
    discovery_secret_requirements: Mapping[str, tuple[str, ...]] = {
        "api_key": ("AZURE_CONTENT_SAFETY_KEY",),
    }

    @classmethod
    def control_scan_scope(cls, options: PluginOptions) -> Literal["all"] | frozenset[str] | None:
        """Parse the scan scope with the control family's own field contract."""
        configured = options["fields"] if "fields" in options else None
        if isinstance(configured, str):
            authored: str | list[str] = configured
        elif isinstance(configured, (list, tuple)) and all(isinstance(field, str) for field in configured):
            authored = list(configured)
        else:
            return None
        try:
            validated = BaseAzureSafetyConfig.validate_fields_not_empty(authored)
        except (TypeError, ValueError):
            return None
        if validated == "all":
            return "all"
        if isinstance(validated, str):
            return frozenset({validated})
        return frozenset(validated)

    API_VERSION = "2024-09-01"

    def __init__(
        self,
        config: dict[str, Any],
        cfg: BaseAzureSafetyConfig,
        schema_name: str,
    ) -> None:
        super().__init__(config)
        self._initialize_declared_input_fields(cfg)

        self._endpoint = cfg.endpoint.rstrip("/")
        self._api_key = cfg.api_key
        self._fields = cfg.fields
        # Explicitly named scan fields fail the row closed when missing or
        # non-string; "all" mode collects text from any value, so it makes no
        # static type claim (elspeth-b19dfe41fb).
        if not isinstance(self._fields, str):
            self.declared_string_input_fields = frozenset(self._fields)
        self._max_capacity_retry_seconds = cfg.max_capacity_retry_seconds
        self._batch_wait_timeout_seconds = cfg.batch_wait_timeout_seconds
        self._effective_batch_wait_timeout_seconds = max(
            float(self._batch_wait_timeout_seconds),
            float(self._max_capacity_retry_seconds) + _AZURE_HTTP_TIMEOUT_SECONDS + _HTTP_TIMEOUT_HEADROOM_SECONDS,
        )

        schema = create_schema_from_config(cfg.schema_config, schema_name, allow_coercion=False)
        self.input_schema = schema
        self.output_schema = schema
        # The operator's schema is this node's output declaration too: a
        # guardrail passes the row through unchanged, so every field the
        # operator types is a carried field whose declaration the ONE stamp
        # writes onto the emitted contract (ADR-050 Decision 2).
        self._output_schema_config = self._build_output_schema_config(cfg.schema_config)

        self._recorder: PluginAuditWriter | None = None
        self._run_id: str = ""
        self._telemetry_emit: Callable[[TelemetryEvent], None] = _warn_telemetry_before_start
        self._limiter: LimiterProtocol | None = None

        self._http_clients: dict[str, Any] = {}  # state_id -> AuditedHTTPClient
        self._http_clients_lock = Lock()
        self._capacity_retry_shutdown = Event()

        self._batch_initialized = False

    def on_start(self, ctx: LifecycleContext) -> None:
        """Capture recorder, telemetry, and rate limit context for pooled execution."""
        super().on_start(ctx)
        self._recorder = ctx.landscape
        self._run_id = ctx.run_id
        self._telemetry_emit = ctx.telemetry_emit
        self._limiter = ctx.rate_limit_registry.get_limiter(self.name) if ctx.rate_limit_registry is not None else None

    @property
    def longest_call_seconds(self) -> float:
        return self._effective_batch_wait_timeout_seconds

    def connect_output(
        self,
        output: OutputPort,
        max_pending: int = 30,
    ) -> None:
        """Connect output port and initialize batch processing.

        Call this after __init__ but before accept(). The output port
        receives results in FIFO order (submission order, not completion order).

        Args:
            output: Output port to emit results to (sink adapter or next transform)
            max_pending: Maximum rows in flight before accept() blocks (backpressure)

        Raises:
            RuntimeError: If called more than once
        """
        if self._batch_initialized:
            raise RuntimeError("connect_output() already called")

        self.init_batch_processing(
            max_pending=max_pending,
            output=output,
            name=self.name,
            max_workers=max_pending,  # Match workers to max_pending
            batch_wait_timeout=self.longest_call_seconds,
        )
        self._batch_initialized = True

    def accept(self, row: PipelineRow, ctx: TransformContext) -> None:
        """Accept a row for processing.

        Submits the row to the batch processing pipeline. Returns quickly
        unless backpressure is applied (buffer full). Results flow through
        the output port in FIFO order.

        Args:
            row: Input row with fields to analyze
            ctx: Plugin context with token and landscape

        Raises:
            RuntimeError: If connect_output() was not called
        """
        if not self._batch_initialized:
            raise RuntimeError("connect_output() must be called before accept(). This wires up the output port for result emission.")
        self.accept_row(row, ctx, self._process_row)

    def process(
        self,
        row: PipelineRow,
        ctx: TransformContext,
    ) -> TransformResult:
        """Not supported - use accept() for row-level pipelining.

        This transform uses BatchTransformMixin for concurrent row processing
        with FIFO output ordering. Call accept() instead of process().

        Raises:
            NotImplementedError: Always, directing callers to use accept()
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} uses row-level pipelining. Use accept() instead of process(). See class docstring for usage."
        )

    def _execute_forward_invariant_probe_with_client(
        self,
        probe_rows: list[PipelineRow],
        ctx: TransformContext,
        *,
        client: Any,
    ) -> TransformResult:
        """Drive the single-row validation path with a hermetic HTTP client."""
        if len(probe_rows) != 1:
            raise FrameworkBugError(
                f"{self.__class__.__name__}.execute_forward_invariant_probe() "
                f"received {len(probe_rows)} rows; Azure safety probes require exactly 1 row."
            )

        had_client_override = "_get_http_client" in self.__dict__
        original_get_http_client = self._get_http_client
        state_id = ctx.state_id or "invariant-probe-state"
        token_id = ctx.token.token_id if ctx.token is not None else None

        def _fake_get_http_client(
            requested_state_id: str,
            *,
            token_id: str | None = None,
            ctx: TransformContext,
        ) -> Any:
            del requested_state_id, token_id
            return client

        try:
            self.__dict__["_get_http_client"] = _fake_get_http_client
            return self._process_single_with_state(
                probe_rows[0],
                state_id,
                token_id=token_id,
                ctx=ctx,
            )
        finally:
            if had_client_override:
                self.__dict__["_get_http_client"] = original_get_http_client
            else:
                self.__dict__.pop("_get_http_client", None)
            client.close()

    def _process_row(
        self,
        row: PipelineRow,
        ctx: TransformContext,
    ) -> TransformResult:
        """Process a single row. Called by worker threads.

        This is the processor function passed to accept_row(). It runs in
        the BatchTransformMixin's worker pool.
        """
        # Capture state_id at entry — ctx is mutable and shared across retry
        # attempts, so ctx.state_id can change between try and finally if a
        # timeout triggers a retry with a new state_id.
        state_id = ctx.state_id
        if state_id is None:
            raise RuntimeError("state_id is required for batch processing. Ensure transform is executed through the engine.")
        token_id = ctx.token.token_id if ctx.token is not None else None

        try:
            return self._process_single_with_state(row, state_id, token_id=token_id, ctx=ctx)
        finally:
            # Clean up cached HTTP client for this state_id
            with self._http_clients_lock:
                client = self._http_clients.pop(state_id, None)
            if client is not None:
                client.close()

    def _process_single_with_state(
        self,
        row: PipelineRow,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
    ) -> TransformResult:
        """Process a single row with explicit state_id.

        Validates configured fields before any external call, then delegates
        to _analyze_field() for API-specific analysis.
        Handles shared exception types (httpx errors, MalformedResponseError).
        """
        all_mode = self._fields == "all"
        validated_fields: list[tuple[str, str]] = []
        warnings: list[str] = []

        if all_mode:
            for field_name in row:
                collected = value_text(row[field_name], sort_keys=True)
                warning = unscanned_value_warning(field_name, collected)
                if warning is not None:
                    warnings.append(warning)

                if collected.nested:
                    if not any(collected.texts):
                        continue
                    text = "\n".join(collected.texts)
                elif collected.texts:
                    [text] = collected.texts
                else:
                    continue
                validated_fields.append((field_name, text))
        else:
            fields_to_scan = [self._fields] if isinstance(self._fields, str) else self._fields
            for field_name in fields_to_scan:
                if field_name not in row:
                    # Explicitly-configured field is missing — fail CLOSED.
                    # Security transform must not report "validated" when configured
                    # fields were never analyzed.
                    return TransformResult.error(
                        {"reason": "missing_field", "field": field_name},
                        retryable=False,
                    )

                value = row[field_name]
                if not isinstance(value, str):
                    # Explicitly-configured fields admit strings only. Objects and
                    # lists are expanded only by fields='all'.
                    return TransformResult.error(
                        {
                            "reason": "non_string_field",
                            "field": field_name,
                            "actual_type": type(value).__name__,
                        },
                        retryable=False,
                    )

                validated_fields.append((field_name, value))

        if not validated_fields:
            return TransformResult.error(
                {"reason": "no_scannable_fields"},
                retryable=False,
            )

        with exclude_limiter_waits() as waits:
            started_at = time.monotonic()

            def elapsed() -> float:
                return time.monotonic() - started_at - waits.waited_seconds()

            limit = RowTimeLimit(elapsed, session=ctx.call_mode_session, state_id=state_id, call_type=CallType.HTTP)
            for field_name, value in validated_fields:
                for text_part, part_index, part_count, part_start, part_end in iter_safety_text_parts(value):
                    # All fields and parts share one row budget. Only the last
                    # in-flight call may run beyond it, up to its HTTP timeout.
                    violation: TransformResult | None
                    if limit.reached(self._max_capacity_retry_seconds):
                        violation = self._row_deadline_result(field_name, limit)
                    else:
                        try:
                            violation = self._analyze_field_with_capacity_retry(
                                text_part,
                                field_name,
                                state_id,
                                token_id=token_id,
                                limit=limit,
                                ctx=ctx,
                            )
                        except PluginRetryableError as error:
                            if part_count == 1:
                                raise
                            raise PluginRetryableError(
                                f"{error}; field {field_name!r}, part {part_index} of {part_count}, characters [{part_start}, {part_end})",
                                retryable=error.retryable,
                                status_code=error.status_code,
                            ) from error
                    if violation is not None:
                        assert violation.reason is not None
                        add_safety_text_part_position(
                            violation.reason,
                            field_name=field_name,
                            part_index=part_index,
                            part_count=part_count,
                            part_start=part_start,
                            part_end=part_end,
                        )
                        return limit.confirm(violation) if violation.reason["reason"] == "retry_timeout" else violation

        # Pass through unchanged, under the node's declared contract. In
        # "all" mode, name only values or parts of values that were not sent.
        success_reason: TransformSuccessReason = {"action": "validated"}
        if warnings:
            success_reason["validation_warnings"] = warnings
        return TransformResult.success(
            PipelineRow(row.to_dict(), self._align_output_contract(self._apply_declared_output_field_contracts(row.contract))),
            success_reason=success_reason,
        )

    def _analyze_field_once(
        self,
        value: str,
        field_name: str,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
    ) -> TransformResult | None:
        """Run one Azure field analysis attempt and classify non-capacity failures."""
        try:
            return self._analyze_field(value, field_name, state_id, token_id=token_id, ctx=ctx)
        except LimiterWaitExceeded as e:
            return TransformResult.error(e.to_transform_error_reason(), retryable=False)
        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            if is_capacity_error(status_code):
                raise CapacityError(status_code, safe_http_error_text(str(e))) from e
            # HTTPX writes the redirect target into its message. The call record has it.
            message = (
                f"HTTP {status_code}: redirects are not followed" if e.response.has_redirect_location else safe_http_error_text(str(e))
            )
            return TransformResult.error(
                {
                    "reason": "api_error",
                    "error_type": "http_error",
                    "status_code": status_code,
                    "message": message,
                },
                retryable=False,
            )
        except httpx.RequestError as e:
            # Network errors are transient — re-raise for engine retry.
            # TransformResult.error(retryable=True) was dead code: the engine
            # retries by catching PluginRetryableError, not by inspecting results.
            raise PluginRetryableError(f"Azure API network error: {safe_http_error_text(str(e))}", retryable=True) from e
        except InvalidCallRequest:
            return TransformResult.error({"reason": "api_error", "error_type": "invalid_request"}, retryable=False)
        except HTTPResponseBodyRefused as e:
            return TransformResult.error(e.as_transform_reason(), retryable=False)
        except ResponseAdmissionError as e:
            reason: TransformErrorReason = {"reason": "api_error", "error_type": str(e)}
            if e.status_code is not None:
                reason["status_code"] = e.status_code
            return TransformResult.error(reason, retryable=False)
        except ResponseRefusedError as e:
            return TransformResult.error({"reason": "api_error", "error_type": e.reason.value}, retryable=False)
        except ContractResponseError as e:
            # Malformed API response — fail CLOSED, non-retryable
            # (response structure won't improve on retry)
            return TransformResult.error(
                {
                    "reason": "api_error",
                    "error_type": "malformed_response",
                    "message": str(e),
                },
                retryable=False,
            )

    def _analyze_field_with_capacity_retry(
        self,
        value: str,
        field_name: str,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
        limit: RowTimeLimit,
    ) -> TransformResult | None:
        """Retry Azure capacity responses within the row-scoped retry budget."""
        deadline = self._max_capacity_retry_seconds
        retry_delay = _CAPACITY_RETRY_INITIAL_DELAY_SECONDS

        while True:
            if self._capacity_retry_shutdown.is_set():
                return self._capacity_retry_shutdown_result(limit.elapsed())

            try:
                return self._analyze_field_once(value, field_name, state_id, token_id=token_id, ctx=ctx)
            except CapacityError as e:
                if self._capacity_retry_shutdown.is_set():
                    return self._capacity_retry_shutdown_result(limit.elapsed())

                if limit.reached(deadline):
                    return self._capacity_retry_timeout_result(e, limit)

                sleep_seconds = limit.pause(retry_delay, deadline)
                if sleep_seconds > 0 and self._capacity_retry_shutdown.wait(timeout=sleep_seconds):
                    return self._capacity_retry_shutdown_result(limit.elapsed())
                if limit.reached(deadline):
                    return self._capacity_retry_timeout_result(e, limit)

                retry_delay = min(retry_delay * 2.0, _CAPACITY_RETRY_MAX_DELAY_SECONDS)

    def _capacity_retry_shutdown_result(self, elapsed: float) -> TransformResult:
        """Build a row result for transform shutdown during capacity backoff."""
        return TransformResult.error(
            {
                "reason": "shutdown_requested",
                "error": "Azure safety capacity retry stopped because transform shutdown was requested",
                "elapsed_seconds": elapsed,
                "max_seconds": self._max_capacity_retry_seconds,
            },
            retryable=False,
        )

    def _row_deadline_result(self, field_name: str, limit: RowTimeLimit) -> TransformResult:
        """Build the row result for a field left unscanned because the row deadline passed."""
        return TransformResult.error(
            {
                "reason": "retry_timeout",
                "error": "Azure safety row deadline passed before all text of this field was checked",
                "error_type": "row_deadline_exceeded",
                "field": field_name,
                "elapsed_seconds": limit.spent(),
                "max_seconds": self._max_capacity_retry_seconds,
            },
            retryable=False,
        )

    def _capacity_retry_timeout_result(
        self,
        capacity_error: CapacityError,
        limit: RowTimeLimit,
    ) -> TransformResult:
        """Build the same retry_timeout row result shape as the pooled executor."""
        return TransformResult.error(
            {
                "reason": "retry_timeout",
                "error": str(capacity_error),
                "error_type": type(capacity_error).__name__,
                "elapsed_seconds": limit.spent(),
                "max_seconds": self._max_capacity_retry_seconds,
                "status_code": capacity_error.status_code,
            },
            retryable=False,
        )

    def _analyze_field(
        self,
        value: str,
        field_name: str,
        state_id: str,
        *,
        token_id: str | None = None,
        ctx: TransformContext,
    ) -> TransformResult | None:
        """Analyze a single field value. Subclasses must implement.

        Returns TransformResult.error if the field fails analysis, or None
        if it passes. May raise httpx.HTTPStatusError, httpx.RequestError,
        or MalformedResponseError — these are handled by the base class's
        _process_single_with_state().
        """
        raise NotImplementedError

    def _parse_external_json_response(self, response: httpx.Response, *, label: str) -> Any:
        """Parse an Azure JSON response body with the Tier-3 strict parser."""
        text = decode_response_text(response, media="json")
        data, parse_error = parse_json_strict(text)
        if parse_error is not None:
            raise MalformedResponseError(f"Invalid JSON in {label}: {parse_error}", reason=MalformedResponseReason.INVALID_JSON)
        return data

    def _get_http_client(self, state_id: str, *, ctx: TransformContext, token_id: str | None = None) -> Any:
        """Get or create audited HTTP client for a state_id.

        Clients are cached to preserve call_index across retries.
        This ensures uniqueness of (state_id, call_index) when the local
        capacity retry loop retries after CapacityError.

        Thread-safe: multiple workers can call this concurrently.
        """
        from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient

        with self._http_clients_lock:
            if state_id not in self._http_clients:
                if self._recorder is None:
                    raise RuntimeError(f"{self.name}: recorder not initialized — call on_start() before processing")
                self._http_clients[state_id] = AuditedHTTPClient(
                    post_effect=CallEffect.PAID,
                    member_token=ctx.require_member_token(),
                    work_item=ctx.require_work_item(),
                    execution=self._recorder,
                    state_id=state_id,
                    run_id=self._run_id,
                    telemetry_emit=self._telemetry_emit,
                    timeout=_AZURE_HTTP_TIMEOUT_SECONDS,
                    headers={
                        "Ocp-Apim-Subscription-Key": self._api_key,
                        "Content-Type": "application/json",
                    },
                    limiter=self._limiter,
                    call_mode_session=ctx.call_mode_session,
                    token_id=token_id,
                )
            return self._http_clients[state_id]

    def close(self) -> None:
        """Release resources."""
        self._capacity_retry_shutdown.set()

        # Shutdown batch processing infrastructure first
        if self._batch_initialized:
            self.shutdown_batch_processing()

        # Close all cached HTTP clients
        with self._http_clients_lock:
            for client in self._http_clients.values():
                client.close()
            self._http_clients.clear()

        self._recorder = None
