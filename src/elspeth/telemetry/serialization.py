"""Shared serialization utilities for telemetry exporters.

This module provides common serialization functions used by multiple exporters
(OTLP, Azure Monitor) to convert ELSPETH TelemetryEvents into formats suitable
for OpenTelemetry-compatible backends.

Public API:
- derive_trace_id: Generate consistent trace ID from run_id
- generate_span_id: Generate random span ID per OTel convention
- serialize_event_attributes: Convert event fields to span attributes
- SyntheticReadableSpan: ReadableSpan subclass for direct export
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from elspeth import __version__ as _elspeth_version
from elspeth.contracts.events import RunStarted

if TYPE_CHECKING:
    from elspeth.contracts.events import TelemetryEvent


def derive_trace_id(run_id: str, *, started_at: datetime | None = None) -> int:
    """Derive a consistent 128-bit trace ID from run identity.

    All events from the same run share the same trace ID, enabling
    distributed tracing correlation within a pipeline run.  When the durable
    run start is supplied, the high 32 bits carry its Unix epoch as required
    by AWS X-Ray while the remaining 96 bits retain the run hash.

    Args:
        run_id: Pipeline run identifier.
        started_at: Durable pipeline start time for X-Ray-compatible IDs.

    Returns:
        128-bit integer suitable for OpenTelemetry trace_id
    """
    hash_bytes = hashlib.sha256(run_id.encode()).digest()[:16]
    if started_at is None:
        return int.from_bytes(hash_bytes, byteorder="big")
    if not isinstance(started_at, datetime):
        raise TypeError("started_at must be a datetime")
    normalized = started_at.replace(tzinfo=UTC) if started_at.tzinfo is None else started_at.astimezone(UTC)
    epoch = int(normalized.timestamp())
    if epoch <= 0 or epoch >= 2**32:
        raise ValueError("started_at is outside the X-Ray epoch range")
    return (epoch << 96) | int.from_bytes(hash_bytes[4:], byteorder="big")


def generate_span_id() -> int:
    """Generate a random 64-bit span ID per OpenTelemetry convention.

    Uses cryptographically secure random bits, matching the standard
    OpenTelemetry SDK behavior. The previous deterministic derivation
    (hash of event type + timestamp + context fields) had collision risk
    for events without token_id/row_id at the same microsecond.

    Returns:
        Non-zero 64-bit integer suitable for OpenTelemetry span_id
    """
    span_id = secrets.randbits(64)
    # OpenTelemetry requires non-zero span_id
    return span_id if span_id != 0 else 1


def serialize_event_attributes(event: TelemetryEvent) -> dict[str, Any]:
    """Serialize event fields as span attributes.

    Shared by OTLP and Azure Monitor exporters. Handles type conversions
    for OpenTelemetry compatibility:
    - datetime -> ISO 8601 string
    - Enum -> value
    - dict -> JSON string (OTLP doesn't support nested attributes)
    - tuple -> list

    Args:
        event: The telemetry event

    Returns:
        Dictionary of attribute key-value pairs
    """
    data = event.to_dict()
    data["event_type"] = type(event).__name__

    result: dict[str, Any] = {}
    for key, value in data.items():
        if value is None:
            continue
        elif isinstance(value, datetime):
            result[key] = value.isoformat()
        elif isinstance(value, Enum):
            result[key] = value.value
        elif isinstance(value, dict):
            result[key] = json.dumps(value)
        elif isinstance(value, tuple):
            result[key] = list(value)
        else:
            result[key] = value

    return result


# OTLP is an operator-facing transport.  Keep this allowlist explicit so adding
# a new audit field (especially a request/response body) cannot silently make it
# an exported trace attribute.
_OTLP_ATTRIBUTE_ALLOWLIST = frozenset(
    {
        "event_type",
        "timestamp",
        "run_id",
        "row_id",
        "token_id",
        "node_id",
        "state_id",
        "operation_id",
        "config_hash",
        "source_plugin",
        "rate_limit_enabled",
        "rate_limit_default_requests_per_minute",
        "rate_limit_default_limiter_wait_seconds",
        "rate_limit_service_count",
        "rate_limit_services",
        "rate_limit_truncated",
        "plugin_name",
        "status",
        "duration_ms",
        "row_count",
        "phase",
        "action",
        "field_count",
        "normalization_version",
        "content_hash",
        "input_hash",
        "output_hash",
        "routing_mode",
        "destinations",
        "outcome",
        "path",
        "sink_name",
        "call_type",
        "latency_ms",
        "limiter_wait_ms",
        "request_hash",
        "response_hash",
        "token_usage",
        # Typed per-invocation plugin statistics; no content-bearing fields.
        "pages_fetched",
        "rows_yielded",
        "rows_rejected",
        "load_state",
        "total_queries",
        "total_chunks",
        "quarantine_count",
        "score_count",
        "score_mean",
        "score_std",
        "total_written",
        "total_bytes",
    }
)
_MAX_OTLP_ATTRIBUTE_CHARS = 256
_AWS_ACCOUNT_ID_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")


def _safe_otlp_attribute_value(value: Any) -> bool:
    """Return whether a serialized value is bounded and non-secret-shaped."""
    if isinstance(value, str):
        lowered = value.casefold()
        return (
            len(value) <= _MAX_OTLP_ATTRIBUTE_CHARS
            and all(ch.isprintable() for ch in value)
            and "://" not in value
            and not value.startswith(("/", "\\"))
            and "bearer " not in lowered
            and "credential" not in lowered
            and "password" not in lowered
            and "secret" not in lowered
            and "arn:aws:" not in lowered
            and _AWS_ACCOUNT_ID_RE.search(value) is None
        )
    if isinstance(value, list):
        return len(value) <= 32 and all(_safe_otlp_attribute_value(item) for item in value)
    return isinstance(value, bool | int | float)


def serialize_otlp_event_attributes(event: TelemetryEvent) -> dict[str, Any]:
    """Serialize only bounded, non-content event fields for OTLP traces.

    The generic audit DTO remains complete; this projection is deliberately
    narrower.  Payloads, provider strings, field-resolution maps, URLs, local
    paths, exception text, bearer material, and AWS identifiers never cross the
    OTLP boundary.
    """
    serialized = serialize_event_attributes(event)
    if isinstance(event, RunStarted):
        # One JSON string per service keeps the list within the existing OTLP
        # bounds. Check each raw name too, before JSON escaping can obscure it.
        policy = event.rate_limit_policy
        services = []
        for service in policy.services:
            if not _safe_otlp_attribute_value(service.name):
                continue
            value = json.dumps(
                {
                    "name": service.name,
                    "requests_per_minute": service.requests_per_minute,
                    "limiter_wait_seconds": service.limiter_wait_seconds,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if _safe_otlp_attribute_value(value):
                services.append(value)
        serialized.update(
            rate_limit_enabled=policy.enabled,
            rate_limit_default_requests_per_minute=policy.default_requests_per_minute,
            rate_limit_default_limiter_wait_seconds=(
                policy.default_limiter_wait_seconds if policy.default_limiter_wait_seconds is not None else "none"
            ),
            rate_limit_service_count=policy.service_count,
            rate_limit_services=services,
            rate_limit_truncated=policy.truncated or len(services) != policy.service_count,
        )
    return {key: value for key, value in serialized.items() if key in _OTLP_ATTRIBUTE_ALLOWLIST and _safe_otlp_attribute_value(value)}


# Conditional import for proper inheritance - opentelemetry is optional
try:
    from opentelemetry.sdk.trace import ReadableSpan as _ReadableSpanBase
except ImportError:
    _ReadableSpanBase = object  # type: ignore[misc,assignment]  # fallback when opentelemetry is not installed


class SyntheticReadableSpan(_ReadableSpanBase):
    """A ReadableSpan subclass for direct export of ELSPETH telemetry events.

    OpenTelemetry's ReadableSpan is typically created by the SDK during
    normal tracing operations. Since we're converting ELSPETH events to
    spans post-hoc, we create ReadableSpan instances directly.

    Inherits from ReadableSpan to ensure type compatibility with exporters.
    """

    def __init__(
        self,
        name: str,
        context: Any,  # SpanContext
        attributes: dict[str, Any],
        start_time: int,
        end_time: int,
        kind: Any,  # SpanKind
        parent: Any | None = None,  # SpanContext for reconstructed hierarchy
        resource: Any | None = None,  # Resource - optional, defaults to empty
        status: Any | None = None,  # Status - optional, defaults to OK
    ) -> None:
        # Import SDK types for parent __init__
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope
        from opentelemetry.trace import Status, StatusCode

        # Use provided resource or create empty default
        span_resource = resource if resource is not None else Resource.create({})

        # Call parent __init__ with appropriate defaults
        super().__init__(
            name=name,
            context=context,
            parent=parent,
            resource=span_resource,
            attributes=attributes,
            events=(),
            links=(),
            kind=kind,
            instrumentation_scope=InstrumentationScope(
                name="elspeth.telemetry",
                version=_elspeth_version,
            ),
            status=status if status is not None else Status(StatusCode.OK),
            start_time=start_time,
            end_time=end_time,
        )


__all__ = [
    "SyntheticReadableSpan",
    "derive_trace_id",
    "generate_span_id",
    "serialize_event_attributes",
    "serialize_otlp_event_attributes",
]
