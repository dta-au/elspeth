# tests/telemetry/exporters/test_otlp.py
"""Tests for OTLP telemetry exporter.

Tests cover:
- Configuration validation (endpoint required, batch_size > 0)
- Event buffering and batch export
- Event-to-span conversion (trace_id, span_id derivation)
- Attribute serialization (datetime, enum, dict, tuple handling)
- Flush and close lifecycle
- Error handling (export failures don't crash pipeline)
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult

from elspeth.contracts import RawCallPayload, TokenCompleted, TokenUsage
from elspeth.contracts.enums import CallStatus, CallType, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.events import (
    EngineSpanCompleted,
    EngineSpanName,
    EngineSpanStatus,
    ExternalCallCompleted,
    PhaseAction,
    PhaseChanged,
    PipelinePhase,
    RunFinished,
    RunStarted,
)
from elspeth.telemetry.errors import TelemetryExporterError
from elspeth.telemetry.exporters.otlp import OTLPExporter
from elspeth.telemetry.serialization import derive_trace_id, generate_span_id

# Path to patch OTLPSpanExporter - must be at the source location
OTLP_EXPORTER_PATCH = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter.OTLPSpanExporter"


class _CallRecorder:
    def __init__(self, *, return_value: Any = None) -> None:
        self.return_value = return_value
        self.side_effect: BaseException | None = None
        self.call_args: tuple[tuple[Any, ...], dict[str, Any]] | None = None
        self.call_args_list: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args = (args, kwargs)
        self.call_args_list.append(self.call_args)
        if self.side_effect is not None:
            raise self.side_effect
        return self.return_value

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    def assert_not_called(self) -> None:
        assert self.call_count == 0

    def assert_called_once(self) -> None:
        assert self.call_count == 1


class _OTLPExporterDouble:
    def __init__(self) -> None:
        self.export = _CallRecorder(return_value=SpanExportResult.SUCCESS)
        self.shutdown = _CallRecorder()


class TestTraceIdDerivation:
    """Tests for trace_id derivation from run_id."""

    def test_same_run_id_produces_same_trace_id(self) -> None:
        """Consistent run_id produces consistent trace_id."""
        run_id = "run-12345"
        trace_id_1 = derive_trace_id(run_id)
        trace_id_2 = derive_trace_id(run_id)
        assert trace_id_1 == trace_id_2

    def test_different_run_ids_produce_different_trace_ids(self) -> None:
        """Different run_ids produce different trace_ids."""
        trace_id_1 = derive_trace_id("run-12345")
        trace_id_2 = derive_trace_id("run-67890")
        assert trace_id_1 != trace_id_2

    def test_trace_id_is_128_bit_integer(self) -> None:
        """Trace ID is a positive 128-bit integer."""
        trace_id = derive_trace_id("run-12345")
        assert isinstance(trace_id, int)
        assert trace_id > 0
        assert trace_id < 2**128

    def test_xray_compatible_trace_id_uses_durable_run_start_epoch(self) -> None:
        """The high 32 bits carry X-Ray's trace-start Unix epoch."""
        started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)

        trace_id = derive_trace_id("run-12345", started_at=started_at)

        assert trace_id >> 96 == int(started_at.timestamp())
        assert trace_id & (2**96 - 1) == derive_trace_id("run-12345") & (2**96 - 1)


class TestSpanIdGeneration:
    """Tests for random span_id generation."""

    def test_span_id_is_64_bit_integer(self) -> None:
        """Span ID is a positive 64-bit integer."""
        span_id = generate_span_id()
        assert isinstance(span_id, int)
        assert span_id > 0
        assert span_id < 2**64

    def test_span_ids_are_unique(self) -> None:
        """Consecutive span IDs do not collide."""
        ids = {generate_span_id() for _ in range(1000)}
        assert len(ids) == 1000

    def test_span_id_is_nonzero(self) -> None:
        """Span ID is never zero (OTel requirement)."""
        for _ in range(100):
            assert generate_span_id() != 0


