"""OTLP exporter for telemetry events.

Exports telemetry events via OpenTelemetry Protocol (OTLP) to any compatible
backend: Jaeger, Tempo, Datadog, Honeycomb, etc.

Converts ELSPETH TelemetryEvents to OpenTelemetry Spans and ships them via gRPC.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from ipaddress import ip_address
from time import time_ns
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import structlog
from opentelemetry.sdk.trace.export import SpanExportResult

from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus, RunFinished, RunStarted
from elspeth.contracts.http_header_values import is_admissible_http_header_value
from elspeth.telemetry.errors import TELEMETRY_TRANSPORT_ERRORS, TelemetryExporterError
from elspeth.telemetry.exporter_secrets import ExporterSecretDeclaration
from elspeth.telemetry.protocols import ExporterDeliveryMetrics
from elspeth.telemetry.resource_identity import is_aws_ecs_name, is_aws_resource_label, is_aws_task_revision, is_release_identity
from elspeth.telemetry.serialization import (
    SyntheticReadableSpan,
    derive_trace_id,
    generate_span_id,
    serialize_otlp_event_attributes,
)

if TYPE_CHECKING:
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    from elspeth.contracts.events import TelemetryEvent

logger = structlog.get_logger(__name__)

_MAX_RESOURCE_IDENTITY_CHARS = 128
_MAX_BATCH_SIZE = 10_000
_MAX_TRACKED_TRACE_RUNS = 10_000
_GRPC_METADATA_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _configuration_error(field: str, check: str) -> TelemetryExporterError:
    """Build a static validation error that cannot echo untrusted config."""
    return TelemetryExporterError("otlp", f"'{field}' {check}")


def _is_loopback_hostname(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validate_endpoint(value: object) -> str:
    if type(value) is not str:
        raise _configuration_error("endpoint", "must be an HTTP(S) URL")
    if not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _configuration_error("endpoint", "must be an HTTP(S) URL without control characters")
    try:
        parsed = urlsplit(value)
        # Accessing port performs urllib's range/shape validation.
        _ = parsed.port
    except ValueError as exc:
        raise _configuration_error("endpoint", "must be a well-formed HTTP(S) URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise _configuration_error("endpoint", "must be a credential-free HTTP(S) URL without query or fragment")
    if parsed.scheme == "http" and not _is_loopback_hostname(parsed.hostname):
        raise _configuration_error("endpoint", "must use HTTPS unless it targets the local loopback interface")
    return value


def _validate_headers(raw_headers: object) -> tuple[tuple[str, str], ...] | None:
    """Prepare configured text metadata. Leave absent or empty options to the SDK."""
    if raw_headers is None:
        return None
    if not isinstance(raw_headers, Mapping):
        raise _configuration_error("headers", "must be a mapping or null")

    headers: dict[str, str] = {}
    for key, value in raw_headers.items():
        if type(key) is not str or _GRPC_METADATA_NAME.fullmatch(key) is None:
            raise _configuration_error("headers", "names must contain only ASCII letters, digits, dots, underscores or hyphens")
        name = key.lower()
        if name.endswith("-bin"):
            raise _configuration_error("headers", "does not support binary gRPC metadata")
        if name in headers:
            raise _configuration_error("headers", "names must be unique after conversion to lowercase")
        if type(value) is not str or not is_admissible_http_header_value(value):
            raise _configuration_error("headers", "values must be printable ASCII strings without leading or trailing spaces")
        headers[name] = value
    return tuple(headers.items()) if headers else None


def _validate_resource_identity(field: str, value: object, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if type(value) is not str:
        raise _configuration_error(field, "must be a bounded string")
    if (
        not value.strip()
        or value != value.strip()
        or len(value) > _MAX_RESOURCE_IDENTITY_CHARS
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise _configuration_error(field, "must be a non-blank bounded string without control characters")
    return value


class OTLPExporter(ExporterSecretDeclaration):
    """Export telemetry events via OpenTelemetry Protocol.

    Converts ELSPETH TelemetryEvents to OTLP spans and ships to any
    OTLP-compatible backend (Jaeger, Tempo, Datadog, Honeycomb, etc.).

    Configuration options:
        endpoint: OTLP endpoint URL (required). For gRPC, typically port 4317.
        headers: Optional mapping of gRPC text metadata (e.g., authorization)
        batch_size: Number of events to buffer before export (default: 100)

    Flushing occurs on batch_size threshold or explicit flush() call.

    Example configuration:
        telemetry:
          enabled: true
          exporters:
            - name: otlp
              options:
                endpoint: http://localhost:4317
                headers:
                  authorization: "Bearer ${OTEL_TOKEN}"
                batch_size: 100

    Thread safety:
        Assumes single-threaded access. Buffer is not thread-safe.
    """

    _name = "otlp"
    secret_option_mapping_fields = frozenset({"headers"})

    def __init__(self) -> None:
        """Initialize unconfigured exporter."""
        self._endpoint: str | None = None
        self._batch_size: int = 100
        self._span_exporter: OTLPSpanExporter | None = None
        self._buffer: list[TelemetryEvent] = []
        self._configured: bool = False
        self._resource: Any = None
        self._attempted = 0
        self._delivered = 0
        self._failed = 0
        self._dropped = 0
        self._consecutive_failures = 0
        self._last_success_unix_nano: int | None = None
        self._lifecycle_failures = 0
        self._trace_started_at: dict[str, datetime] = {}
        self._fresh_run_ids: set[str] = set()
        self._fresh_run_finished_ids: set[str] = set()
        self._fresh_run_span_completed_ids: set[str] = set()

    @property
    def name(self) -> str:
        """Exporter name for configuration reference."""
        return self._name

    @property
    def resource(self) -> Any:
        """Immutable OpenTelemetry resource applied to every synthetic span."""
        return self._resource

    @property
    def delivery_metrics(self) -> ExporterDeliveryMetrics:
        """Return a copy of delivery accounting; buffered is never delivered."""
        return {
            "attempted": self._attempted,
            "delivered": self._delivered,
            "failed": self._failed,
            "dropped": self._dropped,
            "pending": len(self._buffer),
            "consecutive_failures": self._consecutive_failures,
            "last_success_unix_nano": self._last_success_unix_nano,
            "lifecycle_failures": self._lifecycle_failures,
        }

    def configure(self, config: Mapping[str, Any]) -> None:
        """Configure the exporter with settings from pipeline configuration.

        Args:
            config: Exporter-specific configuration dict containing:
                - endpoint (required): OTLP gRPC endpoint URL
                - headers (optional): Dict of header key-value pairs
                - batch_size (optional): Buffer size before auto-flush (default: 100)

        Raises:
            TelemetryExporterError: If a setting is invalid or OpenTelemetry
                packages are not installed
        """
        if "endpoint" not in config:
            raise TelemetryExporterError(
                self._name,
                "OTLP exporter requires 'endpoint' in config",
            )

        endpoint = _validate_endpoint(config["endpoint"])

        headers = _validate_headers(config.get("headers"))

        batch_size = config.get("batch_size", 100)
        if type(batch_size) is not int or not 1 <= batch_size <= _MAX_BATCH_SIZE:
            raise _configuration_error("batch_size", "must be an integer between 1 and 10000")

        service_name = _validate_resource_identity("service_name", config.get("service_name", "elspeth"), required=True)
        assert service_name is not None
        service_version = _validate_resource_identity("service_version", config.get("service_version"), required=False)
        deployment_environment = _validate_resource_identity("deployment_environment", config.get("deployment_environment"), required=False)
        cloud_provider = _validate_resource_identity("cloud_provider", config.get("cloud_provider"), required=False)
        aws_ecs_cluster_name = _validate_resource_identity("aws_ecs_cluster_name", config.get("aws_ecs_cluster_name"), required=False)
        aws_ecs_service_name = _validate_resource_identity("aws_ecs_service_name", config.get("aws_ecs_service_name"), required=False)
        aws_ecs_task_family = _validate_resource_identity("aws_ecs_task_family", config.get("aws_ecs_task_family"), required=False)
        aws_ecs_task_revision = _validate_resource_identity("aws_ecs_task_revision", config.get("aws_ecs_task_revision"), required=False)

        aws_identity_configured = cloud_provider == "aws" or any(
            value is not None for value in (aws_ecs_cluster_name, aws_ecs_service_name, aws_ecs_task_family, aws_ecs_task_revision)
        )
        if aws_identity_configured:
            for field, value in (("service_name", service_name), ("deployment_environment", deployment_environment)):
                if value is not None and not is_aws_resource_label(value):
                    raise _configuration_error(field, "must be a bounded AWS-safe resource label, not an ARN or account identity")
        if service_version is not None and aws_identity_configured and not is_release_identity(service_version):
            raise _configuration_error("service_version", "must be a bounded AWS release identity, not an ARN or account identity")
        for field, value in (
            ("aws_ecs_cluster_name", aws_ecs_cluster_name),
            ("aws_ecs_service_name", aws_ecs_service_name),
            ("aws_ecs_task_family", aws_ecs_task_family),
        ):
            if value is not None and not is_aws_ecs_name(value):
                raise _configuration_error(field, "must be a name-only bounded AWS deployment identity")
        if aws_ecs_task_revision is not None and not is_aws_task_revision(aws_ecs_task_revision):
            raise _configuration_error("aws_ecs_task_revision", "must be a positive bounded task-definition revision")

        from opentelemetry.sdk.resources import Resource

        resource_attributes = {"service.name": service_name}
        if service_version is not None:
            resource_attributes["service.version"] = service_version
        if deployment_environment is not None:
            resource_attributes["deployment.environment"] = deployment_environment
        if cloud_provider is not None:
            resource_attributes["cloud.provider"] = cloud_provider
        if aws_ecs_cluster_name is not None:
            resource_attributes["aws.ecs.cluster.name"] = aws_ecs_cluster_name
        if aws_ecs_service_name is not None:
            resource_attributes["aws.ecs.service.name"] = aws_ecs_service_name
        if aws_ecs_task_family is not None:
            resource_attributes["aws.ecs.task.family"] = aws_ecs_task_family
        if aws_ecs_task_revision is not None:
            resource_attributes["aws.ecs.task.revision"] = aws_ecs_task_revision

        self._endpoint = endpoint
        self._batch_size = batch_size
        self._resource = Resource(resource_attributes)

        # Import and initialize the OTLP exporter
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

            self._span_exporter = OTLPSpanExporter(
                endpoint=self._endpoint,
                headers=headers,
            )
        except ImportError as e:
            raise TelemetryExporterError(
                self._name,
                f"OpenTelemetry OTLP exporter not installed: {e}. Install with: uv pip install opentelemetry-exporter-otlp-proto-grpc",
            ) from e

        self._configured = True
        self._buffer = []
        self._attempted = 0
        self._delivered = 0
        self._failed = 0
        self._dropped = 0
        self._consecutive_failures = 0
        self._last_success_unix_nano = None
        self._lifecycle_failures = 0
        self._reset_trace_registry()

    def export(self, event: TelemetryEvent) -> bool | None:
        """Export a single telemetry event.

        Events are buffered until batch_size is reached, then flushed.
        Handled transport failures return False so TelemetryManager can account
        for them without crashing the pipeline.

        Args:
            event: The telemetry event to export
        """
        if not self._configured:
            self._attempted += 1
            self._failed += 1
            self._dropped += 1
            self._consecutive_failures += 1
            logger.warning(
                "OTLP exporter not configured, dropping event",
                event_type=type(event).__name__,
            )
            return False

        try:
            self._buffer.append(event)
            self._attempted += 1
            if len(self._buffer) >= self._batch_size:
                return self._flush_batch()
        except Exception as e:
            if not isinstance(e, TELEMETRY_TRANSPORT_ERRORS):
                raise  # Programming error — must crash
            logger.warning(
                "Failed to buffer telemetry event",
                exporter=self._name,
                event_type=type(event).__name__,
                error_type=type(e).__name__,
            )
            return False
        return None

    def _flush_batch(self) -> bool | None:
        """Convert buffered events to spans and export via OTLP.

        Called internally when buffer reaches batch_size, and
        externally via flush(). Returns False when a handled transport failure
        prevents delivery.
        """
        if not self._buffer:
            logger.debug(
                "OTLP flush requested with empty buffer",
                exporter=self._name,
            )
            return None

        if not self._span_exporter:
            batch_count = len(self._buffer)
            logger.warning("OTLP exporter not initialized, dropping batch")
            self._failed += batch_count
            self._dropped += batch_count
            self._consecutive_failures += 1
            self._buffer.clear()
            return False

        batch_count = len(self._buffer)
        try:
            spans = [self._event_to_span(e) for e in self._buffer]
            result = self._span_exporter.export(spans)
            if result == SpanExportResult.FAILURE:
                self._failed += batch_count
                self._dropped += batch_count
                self._consecutive_failures += 1
                logger.warning(
                    "OTLP exporter reported failed status",
                    exporter=self._name,
                    span_count=len(spans),
                )
                return False
            self._delivered += batch_count
            self._consecutive_failures = 0
            self._last_success_unix_nano = time_ns()
        except Exception as e:
            if not isinstance(e, TELEMETRY_TRANSPORT_ERRORS):
                raise  # Programming error — must crash
            logger.warning(
                "Failed to export OTLP batch",
                exporter=self._name,
                span_count=len(self._buffer),
                error_type=type(e).__name__,
            )
            self._failed += batch_count
            self._dropped += batch_count
            self._consecutive_failures += 1
            return False
        finally:
            self._buffer.clear()
        return None

    def _event_to_span(self, event: TelemetryEvent) -> SyntheticReadableSpan:
        """Convert TelemetryEvent to OpenTelemetry ReadableSpan.

        Mapping:
        - span.name = event class name (e.g., "TransformCompleted")
        - span.start_time = event.timestamp (converted to nanoseconds)
        - span.end_time = start_time (instant span - events are points in time)
        - span.attributes = all event fields as attributes
        - span.trace_id = derived from run_id (consistent within run)
        - span.span_id = derived from event-specific IDs

        Args:
            event: The telemetry event to convert

        Returns:
            ReadableSpan-compatible object suitable for OTLP export
        """
        from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

        event_type = type(event)
        if event_type is EngineSpanCompleted:
            engine_event = cast("EngineSpanCompleted", event)
            self._bind_trace_started_at(engine_event.run_id, engine_event.trace_started_at)
            span = self._engine_event_to_span(engine_event)
            if engine_event.name is EngineSpanName.RUN:
                self._record_run_span_completed(engine_event.run_id)
            return span

        # X-Ray interprets the high trace-ID word as the trace-start epoch.
        # Remember the first durable lifecycle timestamp so every later span
        # for the run preserves the same identity.
        if event_type is RunStarted:
            run_started = cast("RunStarted", event)
            self._bind_trace_started_at(run_started.run_id, run_started.timestamp)
            self._fresh_run_ids.add(run_started.run_id)
        elif event.run_id not in self._trace_started_at:
            # Standalone/custom telemetry may not include RunStarted. Its first
            # observed event still needs a structurally valid trace identity.
            self._bind_trace_started_at(event.run_id, event.timestamp)
        started_at = self._trace_started_at[event.run_id]
        trace_id = derive_trace_id(event.run_id, started_at=started_at)
        span_id = generate_span_id()

        # Convert timestamp to nanoseconds since epoch
        # OpenTelemetry expects timestamps in nanoseconds
        if event.timestamp.tzinfo is None:
            # Assume UTC for naive timestamps
            ts = event.timestamp.replace(tzinfo=UTC)
        else:
            ts = event.timestamp
        timestamp_ns = int(ts.timestamp() * 1_000_000_000)

        # Build attributes from event fields
        attributes = self._serialize_event_attributes(event)
        status = Status(StatusCode.ERROR if _event_failed(event) else StatusCode.OK)

        # Create span context
        span_context = SpanContext(
            trace_id=trace_id,
            span_id=span_id,
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )

        # Create a ReadableSpan directly
        # Note: ReadableSpan is typically created by the SDK during tracing,
        # but we can construct one for export purposes
        span = SyntheticReadableSpan(
            name=type(event).__name__,
            context=span_context,
            attributes=attributes,
            start_time=timestamp_ns,
            end_time=timestamp_ns,  # Instant span
            kind=SpanKind.INTERNAL,
            resource=self._resource,
            status=status,
        )

        if event_type is RunFinished:
            run_finished = cast("RunFinished", event)
            self._record_run_finished(run_finished.run_id)

        return span

    def _bind_trace_started_at(self, run_id: str, started_at: datetime) -> None:
        """Bind or verify one run's durable trace origin."""
        normalized = started_at.replace(tzinfo=UTC) if started_at.tzinfo is None else started_at.astimezone(UTC)
        if run_id in self._trace_started_at:
            existing = self._trace_started_at[run_id]
            if existing != normalized:
                raise TelemetryExporterError(self._name, "run trace start changed after binding")
            return
        if len(self._trace_started_at) >= _MAX_TRACKED_TRACE_RUNS:
            raise TelemetryExporterError(self._name, "active trace identity capacity exceeded")
        self._trace_started_at[run_id] = normalized

    def _record_run_finished(self, run_id: str) -> None:
        """Record the terminal point; fresh runs await their enclosing span."""
        if run_id not in self._fresh_run_ids:
            self._clear_trace_state(run_id)
            return
        if run_id in self._fresh_run_span_completed_ids:
            self._clear_trace_state(run_id)
            return
        self._fresh_run_finished_ids.add(run_id)

    def _record_run_span_completed(self, run_id: str) -> None:
        """Record the enclosing span; fresh runs await their terminal point."""
        if run_id not in self._fresh_run_ids:
            self._clear_trace_state(run_id)
            return
        if run_id in self._fresh_run_finished_ids:
            self._clear_trace_state(run_id)
            return
        self._fresh_run_span_completed_ids.add(run_id)

    def _clear_trace_state(self, run_id: str) -> None:
        """Remove every registry entry for one terminal run."""
        if run_id in self._trace_started_at:
            del self._trace_started_at[run_id]
        if run_id in self._fresh_run_ids:
            self._fresh_run_ids.remove(run_id)
        if run_id in self._fresh_run_finished_ids:
            self._fresh_run_finished_ids.remove(run_id)
        if run_id in self._fresh_run_span_completed_ids:
            self._fresh_run_span_completed_ids.remove(run_id)

    def _reset_trace_registry(self) -> None:
        """Discard exporter-local correlation state at a lifecycle boundary."""
        self._trace_started_at.clear()
        self._fresh_run_ids.clear()
        self._fresh_run_finished_ids.clear()
        self._fresh_run_span_completed_ids.clear()

    def _engine_event_to_span(self, event: EngineSpanCompleted) -> SyntheticReadableSpan:
        """Reconstruct one completed engine span without opening a new SDK span."""
        from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

        trace_id = derive_trace_id(event.run_id, started_at=event.trace_started_at)
        trace_flags = TraceFlags(TraceFlags.SAMPLED)
        span_context = SpanContext(
            trace_id=trace_id,
            span_id=int(event.span_id, 16),
            is_remote=False,
            trace_flags=trace_flags,
        )
        parent = None
        if event.parent_span_id is not None:
            parent = SpanContext(
                trace_id=trace_id,
                span_id=int(event.parent_span_id, 16),
                is_remote=False,
                trace_flags=trace_flags,
            )

        attributes: dict[str, Any] = dict(event.attributes)
        attributes["run_id"] = event.run_id
        attributes["event_type"] = type(event).__name__
        if event.exception_type is not None:
            attributes["exception_type"] = event.exception_type

        return SyntheticReadableSpan(
            name=event.name.value,
            context=span_context,
            parent=parent,
            attributes=attributes,
            start_time=int(event.started_at.timestamp() * 1_000_000_000),
            end_time=int(event.timestamp.timestamp() * 1_000_000_000),
            kind=SpanKind.INTERNAL,
            resource=self._resource,
            status=Status(StatusCode.ERROR if event.status is EngineSpanStatus.ERROR else StatusCode.OK),
        )

    @staticmethod
    def _serialize_event_attributes(event: TelemetryEvent) -> dict[str, Any]:
        """Serialize event fields as span attributes."""
        return serialize_otlp_event_attributes(event)

    def flush(self) -> bool | None:
        """Flush any buffered events to the OTLP endpoint.

        Called periodically and at pipeline shutdown to ensure events
        are delivered. Returns False for a handled transport failure.
        """
        try:
            return self._flush_batch()
        except Exception as e:
            if not isinstance(e, TELEMETRY_TRANSPORT_ERRORS):
                raise  # Programming error — must crash
            logger.warning(
                "Failed to flush OTLP exporter",
                exporter=self._name,
                error_type=type(e).__name__,
            )
            return False

    def close(self) -> None:
        """Release resources held by the exporter.

        Flushes any remaining buffered events and shuts down the
        underlying OTLP exporter. Idempotent - safe to call multiple times.
        """
        self.flush()
        if self._span_exporter:
            try:
                self._span_exporter.shutdown()
            except Exception as e:
                if not isinstance(e, TELEMETRY_TRANSPORT_ERRORS):
                    raise  # Programming error — must crash
                logger.warning(
                    "Failed to shutdown OTLP exporter",
                    exporter=self._name,
                    error_type=type(e).__name__,
                )
                self._lifecycle_failures += 1
            self._span_exporter = None
        self._reset_trace_registry()
        self._configured = False


def _event_failed(event: TelemetryEvent) -> bool:
    """Map closed result enums to OTel status without copying error text."""
    from elspeth.contracts.enums import CallStatus, RunStatus
    from elspeth.contracts.events import ExternalCallCompleted, RunFinished

    if isinstance(event, RunFinished):
        return event.status not in {RunStatus.COMPLETED, RunStatus.EMPTY}
    if isinstance(event, ExternalCallCompleted):
        return event.status is not CallStatus.SUCCESS
    return False