class TestOTLPExporterConfiguration:
    """Tests for OTLPExporter configuration."""

    def test_name_property(self) -> None:
        """Exporter name is 'otlp'."""
        exporter = OTLPExporter()
        assert exporter.name == "otlp"

    def test_missing_endpoint_raises(self) -> None:
        """Configuration without endpoint raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with pytest.raises(TelemetryExporterError) as exc_info:
            exporter.configure({})
        assert "endpoint" in str(exc_info.value)

    @pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer secret-token"}])
    def test_cleartext_remote_endpoint_is_rejected_without_echo(self, headers: dict[str, str]) -> None:
        exporter = OTLPExporter()

        with pytest.raises(TelemetryExporterError) as exc_info:
            exporter.configure({"endpoint": "http://collector.invalid:4317", "headers": headers})

        message = str(exc_info.value)
        assert "endpoint" in message
        assert "collector.invalid" not in message
        assert "secret-token" not in message

    @pytest.mark.parametrize(
        "endpoint",
        [
            "http://localhost:4317",
            "http://127.0.0.1:4317",
            "http://[::1]:4317",
        ],
    )
    def test_cleartext_loopback_endpoint_is_accepted(self, endpoint: str) -> None:
        exporter = OTLPExporter()

        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure({"endpoint": endpoint})

        mock_exporter_class.assert_called_once_with(endpoint=endpoint, headers=None)

    def test_tls_remote_endpoint_is_accepted(self) -> None:
        exporter = OTLPExporter()

        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure({"endpoint": "https://collector.invalid:4317"})

        mock_exporter_class.assert_called_once_with(endpoint="https://collector.invalid:4317", headers=None)

    @pytest.mark.parametrize(
        "endpoint",
        [
            "",
            "not-a-url",
            "ftp://collector.invalid:4317",
            "http://user:password@collector.invalid:4317",
            "http://collector.invalid:4317/path?credential=secret",
            "http://collector.invalid:4317/path#secret",
            "http://collector.invalid:4317\nX-Header: secret",
            "http://:4317",
        ],
    )
    def test_invalid_endpoint_is_rejected_without_echo(self, endpoint: str) -> None:
        exporter = OTLPExporter()

        with pytest.raises(TelemetryExporterError) as exc_info:
            exporter.configure({"endpoint": endpoint})

        message = str(exc_info.value)
        assert "endpoint" in message
        if endpoint:
            assert endpoint not in message
        assert "credential=secret" not in message
        assert "password" not in message

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("service_name", ""),
            ("service_name", "contains\ncontrol"),
            ("service_name", "x" * 129),
            ("service_version", "\tbad"),
            ("deployment_environment", " "),
            ("cloud_provider", "aws\r"),
        ],
    )
    def test_invalid_resource_identity_is_rejected_without_echo(self, field: str, value: str) -> None:
        exporter = OTLPExporter()

        with pytest.raises(TelemetryExporterError) as exc_info:
            exporter.configure({"endpoint": "http://localhost:4317", field: value})

        message = str(exc_info.value)
        assert field in message
        if value.strip():
            assert value not in message

    def test_boolean_batch_size_is_rejected(self) -> None:
        exporter = OTLPExporter()

        with pytest.raises(TelemetryExporterError, match="batch_size"):
            exporter.configure({"endpoint": "http://localhost:4317", "batch_size": True})

    def test_batch_size_has_bounded_upper_limit(self) -> None:
        exporter = OTLPExporter()

        with pytest.raises(TelemetryExporterError, match="batch_size"):
            exporter.configure({"endpoint": "http://localhost:4317", "batch_size": 10_001})

    def test_invalid_batch_size_raises(self) -> None:
        """batch_size < 1 raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            with pytest.raises(TelemetryExporterError) as exc_info:
                exporter.configure({"endpoint": "http://localhost:4317", "batch_size": 0})
            assert "batch_size" in str(exc_info.value)

    def test_negative_batch_size_raises(self) -> None:
        """Negative batch_size raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            with pytest.raises(TelemetryExporterError) as exc_info:
                exporter.configure({"endpoint": "http://localhost:4317", "batch_size": -5})
            assert "batch_size" in str(exc_info.value)

    def test_non_string_endpoint_raises(self) -> None:
        """Non-string endpoint raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            with pytest.raises(TelemetryExporterError) as exc_info:
                exporter.configure({"endpoint": 4317})
            assert "endpoint" in str(exc_info.value)

    def test_non_dict_headers_raises(self) -> None:
        """Non-dict headers raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            with pytest.raises(TelemetryExporterError) as exc_info:
                exporter.configure({"endpoint": "http://localhost:4317", "headers": "Authorization: token"})
            assert "headers" in str(exc_info.value)

    @pytest.mark.parametrize(
        "headers",
        [
            {1: "sample"},
            {"": "sample"},
            {"x sample": "sample"},
            {"x!sample": "sample"},
            {"x-sample\n": "sample"},
            {"x-sample-\N{KELVIN SIGN}": "sample"},
            {"x-sample-BIN": "sample"},
            {"x-sample": "first", "X-Sample": "second"},
            {"x-sample": 123},
            {"x-sample": b"sample"},
            {"x-sample": "samplé"},
            {"x-sample": "sample\nline"},
            {"x-sample": "sample\tvalue"},
            {"x-sample": "sample\x7f"},
            {"x-sample": " sample"},
            {"x-sample": "sample "},
        ],
    )
    def test_invalid_headers_rejected_before_sdk_setup(self, headers: dict[object, object]) -> None:
        with patch(OTLP_EXPORTER_PATCH) as sdk, pytest.raises(TelemetryExporterError, match="headers") as exc_info:
            OTLPExporter().configure({"endpoint": "http://localhost:4317", "headers": {"x-first": "initial", **headers}})

        sdk.assert_not_called()
        assert "sample" not in str(exc_info.value).lower()
        assert "initial" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_shared_value_rule_controls_otlp_sender(self) -> None:
        """Change only the admission decision for an otherwise valid metadata pair."""
        endpoint = "http://localhost:4317"
        config = {"endpoint": endpoint, "headers": {"x-label": "sample"}}
        with patch(OTLP_EXPORTER_PATCH) as sdk:
            with (
                patch("elspeth.telemetry.exporters.otlp.is_admissible_http_header_value", return_value=False) as admit,
                pytest.raises(TelemetryExporterError, match="headers"),
            ):
                OTLPExporter().configure(config)
            admit.assert_called_once_with("sample")
            sdk.assert_not_called()

            OTLPExporter().configure(config)
            sdk.assert_called_once_with(endpoint=endpoint, headers=(("x-label", "sample"),))

    def test_non_int_batch_size_raises(self) -> None:
        """Non-integer batch_size raises TelemetryExporterError."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            with pytest.raises(TelemetryExporterError) as exc_info:
                exporter.configure({"endpoint": "http://localhost:4317", "batch_size": "100"})
            assert "batch_size" in str(exc_info.value)

    def test_valid_configuration(self) -> None:
        """Valid configuration initializes exporter."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_instance = _OTLPExporterDouble()
            mock_exporter_class.return_value = mock_instance

            exporter.configure(
                {
                    "endpoint": "http://localhost:4317",
                    "headers": {"Authorization": "Bearer token123", "x.Example_1": "", "x-label": "A  B~"},
                    "batch_size": 50,
                }
            )

            mock_exporter_class.assert_called_once_with(
                endpoint="http://localhost:4317",
                headers=(("authorization", "Bearer token123"), ("x.example_1", ""), ("x-label", "A  B~")),
            )

    @pytest.mark.parametrize(
        ("options", "trace_headers", "expected"),
        [
            ({}, "x-name=trace%20value", "trace value"),
            ({"headers": None}, "x-name=trace%20value", "trace value"),
            ({"headers": {}}, "", "global"),
            ({"headers": {"X-Name": "configured"}}, "x-name=trace", "configured"),
        ],
    )
    def test_grpc_header_precedence(
        self, monkeypatch: pytest.MonkeyPatch, options: dict[str, object], trace_headers: str, expected: str
    ) -> None:
        """Check the effective metadata at the SDK's gRPC boundary."""
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-name=global")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", trace_headers)
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_INSECURE", "true")
        with patch("opentelemetry.exporter.otlp.proto.grpc.exporter.insecure_channel") as channel:
            exporter = OTLPExporter()
            exporter.configure({"endpoint": "http://localhost:4317", **options})
            exporter.export(RunStarted(timestamp=datetime(2026, 1, 1, tzinfo=UTC), run_id="test", config_hash="hash", source_plugin="csv"))
            exporter.close()

        send = channel.return_value.unary_unary.return_value
        send.assert_called_once()
        assert send.call_args.kwargs["metadata"] == (("x-name", expected),)

    def test_default_batch_size(self) -> None:
        """Default batch_size is 100."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure({"endpoint": "http://localhost:4317"})
            assert exporter._batch_size == 100

    def test_no_headers_configuration(self) -> None:
        """Configuration without headers passes None to SDK."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure({"endpoint": "http://localhost:4317"})
            mock_exporter_class.assert_called_once_with(
                endpoint="http://localhost:4317",
                headers=None,
            )

    def test_resource_configuration_is_bounded_and_explicit(self) -> None:
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure(
                {
                    "endpoint": "http://localhost:4317",
                    "service_name": "elspeth-web",
                    "service_version": "0.7.1",
                    "deployment_environment": "production",
                    "cloud_provider": "aws",
                    "aws_ecs_cluster_name": "elspeth-production",
                    "aws_ecs_service_name": "elspeth-web",
                    "aws_ecs_task_family": "elspeth-web-task",
                    "aws_ecs_task_revision": "42",
                }
            )

        assert dict(exporter.resource.attributes) == {
            "service.name": "elspeth-web",
            "service.version": "0.7.1",
            "deployment.environment": "production",
            "cloud.provider": "aws",
            "aws.ecs.cluster.name": "elspeth-production",
            "aws.ecs.service.name": "elspeth-web",
            "aws.ecs.task.family": "elspeth-web-task",
            "aws.ecs.task.revision": "42",
        }

    @pytest.mark.parametrize(
        ("field", "raw_value"),
        [
            ("service_name", "arn:aws:ecs:ap-southeast-2:123456789012:service/elspeth-web"),
            ("service_name", "123456789012"),
            ("service_name", "elspeth-123456789012-web"),
            ("deployment_environment", "arn:aws:ecs:ap-southeast-2:123456789012:cluster/production"),
            ("deployment_environment", "123456789012"),
            ("deployment_environment", "prod-123456789012-blue"),
        ],
    )
    def test_aws_profile_rejects_arn_and_account_resource_labels(self, field: str, raw_value: str) -> None:
        exporter = OTLPExporter()
        config = {
            "endpoint": "http://127.0.0.1:4317",
            "service_name": "elspeth-web",
            "deployment_environment": "production",
            "cloud_provider": "aws",
            field: raw_value,
        }

        with pytest.raises(TelemetryExporterError, match=field) as caught:
            exporter.configure(config)

        assert raw_value not in str(caught.value)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("service_name", "elspeth-web"),
            ("service_name", "orders.api_v2"),
            pytest.param("service_name", "s" * 128, id="service-128-char-boundary"),
            ("deployment_environment", "production"),
            ("deployment_environment", "prod-blue"),
            pytest.param("deployment_environment", "e" * 128, id="environment-128-char-boundary"),
        ],
    )
    def test_aws_profile_accepts_safe_resource_labels(self, field: str, value: str) -> None:
        exporter = OTLPExporter()
        config = {
            "endpoint": "http://127.0.0.1:4317",
            "service_name": "elspeth-web",
            "deployment_environment": "production",
            "cloud_provider": "aws",
            field: value,
        }

        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure(config)

        attribute_name = "service.name" if field == "service_name" else "deployment.environment"
        assert exporter.resource.attributes[attribute_name] == value

    def test_non_aws_profile_preserves_generic_resource_labels(self) -> None:
        exporter = OTLPExporter()

        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_exporter_class.return_value = _OTLPExporterDouble()
            exporter.configure(
                {
                    "endpoint": "http://127.0.0.1:4317",
                    "service_name": "team/service:blue",
                    "deployment_environment": "staging/eu:1",
                }
            )

        assert exporter.resource.attributes["service.name"] == "team/service:blue"
        assert exporter.resource.attributes["deployment.environment"] == "staging/eu:1"

    @pytest.mark.parametrize(
        ("field", "raw_value"),
        [
            ("service_version", "arn:aws:ecr:ap-southeast-2:123456789012:repository/elspeth"),
            ("aws_ecs_cluster_name", "arn:aws:ecs:ap-southeast-2:123456789012:cluster/elspeth-production"),
            ("aws_ecs_service_name", "elspeth-123456789012-service"),
            ("aws_ecs_task_family", "task-definition/elspeth-web"),
            ("aws_ecs_task_revision", "123456789012"),
        ],
    )
    def test_aws_resource_identity_rejects_arns_accounts_and_non_names(self, field: str, raw_value: str) -> None:
        exporter = OTLPExporter()
        config = {
            "endpoint": "http://127.0.0.1:4317",
            "service_version": "git-deadbeef",
            "cloud_provider": "aws",
            "aws_ecs_cluster_name": "elspeth-production",
            "aws_ecs_service_name": "elspeth-web",
            "aws_ecs_task_family": "elspeth-web-task",
            "aws_ecs_task_revision": "42",
            field: raw_value,
        }

        with pytest.raises(TelemetryExporterError, match=field) as caught:
            exporter.configure(config)

        assert raw_value not in str(caught.value)


class TestOTLPExporterBuffering:
    """Tests for event buffering and batch export."""

    def _create_configured_exporter(self, batch_size: int = 100) -> tuple[OTLPExporter, _OTLPExporterDouble]:
        """Create a configured exporter with mocked OTLP SDK."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_instance = _OTLPExporterDouble()
            mock_exporter_class.return_value = mock_instance
            exporter.configure(
                {
                    "endpoint": "http://localhost:4317",
                    "batch_size": batch_size,
                }
            )
        return exporter, mock_instance

    def test_events_buffered_until_batch_size(self) -> None:
        """Events are buffered until batch_size is reached."""
        exporter, mock_sdk = self._create_configured_exporter(batch_size=3)

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )

        # First two events: buffered, not exported
        exporter.export(event)
        exporter.export(event)
        mock_sdk.export.assert_not_called()
        assert len(exporter._buffer) == 2

        # Third event: triggers batch export
        exporter.export(event)
        mock_sdk.export.assert_called_once()
        assert len(exporter._buffer) == 0

    def test_buffered_events_are_attempted_but_not_delivered(self) -> None:
        exporter, _ = self._create_configured_exporter(batch_size=3)
        event = RunStarted(timestamp=datetime.now(UTC), run_id="run-123", config_hash="abc", source_plugin="csv")

        exporter.export(event)
        exporter.export(event)

        assert exporter.delivery_metrics == {
            "attempted": 2,
            "delivered": 0,
            "failed": 0,
            "dropped": 0,
            "pending": 2,
            "consecutive_failures": 0,
            "last_success_unix_nano": None,
            "lifecycle_failures": 0,
        }

    def test_successful_batch_accounts_for_every_member_once(self) -> None:
        exporter, _ = self._create_configured_exporter(batch_size=2)
        event = RunStarted(timestamp=datetime.now(UTC), run_id="run-123", config_hash="abc", source_plugin="csv")

        exporter.export(event)
        exporter.export(event)

        metrics = exporter.delivery_metrics
        assert metrics["attempted"] == 2
        assert metrics["delivered"] == 2
        assert metrics["failed"] == 0
        assert metrics["dropped"] == 0
        assert metrics["pending"] == 0
        assert metrics["consecutive_failures"] == 0
        assert isinstance(metrics["last_success_unix_nano"], int)

    def test_failed_batch_accounts_for_every_cleared_member_once(self) -> None:
        exporter, sdk = self._create_configured_exporter(batch_size=3)
        sdk.export.return_value = SpanExportResult.FAILURE
        event = RunStarted(timestamp=datetime.now(UTC), run_id="run-123", config_hash="abc", source_plugin="csv")

        exporter.export(event)
        exporter.export(event)
        result = exporter.export(event)

        assert result is False
        assert exporter.delivery_metrics == {
            "attempted": 3,
            "delivered": 0,
            "failed": 3,
            "dropped": 3,
            "pending": 0,
            "consecutive_failures": 1,
            "last_success_unix_nano": None,
            "lifecycle_failures": 0,
        }

    def test_flush_exports_partial_batch(self) -> None:
        """flush() exports buffered events even if batch_size not reached."""
        exporter, mock_sdk = self._create_configured_exporter(batch_size=100)

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )

        exporter.export(event)
        exporter.export(event)
        mock_sdk.export.assert_not_called()

        exporter.flush()
        mock_sdk.export.assert_called_once()
        # Verify 2 spans were exported
        exported_spans = mock_sdk.export.call_args[0][0]
        assert len(exported_spans) == 2

    def test_flush_is_noop_when_buffer_empty(self) -> None:
        """flush() is a no-op when buffer is empty."""
        exporter, mock_sdk = self._create_configured_exporter()
        exporter.flush()
        mock_sdk.export.assert_not_called()

    def test_flush_logs_ack_when_buffer_empty(self) -> None:
        """flush() logs acknowledgment when there are no buffered events."""
        exporter, mock_sdk = self._create_configured_exporter()

        with patch("elspeth.telemetry.exporters.otlp.logger.debug") as mock_debug:
            exporter.flush()

        mock_sdk.export.assert_not_called()
        mock_debug.assert_called_once_with(
            "OTLP flush requested with empty buffer",
            exporter="otlp",
        )

    def test_export_without_configure_logs_warning(self) -> None:
        """export() without configure() logs warning and continues."""
        exporter = OTLPExporter()
        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )

        # Should not raise
        exporter.export(event)
        # Buffer should be empty (not configured)
        assert len(exporter._buffer) == 0


class TestOTLPExporterSpanConversion:
    """Tests for event-to-span conversion."""

    def _create_configured_exporter(self) -> tuple[OTLPExporter, _OTLPExporterDouble]:
        """Create a configured exporter with mocked OTLP SDK."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_instance = _OTLPExporterDouble()
            mock_exporter_class.return_value = mock_instance
            exporter.configure(
                {
                    "endpoint": "http://localhost:4317",
                    "batch_size": 1,  # Export immediately for testing
                }
            )
        return exporter, mock_instance

    def test_span_name_is_event_class_name(self) -> None:
        """Span name is the event class name."""
        exporter, mock_sdk = self._create_configured_exporter()

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        assert exported_spans[0].name == "RunStarted"

    def test_span_trace_id_derived_from_run_id(self) -> None:
        """Span trace_id is derived from run_id."""
        exporter, mock_sdk = self._create_configured_exporter()

        started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)
        event = RunStarted(
            timestamp=started_at,
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        expected_trace_id = derive_trace_id("run-123", started_at=started_at)
        assert exported_spans[0].context.trace_id == expected_trace_id

    def test_engine_span_preserves_duration_identity_parent_and_canonical_trace_start(self) -> None:
        """Completed engine spans retain the hierarchy created in the engine."""
        exporter, mock_sdk = self._create_configured_exporter()
        trace_started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)
        started_at = datetime(2026, 7, 24, 1, 2, 4, 123456, tzinfo=UTC)
        completed_at = datetime(2026, 7, 24, 1, 2, 5, 654321, tzinfo=UTC)
        event = EngineSpanCompleted(
            timestamp=completed_at,
            run_id="run-engine-span",
            name=EngineSpanName.TRANSFORM,
            started_at=started_at,
            trace_started_at=trace_started_at,
            span_id="1234567890abcdef",
            parent_span_id="fedcba0987654321",
            status=EngineSpanStatus.OK,
            exception_type=None,
            attributes={"plugin.name": "field_mapper", "token.ids": ("token-1", "token-2")},
        )

        exporter.export(event)

        span = mock_sdk.export.call_args[0][0][0]
        assert span.name == "transform"
        assert span.start_time == int(started_at.timestamp() * 1_000_000_000)
        assert span.end_time == int(completed_at.timestamp() * 1_000_000_000)
        assert span.context.trace_id == derive_trace_id("run-engine-span", started_at=trace_started_at)
        assert span.context.span_id == int("1234567890abcdef", 16)
        assert span.parent is not None
        assert span.parent.trace_id == span.context.trace_id
        assert span.parent.span_id == int("fedcba0987654321", 16)
        assert span.attributes["plugin.name"] == "field_mapper"
        assert span.attributes["token.ids"] == ("token-1", "token-2")

    def test_joined_run_engine_span_binds_following_lifecycle_identity_without_run_started(self) -> None:
        exporter, mock_sdk = self._create_configured_exporter()
        trace_started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)
        exporter.export(
            EngineSpanCompleted(
                timestamp=trace_started_at + timedelta(seconds=2),
                run_id="joined-run",
                name=EngineSpanName.ROW,
                started_at=trace_started_at + timedelta(seconds=1),
                trace_started_at=trace_started_at,
                span_id="1234567890abcdef",
                parent_span_id=None,
                status=EngineSpanStatus.OK,
                exception_type=None,
                attributes={"row.id": "row-1", "token.id": "token-1"},
            )
        )
        exporter.export(
            RunFinished(
                timestamp=trace_started_at + timedelta(seconds=3),
                run_id="joined-run",
                status=RunStatus.COMPLETED,
                row_count=1,
                duration_ms=3000.0,
            )
        )

        exported = [call[0][0][0] for call in mock_sdk.export.call_args_list]
        assert len(exported) == 2
        assert exported[0].context.trace_id == exported[1].context.trace_id
        assert "joined-run" not in exporter._trace_started_at
        assert "joined-run" not in exporter._fresh_run_ids

    def test_failed_engine_span_sets_error_status_with_safe_exception_type_only(self) -> None:
        exporter, mock_sdk = self._create_configured_exporter()
        timestamp = datetime(2026, 7, 24, 1, 2, 5, tzinfo=UTC)
        event = EngineSpanCompleted(
            timestamp=timestamp,
            run_id="run-engine-span",
            name=EngineSpanName.SINK,
            started_at=timestamp,
            trace_started_at=timestamp,
            span_id="1234567890abcdef",
            parent_span_id=None,
            status=EngineSpanStatus.ERROR,
            exception_type="ValueError",
            attributes={"plugin.name": "csv"},
        )

        exporter.export(event)

        span = mock_sdk.export.call_args[0][0][0]
        assert span.status.status_code.name == "ERROR"
        assert span.status.description is None
        assert span.attributes["exception_type"] == "ValueError"
        assert not any("message" in key or "stack" in key for key in span.attributes)

    def test_run_finish_reuses_run_start_trace_id_and_retains_origin_until_close(self) -> None:
        """A fresh run awaits its enclosing run span, bounded by exporter close."""
        exporter, mock_sdk = self._create_configured_exporter()
        started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)
        exporter.export(RunStarted(timestamp=started_at, run_id="run-123", config_hash="abc", source_plugin="csv"))
        exporter.export(
            RunFinished(
                timestamp=started_at.replace(minute=5),
                run_id="run-123",
                status=RunStatus.COMPLETED,
                row_count=1,
                duration_ms=177_000,
            )
        )

        start_span = mock_sdk.export.call_args_list[0][0][0][0]
        finish_span = mock_sdk.export.call_args_list[1][0][0][0]
        assert start_span.context.trace_id == finish_span.context.trace_id
        assert finish_span.context.trace_id >> 96 == int(started_at.timestamp())
        assert "run-123" in exporter._trace_started_at
        assert "run-123" in exporter._fresh_run_ids
        assert "run-123" in exporter._fresh_run_finished_ids

        exporter.close()

        assert "run-123" not in exporter._trace_started_at
        assert "run-123" not in exporter._fresh_run_ids
        assert "run-123" not in exporter._fresh_run_finished_ids

    @pytest.mark.parametrize("terminal_order", ["finish-first", "run-span-first"])
    def test_fresh_run_terminal_pair_keeps_one_trace_then_releases_registry(self, terminal_order: str) -> None:
        """RunFinished and the enclosing run span may arrive in either order."""
        exporter, mock_sdk = self._create_configured_exporter()
        run_id = f"run-terminal-{terminal_order}"
        trace_started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)
        run_finished = RunFinished(
            timestamp=trace_started_at + timedelta(seconds=3),
            run_id=run_id,
            status=RunStatus.COMPLETED,
            row_count=1,
            duration_ms=3000.0,
        )
        run_span = EngineSpanCompleted(
            timestamp=trace_started_at + timedelta(seconds=4),
            run_id=run_id,
            name=EngineSpanName.RUN,
            started_at=trace_started_at,
            trace_started_at=trace_started_at,
            span_id="1234567890abcdef",
            parent_span_id=None,
            status=EngineSpanStatus.OK,
            exception_type=None,
            attributes={"run.id": run_id},
        )

        exporter.export(RunStarted(timestamp=trace_started_at, run_id=run_id, config_hash="abc", source_plugin="csv"))
        if terminal_order == "finish-first":
            exporter.export(run_finished)
            exporter.export(run_span)
        else:
            exporter.export(run_span)
            exporter.export(run_finished)

        exported = [call[0][0][0] for call in mock_sdk.export.call_args_list]
        assert len({span.context.trace_id for span in exported}) == 1
        assert run_id not in exporter._trace_started_at
        assert run_id not in exporter._fresh_run_ids
        assert run_id not in exporter._fresh_run_finished_ids
        assert run_id not in exporter._fresh_run_span_completed_ids

    def test_export_phase_between_run_finished_and_run_span_keeps_durable_trace_origin(self) -> None:
        exporter, mock_sdk = self._create_configured_exporter()
        run_id = "run-terminal-export-phase"
        trace_started_at = datetime(2026, 7, 24, 1, 2, 3, tzinfo=UTC)

        exporter.export(RunStarted(timestamp=trace_started_at, run_id=run_id, config_hash="abc", source_plugin="csv"))
        exporter.export(
            RunFinished(
                timestamp=trace_started_at + timedelta(seconds=3),
                run_id=run_id,
                status=RunStatus.COMPLETED,
                row_count=1,
                duration_ms=3000.0,
            )
        )
        exporter.export(
            PhaseChanged(
                timestamp=trace_started_at + timedelta(seconds=4),
                run_id=run_id,
                phase=PipelinePhase.EXPORT,
                action=PhaseAction.EXPORTING,
            )
        )
        exporter.export(
            EngineSpanCompleted(
                timestamp=trace_started_at + timedelta(seconds=5),
                run_id=run_id,
                name=EngineSpanName.RUN,
                started_at=trace_started_at,
                trace_started_at=trace_started_at,
                span_id="1234567890abcdef",
                parent_span_id=None,
                status=EngineSpanStatus.OK,
                exception_type=None,
                attributes={"run.id": run_id},
            )
        )

        exported = [call[0][0][0] for call in mock_sdk.export.call_args_list]
        assert len(exported) == 4
        assert len({span.context.trace_id for span in exported}) == 1
        assert run_id not in exporter._trace_started_at
        assert run_id not in exporter._fresh_run_ids

    def test_span_attributes_contain_event_fields(self) -> None:
        """Span attributes contain all event fields."""
        exporter, mock_sdk = self._create_configured_exporter()

        event = RunStarted(
            timestamp=datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC),
            run_id="run-123",
            config_hash="abc123",
            source_plugin="csv_source",
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes

        assert attrs["run_id"] == "run-123"
        assert attrs["config_hash"] == "abc123"
        assert attrs["source_plugin"] == "csv_source"
        assert attrs["event_type"] == "RunStarted"

    def test_span_has_configured_resource_identity(self) -> None:
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            sdk = _OTLPExporterDouble()
            mock_exporter_class.return_value = sdk
            exporter.configure(
                {
                    "endpoint": "http://127.0.0.1:4317",
                    "batch_size": 1,
                    "service_name": "elspeth",
                    "service_version": "0.7.1",
                    "deployment_environment": "production",
                    "cloud_provider": "aws",
                    "aws_ecs_cluster_name": "elspeth-production",
                    "aws_ecs_service_name": "elspeth-web",
                    "aws_ecs_task_family": "elspeth-web-task",
                    "aws_ecs_task_revision": "42",
                }
            )

        exporter.export(RunStarted(timestamp=datetime.now(UTC), run_id="run-123", config_hash="abc", source_plugin="csv"))
        span = sdk.export.call_args[0][0][0]
        assert dict(span.resource.attributes) == {
            "service.name": "elspeth",
            "service.version": "0.7.1",
            "deployment.environment": "production",
            "cloud.provider": "aws",
            "aws.ecs.cluster.name": "elspeth-production",
            "aws.ecs.service.name": "elspeth-web",
            "aws.ecs.task.family": "elspeth-web-task",
            "aws.ecs.task.revision": "42",
        }

    @pytest.mark.parametrize(
        "event",
        [
            RunFinished(
                timestamp=datetime.now(UTC),
                run_id="run-failed",
                status=RunStatus.FAILED,
                row_count=1,
                duration_ms=5.0,
            ),
            ExternalCallCompleted(
                timestamp=datetime.now(UTC),
                run_id="run-call",
                state_id="state-1",
                call_type=CallType.HTTP,
                provider="http",
                status=CallStatus.ERROR,
                latency_ms=5.0,
            ),
        ],
    )
    def test_failed_result_sets_error_status_without_description(self, event: object) -> None:
        exporter, sdk = self._create_configured_exporter()

        exporter.export(event)  # type: ignore[arg-type]

        span = sdk.export.call_args[0][0][0]
        assert span.status.status_code.name == "ERROR"
        assert span.status.description is None

    def test_successful_result_sets_ok_status(self) -> None:
        exporter, sdk = self._create_configured_exporter()
        exporter.export(
            RunFinished(
                timestamp=datetime.now(UTC),
                run_id="run-ok",
                status=RunStatus.COMPLETED,
                row_count=1,
                duration_ms=5.0,
            )
        )

        span = sdk.export.call_args[0][0][0]
        assert span.status.status_code.name == "OK"
        assert span.status.description is None

    def test_empty_run_sets_ok_status(self) -> None:
        exporter, sdk = self._create_configured_exporter()
        exporter.export(
            RunFinished(
                timestamp=datetime.now(UTC),
                run_id="run-empty",
                status=RunStatus.EMPTY,
                row_count=0,
                duration_ms=5.0,
            )
        )

        span = sdk.export.call_args[0][0][0]
        assert span.status.status_code.name == "OK"
        assert span.status.description is None

    def test_attribute_allowlist_excludes_content_and_transport_material(self) -> None:
        sentinel = "SENTINEL_RAW_SECRET_CONTENT"
        exporter, sdk = self._create_configured_exporter()
        event = ExternalCallCompleted(
            timestamp=datetime.now(UTC),
            run_id="run-safe-correlation",
            state_id="state-1",
            call_type=CallType.HTTP,
            provider=f"https://user:{sentinel}@example.invalid/path",
            status=CallStatus.ERROR,
            latency_ms=5.0,
            request_hash="request-hash",
            response_hash="response-hash",
            request_payload=RawCallPayload({"url": f"https://example.invalid/{sentinel}", "Authorization": f"Bearer {sentinel}"}),
            response_payload=RawCallPayload({"body": sentinel, "exception": f"/tmp/{sentinel}"}),
        )

        exporter.export(event)

        span = sdk.export.call_args[0][0][0]
        attrs = dict(span.attributes)
        rendered = repr(attrs)
        assert attrs["run_id"] == "run-safe-correlation"
        assert attrs["call_type"] == "http"
        assert attrs["status"] == "error"
        assert attrs["request_hash"] == "request-hash"
        assert attrs["response_hash"] == "response-hash"
        assert "provider" not in attrs
        assert "request_payload" not in attrs
        assert "response_payload" not in attrs
        assert sentinel not in rendered
        assert "https://" not in rendered
        assert "Bearer" not in rendered
        assert "/tmp/" not in rendered

    def test_datetime_serialized_as_iso8601(self) -> None:
        """datetime fields are serialized as ISO 8601 strings."""
        exporter, mock_sdk = self._create_configured_exporter()

        ts = datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC)
        event = RunStarted(
            timestamp=ts,
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes
        assert attrs["timestamp"] == "2024-01-15T10:30:00+00:00"

    def test_enum_serialized_as_value(self) -> None:
        """Enum fields are serialized as their string values."""
        exporter, mock_sdk = self._create_configured_exporter()

        event = RunFinished(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            status=RunStatus.COMPLETED,
            row_count=100,
            duration_ms=5000.0,
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes
        assert attrs["status"] == "completed"

    def test_tuple_serialized_as_list(self) -> None:
        """Tuple fields are serialized as lists."""
        exporter, mock_sdk = self._create_configured_exporter()

        # GateEvaluated has destinations as tuple
        from elspeth.contracts import GateEvaluated
        from elspeth.contracts.enums import RoutingMode

        event = GateEvaluated(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            row_id="row-1",
            token_id="token-1",
            node_id="gate-1",
            plugin_name="threshold_gate",
            routing_mode=RoutingMode.MOVE,
            destinations=("sink_a", "sink_b"),
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes
        assert attrs["destinations"] == ["sink_a", "sink_b"]

    def test_none_fields_omitted(self) -> None:
        """None fields are omitted from attributes."""
        exporter, mock_sdk = self._create_configured_exporter()

        event = TokenCompleted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            row_id="row-1",
            token_id="token-1",
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            sink_name=None,
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes
        assert "sink_name" not in attrs

    def test_dict_serialized_as_json(self) -> None:
        """Dict fields are serialized as JSON strings (OTLP limitation)."""
        exporter, mock_sdk = self._create_configured_exporter()

        from elspeth.contracts.enums import CallStatus, CallType
        from elspeth.contracts.events import ExternalCallCompleted

        event = ExternalCallCompleted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            state_id="state-1",
            call_type=CallType.LLM,
            provider="azure-openai",
            status=CallStatus.SUCCESS,
            latency_ms=150.0,
            token_usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
        )
        exporter.export(event)

        exported_spans = mock_sdk.export.call_args[0][0]
        attrs = exported_spans[0].attributes
        # Frozen dataclass → dict via asdict() → JSON string
        import json

        token_usage = json.loads(attrs["token_usage"])
        assert token_usage == {"prompt_tokens": 100, "completion_tokens": 50}


class TestOTLPExporterLifecycle:
    """Tests for exporter lifecycle (close, error handling)."""

    def _create_configured_exporter(self) -> tuple[OTLPExporter, _OTLPExporterDouble]:
        """Create a configured exporter with mocked OTLP SDK."""
        exporter = OTLPExporter()
        with patch(OTLP_EXPORTER_PATCH) as mock_exporter_class:
            mock_instance = _OTLPExporterDouble()
            mock_exporter_class.return_value = mock_instance
            exporter.configure(
                {
                    "endpoint": "http://localhost:4317",
                    "batch_size": 100,
                }
            )
        return exporter, mock_instance

    def test_close_flushes_buffer(self) -> None:
        """close() flushes any remaining buffered events."""
        exporter, mock_sdk = self._create_configured_exporter()

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        exporter.close()
        mock_sdk.export.assert_called_once()

    def test_close_shuts_down_sdk_exporter(self) -> None:
        """close() calls shutdown on the underlying SDK exporter."""
        exporter, mock_sdk = self._create_configured_exporter()
        exporter.close()
        mock_sdk.shutdown.assert_called_once()

    def test_close_is_idempotent(self) -> None:
        """close() can be called multiple times safely."""
        exporter, mock_sdk = self._create_configured_exporter()
        exporter.close()
        exporter.close()  # Should not raise
        # shutdown called only once (exporter set to None after first close)
        mock_sdk.shutdown.assert_called_once()

    def test_export_failure_reports_handled_failure(self) -> None:
        """Export transport failures are reported without raising."""
        exporter, mock_sdk = self._create_configured_exporter()
        mock_sdk.export.side_effect = ConnectionError("Network error")

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )

        exporter._batch_size = 1
        result = exporter.export(event)  # Triggers export which fails
        assert result is False
        # Buffer should be cleared despite failure
        assert len(exporter._buffer) == 0

    def test_flush_failure_reports_handled_failure(self) -> None:
        """flush() transport failures are reported without raising."""
        exporter, mock_sdk = self._create_configured_exporter()
        mock_sdk.export.side_effect = ConnectionError("Network error")

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        result = exporter.flush()
        assert result is False

    def test_sdk_failure_status_reports_handled_failure(self) -> None:
        """SDK failure return values are delivery failures, not successful flushes."""
        exporter, mock_sdk = self._create_configured_exporter()
        mock_sdk.export.return_value = SpanExportResult.FAILURE

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter.export(event)

        result = exporter.flush()
        assert result is False

    def test_close_failure_does_not_raise(self) -> None:
        """close() shutdown failures are logged but don't raise."""
        exporter, mock_sdk = self._create_configured_exporter()
        mock_sdk.shutdown.side_effect = ConnectionError("Shutdown error")

        # Should not raise
        exporter.close()

    def test_programming_error_in_export_crashes(self) -> None:
        """Programming errors (non-transport) must crash — not be swallowed."""
        exporter, mock_sdk = self._create_configured_exporter()
        mock_sdk.export.side_effect = ValueError("Bad payload construction")

        event = RunStarted(
            timestamp=datetime.now(UTC),
            run_id="run-123",
            config_hash="abc",
            source_plugin="csv",
        )
        exporter._buffer.append(event)

        with pytest.raises(ValueError, match="Bad payload construction"):
            exporter._flush_batch()


class TestOTLPExporterRegistration:
    """Tests for plugin registration."""

    def test_exporter_in_builtin_plugin(self) -> None:
        """OTLPExporter is registered in BuiltinExportersPlugin."""
        from elspeth.telemetry.exporters import BuiltinExportersPlugin, OTLPExporter

        plugin = BuiltinExportersPlugin()
        exporters = plugin.elspeth_get_exporters()
        assert OTLPExporter in exporters

    def test_exporter_in_package_all(self) -> None:
        """OTLPExporter is exported from package __all__."""
        from elspeth.telemetry import exporters

        assert "OTLPExporter" in exporters.__all__


class TestSyntheticSpanSDKCompatibility:
    """Tests that verify SyntheticReadableSpan works with actual SDK encoder.

    These tests catch SDK compatibility issues that mocked tests would miss.
    """

    def test_synthetic_span_encodes_with_sdk(self) -> None:
        """Verify SyntheticReadableSpan works with actual OTLP encoder.

        This test catches SDK compatibility issues that mocked tests would miss.
        The SDK encoder accesses properties like dropped_attributes, dropped_events,
        and dropped_links that a mocked test would not exercise.
        """
        from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
        from opentelemetry.trace import SpanContext, SpanKind, TraceFlags

        from elspeth.telemetry.serialization import SyntheticReadableSpan

        # Create a span context
        span_context = SpanContext(
            trace_id=0x12345678901234567890123456789012,
            span_id=0x1234567890123456,
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )

        # Create a synthetic span
        span = SyntheticReadableSpan(
            name="TestEvent",
            context=span_context,
            attributes={"test_key": "test_value", "count": 42},
            start_time=1700000000000000000,  # nanoseconds
            end_time=1700000000000000000,
            kind=SpanKind.INTERNAL,
        )

        # Verify encoding doesn't raise - this exercises all properties
        # including dropped_attributes, dropped_events, dropped_links
        result = encode_spans([span])
        assert result is not None
        # Verify we got a proper protobuf message
        assert hasattr(result, "resource_spans")

    def test_synthetic_span_has_required_dropped_properties(self) -> None:
        """Verify SyntheticReadableSpan exposes dropped_* properties."""
        from opentelemetry.trace import SpanContext, SpanKind, TraceFlags

        from elspeth.telemetry.serialization import SyntheticReadableSpan

        span_context = SpanContext(
            trace_id=0x12345678901234567890123456789012,
            span_id=0x1234567890123456,
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )

        span = SyntheticReadableSpan(
            name="TestEvent",
            context=span_context,
            attributes={},
            start_time=1700000000000000000,
            end_time=1700000000000000000,
            kind=SpanKind.INTERNAL,
        )

        # These properties must exist and return 0
        assert span.dropped_attributes == 0
        assert span.dropped_events == 0
        assert span.dropped_links == 0
