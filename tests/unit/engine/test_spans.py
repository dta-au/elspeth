# tests/unit/engine/test_spans.py
"""Tests for OpenTelemetry span factory."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from elspeth.engine.spans import SpanFactory


class TestTelemetrySpanFactory:
    """Engine spans flow through the configured telemetry event fan-out."""

    def test_rejects_competing_tracer_and_telemetry_ownership(self) -> None:
        from unittest.mock import create_autospec

        from opentelemetry.trace import Tracer

        from elspeth.engine.spans import SpanFactory

        with pytest.raises(ValueError, match="mutually exclusive"):
            SpanFactory(tracer=create_autospec(Tracer, instance=True, spec_set=True), telemetry_emit=lambda _event: None)

    def test_emits_nested_spans_with_real_timing_and_safe_failure(self) -> None:
        from elspeth.contracts.events import EngineSpanName, EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events = []
        trace_started_at = datetime.now(UTC) - timedelta(seconds=10)
        factory = SpanFactory(telemetry_emit=events.append)

        with (
            pytest.raises(RuntimeError, match="private payload"),
            factory.run_span("run-001", trace_started_at=trace_started_at),
            factory.row_span("row-001", "token-001", run_id="run-001"),
        ):
            raise RuntimeError("private payload")

        assert [event.name for event in events] == [EngineSpanName.ROW, EngineSpanName.RUN]
        row_event, run_event = events
        assert row_event.parent_span_id == run_event.span_id
        assert row_event.trace_started_at == trace_started_at
        assert row_event.started_at <= row_event.timestamp
        assert row_event.status is EngineSpanStatus.ERROR
        assert row_event.exception_type == "RuntimeError"
        assert "private payload" not in repr(row_event)
        assert run_event.status is EngineSpanStatus.ERROR
        assert run_event.exception_type == "RuntimeError"

    def test_completion_callback_failure_does_not_mask_active_workload_exception(self) -> None:
        from elspeth.engine.spans import SpanFactory

        def fail_emit(_event) -> None:
            raise RuntimeError("telemetry callback failed")

        factory = SpanFactory(telemetry_emit=fail_emit)

        with (
            pytest.raises(ValueError, match="workload failed"),
            factory.run_span("run-001", trace_started_at=datetime.now(UTC)),
        ):
            raise ValueError("workload failed")

    def test_completion_callback_failure_preserves_workload_exception_chain(self) -> None:
        from traceback import format_exception

        from elspeth.engine.spans import SpanFactory

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        def raise_workload_failure() -> None:
            raise ValueError("workload failed")

        def fail_workload_with_implicit_context() -> None:
            try:
                raise KeyError("original workload context")
            except KeyError:
                raise_workload_failure()

        factory = SpanFactory(telemetry_emit=fail_emit)

        try:
            raise LookupError("handled before span")
        except LookupError:
            with (
                pytest.raises(ValueError, match="workload failed") as raised,
                factory.run_span("run-001", trace_started_at=datetime.now(UTC)),
            ):
                fail_workload_with_implicit_context()

        rendered = "".join(format_exception(raised.value))
        assert "workload failed" in rendered
        assert "original workload context" in rendered
        assert "private callback payload" not in rendered
        assert type(raised.value.__context__) is KeyError
        assert raised.value.__suppress_context__ is False
        assert raised.value.__notes__ == ["Engine span completion callback also failed with RuntimeError"]

    def test_hostile_add_note_override_cannot_replace_or_leak_workload_failure(self) -> None:
        from traceback import format_exception

        from elspeth.engine.spans import SpanFactory

        class HostileNoteError(ValueError):
            def add_note(self, note: str) -> None:
                raise RuntimeError(f"private hostile add_note payload: {note}")

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = HostileNoteError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        assert observed is workload_failure
        rendered = "".join(format_exception(observed))
        assert "authoritative workload failure" in rendered
        assert "private hostile add_note payload" not in rendered
        assert "private callback payload" not in rendered
        assert observed.__notes__ == ["Engine span completion callback also failed with RuntimeError"]

    def test_hostile_notes_getattribute_cannot_replace_workload_failure(self) -> None:
        from elspeth.engine.spans import SpanFactory

        class HostileNotesGetError(ValueError):
            def __getattribute__(self, name: str):
                if name == "__notes__":
                    raise RuntimeError("private notes get payload")
                return super().__getattribute__(name)

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = HostileNotesGetError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        same_instance = observed is workload_failure
        assert same_instance
        assert BaseException.__str__(observed) == "authoritative workload failure"
        state = BaseException.__dict__["__dict__"].__get__(observed, BaseException)
        assert dict.__getitem__(state, "__notes__") == ["Engine span completion callback also failed with RuntimeError"]

    def test_hostile_notes_setattr_cannot_replace_workload_failure(self) -> None:
        from elspeth.engine.spans import SpanFactory

        class HostileNotesSetError(ValueError):
            def __setattr__(self, name: str, value: object) -> None:
                if name == "__notes__":
                    raise RuntimeError("private notes set payload")
                super().__setattr__(name, value)

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = HostileNotesSetError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        same_instance = observed is workload_failure
        assert same_instance
        assert BaseException.__str__(observed) == "authoritative workload failure"
        state = BaseException.__dict__["__dict__"].__get__(observed, BaseException)
        assert dict.__getitem__(state, "__notes__") == ["Engine span completion callback also failed with RuntimeError"]

    def test_hostile_notes_property_cannot_replace_workload_failure(self) -> None:
        from elspeth.engine.spans import SpanFactory

        class HostileNotesPropertyError(ValueError):
            @property
            def __notes__(self) -> list[str]:
                raise RuntimeError("private notes property payload")

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = HostileNotesPropertyError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        same_instance = observed is workload_failure
        assert same_instance
        assert BaseException.__str__(observed) == "authoritative workload failure"
        state = BaseException.__dict__["__dict__"].__get__(observed, BaseException)
        assert dict.__getitem__(state, "__notes__") == ["Engine span completion callback also failed with RuntimeError"]

    def test_malformed_notes_state_is_replaced_without_invoking_hostile_hooks(self) -> None:
        from elspeth.engine.spans import SpanFactory

        class HostileMalformedNotesError(ValueError):
            def __getattribute__(self, name: str):
                if name == "__notes__":
                    raise RuntimeError("private notes get payload")
                return super().__getattribute__(name)

            def __setattr__(self, name: str, value: object) -> None:
                if name == "__notes__":
                    raise RuntimeError("private notes set payload")
                super().__setattr__(name, value)

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = HostileMalformedNotesError("authoritative workload failure")
        initial_state = BaseException.__dict__["__dict__"].__get__(workload_failure, BaseException)
        dict.__setitem__(initial_state, "__notes__", "private malformed notes state")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        same_instance = observed is workload_failure
        assert same_instance
        assert BaseException.__str__(observed) == "authoritative workload failure"
        final_state = BaseException.__dict__["__dict__"].__get__(observed, BaseException)
        notes = dict.__getitem__(final_state, "__notes__")
        notes_are_owned_list = type(notes) is list
        assert notes_are_owned_list
        assert notes == ["Engine span completion callback also failed with RuntimeError"]

    def test_list_subclass_notes_are_preserved_without_invoking_overrides(self) -> None:
        from elspeth.engine.spans import SpanFactory

        class HostileNotes(list[str]):
            def append(self, value: str) -> None:
                raise RuntimeError(f"private notes append payload: {value}")

            def __iter__(self):
                raise RuntimeError("private notes iterator payload")

            def __getitem__(self, index):
                raise RuntimeError(f"private notes index payload: {index}")

            def copy(self):
                raise RuntimeError("private notes copy payload")

        def fail_emit(_event) -> None:
            raise RuntimeError("private callback payload")

        factory = SpanFactory(telemetry_emit=fail_emit)
        workload_failure = ValueError("authoritative workload failure")
        initial_state = BaseException.__dict__["__dict__"].__get__(workload_failure, BaseException)
        dict.__setitem__(initial_state, "__notes__", HostileNotes(["authoritative detail"]))

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        same_instance = observed is workload_failure
        assert same_instance
        assert BaseException.__str__(observed) == "authoritative workload failure"
        final_state = BaseException.__dict__["__dict__"].__get__(observed, BaseException)
        notes = dict.__getitem__(final_state, "__notes__")
        notes_are_owned_list = type(notes) is list
        assert notes_are_owned_list
        assert notes == ["authoritative detail", "Engine span completion callback also failed with RuntimeError"]

    def test_hostile_exception_metaclass_cannot_replace_or_leak_workload_failure(self) -> None:
        from traceback import format_exception

        from elspeth.contracts.events import EngineSpanCompleted
        from elspeth.engine.spans import SpanFactory

        class HostileExceptionMeta(type):
            def __getattribute__(cls, name: str):
                if name == "__name__":
                    raise RuntimeError("private hostile metaclass payload")
                return super().__getattribute__(name)

        class HostileTypeError(ValueError, metaclass=HostileExceptionMeta):
            pass

        events: list[EngineSpanCompleted] = []
        factory = SpanFactory(telemetry_emit=events.append)
        workload_failure = HostileTypeError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        assert observed is workload_failure
        rendered = "".join(format_exception(observed))
        assert "authoritative workload failure" in rendered
        assert "private hostile metaclass payload" not in rendered
        assert len(events) == 1
        assert events[0].exception_type == "HostileTypeError"

    def test_raising_metaclass_name_descriptor_cannot_replace_workload_failure(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted
        from elspeth.engine.spans import SpanFactory

        class RaisingNameMeta(type):
            @property
            def __name__(cls) -> str:
                raise RuntimeError("private metaclass descriptor payload")

        class RaisingNameError(ValueError, metaclass=RaisingNameMeta):
            pass

        events: list[EngineSpanCompleted] = []
        factory = SpanFactory(telemetry_emit=events.append)
        workload_failure = RaisingNameError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        assert id(observed) == id(workload_failure)
        assert BaseException.__str__(observed) == "authoritative workload failure"
        assert len(events) == 1
        assert events[0].exception_type == "RaisingNameError"

    def test_forged_metaclass_name_descriptor_cannot_inject_exception_type(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted
        from elspeth.engine.spans import SpanFactory

        class ForgedNameMeta(type):
            @property
            def __name__(cls) -> str:
                return "Injected"

        class ForgedNameError(ValueError, metaclass=ForgedNameMeta):
            pass

        events: list[EngineSpanCompleted] = []
        factory = SpanFactory(telemetry_emit=events.append)
        workload_failure = ForgedNameError("authoritative workload failure")

        try:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                raise workload_failure
        except BaseException as caught:
            observed = caught

        assert id(observed) == id(workload_failure)
        assert BaseException.__str__(observed) == "authoritative workload failure"
        assert len(events) == 1
        assert events[0].exception_type == "ForgedNameError"

    def test_completion_callback_failure_surfaces_after_successful_workload(self) -> None:
        from elspeth.engine.spans import SpanFactory

        def fail_emit(_event) -> None:
            raise RuntimeError("telemetry callback failed")

        factory = SpanFactory(telemetry_emit=fail_emit)

        with (
            pytest.raises(RuntimeError, match="telemetry callback failed"),
            factory.run_span("run-001", trace_started_at=datetime.now(UTC)),
        ):
            pass

    def test_successful_span_inside_unrelated_except_block_emits_ok(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events: list[EngineSpanCompleted] = []
        factory = SpanFactory(telemetry_emit=events.append)

        try:
            raise ValueError("handled before span")
        except ValueError:
            with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
                pass

        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.OK
        assert events[0].exception_type is None

    def test_workload_failure_inside_unrelated_except_block_records_workload_error(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events: list[EngineSpanCompleted] = []
        factory = SpanFactory(telemetry_emit=events.append)

        try:
            raise ValueError("handled before span")
        except ValueError:
            with (
                pytest.raises(RuntimeError, match="span workload failed"),
                factory.run_span("run-001", trace_started_at=datetime.now(UTC)),
            ):
                raise RuntimeError("span workload failed") from None

        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.ERROR
        assert events[0].exception_type == "RuntimeError"

    def test_callback_failure_inside_unrelated_except_block_ignores_ambient_error(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events: list[EngineSpanCompleted] = []

        def fail_emit(event: EngineSpanCompleted) -> None:
            events.append(event)
            raise RuntimeError("telemetry callback failed")

        factory = SpanFactory(telemetry_emit=fail_emit)

        try:
            raise ValueError("handled before span")
        except ValueError:
            with (
                pytest.raises(RuntimeError, match="telemetry callback failed"),
                factory.run_span("run-001", trace_started_at=datetime.now(UTC)),
            ):
                pass

        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.OK
        assert events[0].exception_type is None

    def test_cross_thread_row_uses_registered_run_root(self) -> None:
        from elspeth.contracts.events import EngineSpanName
        from elspeth.engine.spans import SpanFactory

        events = []
        failures: list[BaseException] = []
        trace_started_at = datetime.now(UTC) - timedelta(seconds=5)
        factory = SpanFactory(telemetry_emit=events.append)

        def emit_row() -> None:
            try:
                with factory.row_span("row-thread", "token-thread", run_id="run-thread"):
                    pass
            except BaseException as exc:  # pragma: no cover - surfaced in parent assertion
                failures.append(exc)

        with factory.run_span("run-thread", trace_started_at=trace_started_at):
            worker = threading.Thread(target=emit_row)
            worker.start()
            worker.join()

        assert failures == []
        row_event = next(event for event in events if event.name is EngineSpanName.ROW)
        run_event = next(event for event in events if event.name is EngineSpanName.RUN)
        assert row_event.parent_span_id == run_event.span_id
        assert row_event.trace_started_at == trace_started_at

    def test_trace_scope_correlates_follower_root_without_fake_run_span(self) -> None:
        from elspeth.contracts.events import EngineSpanName
        from elspeth.engine.spans import SpanFactory

        events = []
        trace_started_at = datetime.now(UTC) - timedelta(minutes=2)
        factory = SpanFactory(telemetry_emit=events.append)

        with (
            factory.trace_scope("resumed-run", trace_started_at),
            factory.row_span("row-resume", "token-resume", run_id="resumed-run"),
        ):
            pass

        assert len(events) == 1
        event = events[0]
        assert event.name is EngineSpanName.ROW
        assert event.run_id == "resumed-run"
        assert event.trace_started_at == trace_started_at
        assert event.parent_span_id is None

    def test_overlapping_trace_scopes_keep_correlation_until_last_exit(self) -> None:
        from elspeth.engine.spans import SpanFactory

        events = []
        trace_started_at = datetime.now(UTC) - timedelta(minutes=2)
        factory = SpanFactory(telemetry_emit=events.append)
        first = factory.trace_scope("shared-run", trace_started_at)
        second = factory.trace_scope("shared-run", trace_started_at)

        first.__enter__()
        second.__enter__()
        first.__exit__(None, None, None)
        try:
            with factory.row_span("row-shared", "token-shared", run_id="shared-run"):
                pass
        finally:
            second.__exit__(None, None, None)

        assert len(events) == 1
        assert events[0].trace_started_at == trace_started_at

    def test_invalid_facade_attribute_is_rejected_before_event_emission(self) -> None:
        from elspeth.contracts.events import EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events = []
        factory = SpanFactory(telemetry_emit=events.append)

        with (
            factory.run_span("run-001", trace_started_at=datetime.now(UTC)) as span,
            pytest.raises(ValueError, match="not allowed"),
        ):
            span.set_attribute("request.body", "secret")

        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.OK

    def test_handled_failure_can_mark_error_without_exception_content(self) -> None:
        from elspeth.contracts.events import EngineSpanStatus
        from elspeth.engine.spans import SpanFactory

        events = []
        factory = SpanFactory(telemetry_emit=events.append)

        with (
            factory.trace_scope("run-001", datetime.now(UTC)),
            factory.gate_span("threshold", run_id="run-001") as span,
        ):
            factory.mark_error(span, RuntimeError("private row content"))

        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.ERROR
        assert events[0].exception_type == "RuntimeError"
        assert "private row content" not in repr(events[0])

    def test_bounded_batch_token_ids_report_explicit_truncation_counts(self) -> None:
        from elspeth.engine.spans import SpanFactory

        events = []
        token_ids = tuple(f"token-{index}" for index in range(130))
        factory = SpanFactory(telemetry_emit=events.append)

        with (
            factory.trace_scope("run-001", datetime.now(UTC)),
            factory.aggregation_span("batch", token_ids=token_ids, run_id="run-001"),
        ):
            pass

        assert len(events[0].attributes["token.ids"]) == 128
        assert events[0].attributes["token.ids.total_count"] == "130"
        assert events[0].attributes["token.ids.truncated_count"] == "2"

    def test_top_level_telemetry_span_requires_explicit_run_correlation(self) -> None:
        from elspeth.engine.spans import SpanFactory

        factory = SpanFactory(telemetry_emit=lambda _event: None)

        with pytest.raises(ValueError, match="run_id"), factory.row_span("row-001", "token-001"):
            pass

    def test_engine_span_event_freezes_only_closed_safe_attributes(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus

        completed_at = datetime.now(UTC)
        attributes = {"row.id": "row-001", "token.id": "token-001"}
        event = EngineSpanCompleted(
            timestamp=completed_at,
            run_id="run-001",
            name=EngineSpanName.ROW,
            started_at=completed_at - timedelta(milliseconds=5),
            trace_started_at=completed_at - timedelta(seconds=1),
            span_id="0123456789abcdef",
            parent_span_id=None,
            status=EngineSpanStatus.OK,
            exception_type=None,
            attributes=attributes,
        )
        attributes["row.id"] = "changed"
        assert event.attributes["row.id"] == "row-001"
        with pytest.raises(TypeError):
            event.attributes["row.id"] = "changed"  # type: ignore[index]

        with pytest.raises(ValueError, match="not allowed"):
            EngineSpanCompleted(
                timestamp=completed_at,
                run_id="run-001",
                name=EngineSpanName.ROW,
                started_at=completed_at,
                trace_started_at=completed_at,
                span_id="fedcba9876543210",
                parent_span_id=None,
                status=EngineSpanStatus.OK,
                exception_type=None,
                attributes={"request.body": "secret"},
            )

    def test_engine_span_event_detaches_from_mapping_proxy_backing_store(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus

        completed_at = datetime.now(UTC)
        caller_owned = {"row.id": "row-001", "token.id": "token-001"}
        event = EngineSpanCompleted(
            timestamp=completed_at,
            run_id="run-001",
            name=EngineSpanName.ROW,
            started_at=completed_at - timedelta(milliseconds=5),
            trace_started_at=completed_at - timedelta(seconds=1),
            span_id="0123456789abcdef",
            parent_span_id=None,
            status=EngineSpanStatus.OK,
            exception_type=None,
            attributes=MappingProxyType(caller_owned),
        )

        caller_owned["row.id"] = "changed-through-backing-dict"

        assert event.attributes == {"row.id": "row-001", "token.id": "token-001"}

    def test_engine_span_event_rejects_row_content_hash_attributes(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus

        completed_at = datetime.now(UTC)
        for name in (EngineSpanName.TRANSFORM, EngineSpanName.GATE, EngineSpanName.AGGREGATION):
            with pytest.raises(ValueError, match="not allowed"):
                EngineSpanCompleted(
                    timestamp=completed_at,
                    run_id="run-001",
                    name=name,
                    started_at=completed_at,
                    trace_started_at=completed_at,
                    span_id="0123456789abcdef",
                    parent_span_id=None,
                    status=EngineSpanStatus.OK,
                    exception_type=None,
                    attributes={"input.hash": "deterministic-row-fingerprint"},
                )

    def test_manager_omits_row_content_fingerprint_before_export(self) -> None:
        """Configured exporters receive an egress-safe event projection."""
        from typing import get_type_hints

        from elspeth.contracts.enums import TelemetryGranularity
        from elspeth.contracts.events import RowCreated
        from elspeth.telemetry import TelemetryManager
        from elspeth.telemetry.serialization import serialize_event_attributes, serialize_otlp_event_attributes
        from tests.fixtures.telemetry import MockTelemetryConfig, TelemetryTestExporter

        event = RowCreated(
            timestamp=datetime.now(UTC),
            run_id="run-001",
            row_id="row-001",
            token_id="token-001",
            content_hash="deterministic-low-entropy-row-fingerprint",
        )
        exporter = TelemetryTestExporter()
        manager = TelemetryManager(
            MockTelemetryConfig(granularity=TelemetryGranularity.ROWS),
            exporters=[exporter],
        )
        try:
            manager.handle_event(event)
        finally:
            manager.close()

        exported = exporter.events[0]
        assert isinstance(exported, RowCreated)
        assert get_type_hints(RowCreated)["content_hash"] == str | None
        assert exported.content_hash is None
        assert "content_hash" not in serialize_event_attributes(exported)
        assert "content_hash" not in serialize_otlp_event_attributes(exported)
        assert event.content_hash == "deterministic-low-entropy-row-fingerprint"

    def test_engine_span_contract_tolerates_cross_host_clock_skew(self) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus

        started_at = datetime.now(UTC)
        event = EngineSpanCompleted(
            timestamp=started_at + timedelta(milliseconds=5),
            run_id="run-skewed",
            name=EngineSpanName.ROW,
            started_at=started_at,
            trace_started_at=started_at + timedelta(seconds=1),
            span_id="0123456789abcdef",
            parent_span_id=None,
            status=EngineSpanStatus.OK,
            exception_type=None,
            attributes={"row.id": "row-001", "token.id": "token-001"},
        )

        assert event.trace_started_at > event.started_at

    @pytest.mark.parametrize("field_name", ["span_id", "parent_span_id"])
    def test_engine_span_contract_rejects_zero_span_identifiers(self, field_name: str) -> None:
        from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus

        timestamp = datetime.now(UTC)
        values = {
            "span_id": "0123456789abcdef",
            "parent_span_id": "fedcba9876543210",
        }
        values[field_name] = "0000000000000000"

        with pytest.raises(ValueError, match=field_name):
            EngineSpanCompleted(
                timestamp=timestamp,
                run_id="run-001",
                name=EngineSpanName.ROW,
                started_at=timestamp,
                trace_started_at=timestamp,
                span_id=values["span_id"],
                parent_span_id=values["parent_span_id"],
                status=EngineSpanStatus.OK,
                exception_type=None,
                attributes={"row.id": "row-001", "token.id": "token-001"},
            )


class TestSpanFactory:
    """OpenTelemetry span creation."""

    def test_create_run_span(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()  # No tracer = no-op mode

        with factory.run_span("run-001") as span:
            # No-op mode returns NoOpSpan (not None) so callers can use uniform interface
            assert isinstance(span, NoOpSpan)

    def test_create_row_span(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()

        with factory.row_span("row-001", "token-001") as span:
            assert isinstance(span, NoOpSpan)

    def test_create_transform_span(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()

        with factory.transform_span("my_transform") as span:
            assert isinstance(span, NoOpSpan)

    def test_with_tracer(self) -> None:
        """Test with actual tracer if opentelemetry available."""
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        # Create provider locally - do NOT set global state with set_tracer_provider()
        # Global state causes flaky tests when other tests/libraries have already set a provider
        provider = TracerProvider()
        tracer = provider.get_tracer("test")  # Get tracer from local provider

        factory = SpanFactory(tracer=tracer)

        with factory.run_span("run-001") as span:
            assert span is not None
            assert span.is_recording()

    def test_span_names_stable(self) -> None:
        """Span names should not include variable IDs."""
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        from opentelemetry.sdk.trace import ReadableSpan

        with factory.run_span("run-001") as span:
            # Type narrow: with a real tracer, span is SDK ReadableSpan (not NoOpSpan)
            assert isinstance(span, ReadableSpan)
            assert span.name == "run"

        with factory.row_span("row-001", "token-001") as span:
            assert isinstance(span, ReadableSpan)
            assert span.name == "row"

    def test_noop_span_interface(self) -> None:
        """Test that NoOpSpan has the same interface as real spans."""
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        # NoOpSpan should be usable in place of real spans
        noop = NoOpSpan()
        noop.set_attribute("key", "value")  # Should not raise
        noop.set_status(None)  # Should not raise
        noop.record_exception(ValueError("test"))  # Should not raise
        assert noop.is_recording() is False

        # Factory in no-op mode should return NoOpSpan, not None
        factory = SpanFactory()  # No tracer = no-op mode
        with factory.run_span("run-001") as span:
            assert isinstance(span, NoOpSpan)


class TestSpanFactoryEnabled:
    """Test SpanFactory.enabled property."""

    def test_enabled_false_without_tracer(self) -> None:
        from elspeth.engine.spans import SpanFactory

        factory = SpanFactory()
        assert factory.enabled is False

    def test_enabled_true_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)
        assert factory.enabled is True


class TestSourceSpan:
    """Test source span creation."""

    def test_source_span_noop(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()
        with factory.source_span("csv_source") as span:
            assert isinstance(span, NoOpSpan)

    def test_source_span_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.source_span("csv_source") as span:
            assert span.is_recording()


class TestGateSpan:
    """Test gate span creation."""

    def test_gate_span_noop(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()
        with factory.gate_span("my_gate") as span:
            assert isinstance(span, NoOpSpan)

    def test_gate_span_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.trace import StatusCode

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.gate_span("my_gate") as span:
            assert span.is_recording()
            factory.mark_error(span, RuntimeError("private row content"))
            assert span.status.status_code is StatusCode.ERROR
            assert span.events == ()


class TestAggregationSpan:
    """Test aggregation span creation."""

    def test_aggregation_span_noop(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()
        with factory.aggregation_span("batch_agg", batch_id="batch-001") as span:
            assert isinstance(span, NoOpSpan)

    def test_aggregation_span_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.aggregation_span("batch_agg") as span:
            assert span.is_recording()


class TestSinkSpan:
    """Test sink span creation."""

    def test_sink_span_noop(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()
        context = factory.sink_span("csv_sink", token_ids=["token-001"])
        assert context is factory.sink_span("another_sink")
        with context as span:
            assert isinstance(span, NoOpSpan)

    def test_sink_span_captures_token_ids_at_entry(self) -> None:
        from elspeth.engine.spans import SpanFactory

        events = []
        factory = SpanFactory(telemetry_emit=events.append)
        token_ids = ["token-001"]
        with factory.run_span("run-001", trace_started_at=datetime.now(UTC)):
            context = factory.sink_span("csv_sink", token_ids=token_ids)
            token_ids.append("token-002")
            with context:
                token_ids.append("token-003")

        assert events[0].attributes["token.ids"] == ("token-001", "token-002")

    def test_sink_span_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.sink_span("csv_sink") as span:
            assert span.is_recording()


class TestNestedSpans:
    """Test span nesting works correctly."""

    def test_nested_spans_noop(self) -> None:
        from elspeth.engine.spans import NoOpSpan, SpanFactory

        factory = SpanFactory()

        with factory.run_span("run-001") as run:
            assert isinstance(run, NoOpSpan)
            with factory.row_span("row-001", "token-001") as row:
                assert isinstance(row, NoOpSpan)
                with factory.transform_span("transform_1") as transform:
                    assert isinstance(transform, NoOpSpan)

    def test_nested_spans_with_tracer(self) -> None:
        from opentelemetry.sdk.trace import TracerProvider

        from elspeth.engine.spans import SpanFactory

        provider = TracerProvider()
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.run_span("run-001") as run:
            assert run.is_recording()
            with factory.row_span("row-001", "token-001") as row:
                assert row.is_recording()
                with factory.transform_span("transform_1") as transform:
                    assert transform.is_recording()


class TestTokenIdOnChildSpans:
    """Test that child spans (transform, gate, sink) carry correct token.id.

    BUG: P2-2026-01-21 - row_span is created with parent token_id, but child
    tokens from fork/deaggregation have different token_ids. The child spans
    (transform_span, gate_span, sink_span) need to record the actual token_id
    being processed, not inherit from parent row_span.
    """

    def test_transform_span_includes_token_id(self) -> None:
        """Transform span should include token.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        # Set up in-memory exporter to capture spans
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Create transform span WITH token_id
        with factory.transform_span("my_transform", token_id="child-token-001"):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        transform_span = spans[0]

        # Verify token.id attribute is set
        attrs = dict(transform_span.attributes or {})
        assert attrs.get("token.id") == "child-token-001"

    def test_gate_span_includes_token_id(self) -> None:
        """Gate span should include token.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.gate_span("my_gate", token_id="child-token-002"):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        gate_span = spans[0]

        attrs = dict(gate_span.attributes or {})
        assert attrs.get("token.id") == "child-token-002"

    def test_sink_span_includes_token_ids(self) -> None:
        """Sink span should include token.ids (list) when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Sink writes multiple tokens at once
        with factory.sink_span("my_sink", token_ids=["token-001", "token-002", "token-003"]):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        sink_span = spans[0]

        attrs = dict(sink_span.attributes or {})
        # token.ids should be a tuple (OpenTelemetry converts lists to tuples)
        assert attrs.get("token.ids") == ("token-001", "token-002", "token-003")

    def test_child_token_has_different_id_than_parent_row_span(self) -> None:
        """Simulate fork scenario: parent row_span has parent token, child transform uses child token.

        This test documents the architectural fix: row_span keeps parent token.id,
        but transform_span/gate_span get the actual child token.id being processed.
        """
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Simulate: parent token enters, forks into 2 child tokens
        parent_token_id = "parent-001"
        child_token_ids = ["child-001", "child-002"]

        with factory.row_span("row-001", parent_token_id):
            # Process parent through transform (before fork)
            with factory.transform_span("pre_fork_transform", token_id=parent_token_id):
                pass

            # Fork happens, now process child tokens
            for child_id in child_token_ids:
                with factory.transform_span("post_fork_transform", token_id=child_id):
                    pass

        spans = exporter.get_finished_spans()
        # 1 row_span + 1 pre_fork + 2 post_fork = 4 spans
        assert len(spans) == 4

        # Find spans by name — span names are static; plugin identity is in attributes
        row_spans = [s for s in spans if s.name == "row"]
        transform_spans = [s for s in spans if s.name == "transform"]

        assert len(row_spans) == 1
        assert len(transform_spans) == 3  # 1 pre-fork + 2 post-fork

        # Row span has parent token.id
        row_attrs = dict(row_spans[0].attributes or {})
        assert row_attrs.get("token.id") == parent_token_id

        # Identify pre-fork vs post-fork by plugin.name attribute and token.id
        pre_fork_spans = [s for s in transform_spans if dict(s.attributes or {}).get("plugin.name") == "pre_fork_transform"]
        post_fork_spans = [s for s in transform_spans if dict(s.attributes or {}).get("plugin.name") == "post_fork_transform"]
        assert len(pre_fork_spans) == 1
        assert len(post_fork_spans) == 2

        # Pre-fork transform has parent token.id
        pre_fork_attrs = dict(pre_fork_spans[0].attributes or {})
        assert pre_fork_attrs.get("token.id") == parent_token_id

        # Post-fork transforms have CHILD token.ids (not parent!)
        post_fork_token_ids = {dict(s.attributes or {}).get("token.id") for s in post_fork_spans}
        assert post_fork_token_ids == set(child_token_ids)

    def test_transform_span_without_token_id_still_works(self) -> None:
        """Backwards compatibility: transform_span without token_id should work."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # No token_id provided - should still work
        with factory.transform_span("my_transform"):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # token.id should NOT be present
        assert "token.id" not in attrs


class TestTokenIdEdgeCases:
    """Edge case tests for token_id/token_ids parameters.

    Tests for:
    - Explicit None vs missing parameter
    - Empty sequences
    - Batch transform token_ids (multiple tokens)
    """

    def test_transform_span_with_explicit_none_omits_attribute(self) -> None:
        """token_id=None should omit attribute (not set it to 'None' string)."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.transform_span("my_transform", token_id=None):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # Explicit None should NOT create attribute
        assert "token.id" not in attrs
        assert "token.ids" not in attrs

    def test_sink_span_with_empty_token_ids_records_empty_tuple(self) -> None:
        """token_ids=[] should record empty tuple (distinguishes 'zero tokens' from 'not tracked').

        Design decision: Explicit empty list creates attribute with empty tuple.
        This distinguishes:
        - token_ids=None -> attribute omitted -> "token tracking not used"
        - token_ids=[] -> attribute is () -> "batch had zero tokens"

        This is semantically correct for audit: an explicitly provided empty batch
        is different from "we didn't track tokens at all".
        """
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Empty list - should create attribute with empty tuple (explicit is recorded)
        with factory.sink_span("my_sink", token_ids=[]):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # Empty sequence should create attribute with empty tuple
        assert attrs.get("token.ids") == ()

    def test_transform_span_with_token_ids_for_batch(self) -> None:
        """Batch transforms should use token_ids (plural) not token_id."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        batch_tokens = ["batch-token-001", "batch-token-002", "batch-token-003"]
        with factory.transform_span("batch_transform", token_ids=batch_tokens):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # Should have token.ids (plural), not token.id (singular)
        assert "token.id" not in attrs
        assert attrs.get("token.ids") == tuple(batch_tokens)

    def test_transform_span_token_ids_takes_precedence_over_token_id(self) -> None:
        """If both token_id and token_ids are provided, token_ids takes precedence."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Provide both - token_ids should win
        with factory.transform_span(
            "mixed_transform",
            token_id="single-token",
            token_ids=["batch-1", "batch-2"],
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # token_ids takes precedence
        assert "token.id" not in attrs
        assert attrs.get("token.ids") == ("batch-1", "batch-2")

    def test_gate_span_with_explicit_none_omits_attribute(self) -> None:
        """gate_span with token_id=None should omit attribute."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.gate_span("my_gate", token_id=None):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert "token.id" not in attrs

    def test_aggregation_span_with_token_ids(self) -> None:
        """Aggregation span should support token_ids for batch tracking."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        batch_tokens = ["agg-token-001", "agg-token-002"]
        with factory.aggregation_span(
            "batch_agg",
            batch_id="batch-123",
            token_ids=batch_tokens,
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert attrs.get("batch.id") == "batch-123"
        assert attrs.get("token.ids") == tuple(batch_tokens)


class TestNodeIdOnSpans:
    """Test that spans include node.id for disambiguation.

    BUG: P2-2026-01-21-span-ambiguous-plugin-instances
    When multiple plugin instances of the same type exist (e.g., two FieldMapper
    transforms), spans are indistinguishable because they only use plugin.name.
    Adding node.id allows correlation with Landscape node_states.
    """

    def test_transform_span_includes_node_id(self) -> None:
        """Transform span should include node.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.transform_span(
            "field_mapper",
            node_id="transform_field_mapper_abc123_0",
            token_id="token-001",
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert attrs.get("node.id") == "transform_field_mapper_abc123_0"

    def test_gate_span_includes_node_id(self) -> None:
        """Gate span should include node.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.gate_span(
            "safety_gate",
            node_id="gate_safety_gate_def456",
            token_id="token-002",
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert attrs.get("node.id") == "gate_safety_gate_def456"

    def test_sink_span_includes_node_id(self) -> None:
        """Sink span should include node.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.sink_span(
            "csv_sink",
            node_id="sink_output_ghi789",
            token_ids=["token-001", "token-002"],
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert attrs.get("node.id") == "sink_output_ghi789"

    def test_aggregation_span_includes_node_id(self) -> None:
        """Aggregation span should include node.id when provided."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.aggregation_span(
            "batch_stats",
            node_id="aggregation_batch_stats_jkl012",
            batch_id="batch-001",
            token_ids=["token-001", "token-002"],
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert attrs.get("node.id") == "aggregation_batch_stats_jkl012"
        # Also verify batch.id is still present
        assert attrs.get("batch.id") == "batch-001"

    def test_aggregation_span_uses_opaque_correlation_without_content_hash(self) -> None:
        """Batch and token IDs correlate aggregation spans without row hashes."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        with factory.aggregation_span(
            "batch_stats",
            node_id="aggregation_batch_stats_abc123",
            batch_id="batch-001",
            token_ids=["token-001", "token-002"],
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        assert "input.hash" not in attrs
        assert attrs.get("node.id") == "aggregation_batch_stats_abc123"
        assert attrs.get("batch.id") == "batch-001"
        assert attrs.get("token.ids") == ("token-001", "token-002")

    def test_duplicate_plugins_distinguishable_by_node_id(self) -> None:
        """Two instances of same plugin type should have different node.id."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # Simulate two FieldMapper transforms with different configs
        with factory.transform_span(
            "field_mapper",
            node_id="transform_field_mapper_abc123_0",
            token_id="token-001",
        ):
            pass

        with factory.transform_span(
            "field_mapper",
            node_id="transform_field_mapper_def456_1",
            token_id="token-002",
        ):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 2

        # Both have same plugin.name
        assert spans[0].attributes is not None
        assert spans[1].attributes is not None
        assert spans[0].attributes.get("plugin.name") == "field_mapper"
        assert spans[1].attributes.get("plugin.name") == "field_mapper"

        # But different node.id - NOW DISTINGUISHABLE!
        node_ids = {s.attributes.get("node.id") for s in spans if s.attributes is not None}
        assert node_ids == {
            "transform_field_mapper_abc123_0",
            "transform_field_mapper_def456_1",
        }

    def test_node_id_none_omits_attribute(self) -> None:
        """node_id=None should omit the attribute (backwards compatible)."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)

        # No node_id provided
        with factory.transform_span("field_mapper", token_id="token-001"):
            pass

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attrs = dict(spans[0].attributes or {})
        # node.id should NOT be present when not provided
        assert "node.id" not in attrs


class TestTruthinessChecks:
    """Bug T3: Truthiness checks on span optional parameters.

    `if node_id:` is wrong because it also excludes empty string "".
    Should be `if node_id is not None:` — only exclude None, not falsy values.
    """

    def _make_factory(self) -> tuple[SpanFactory, Any]:
        """Create a SpanFactory with in-memory exporter for attribute inspection."""
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        from elspeth.engine.spans import SpanFactory

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(
            __import__("opentelemetry.sdk.trace.export", fromlist=["SimpleSpanProcessor"]).SimpleSpanProcessor(exporter)
        )
        tracer = provider.get_tracer("test")
        factory = SpanFactory(tracer=tracer)
        return factory, exporter

    def test_transform_span_empty_string_node_id_sets_attribute(self) -> None:
        """Empty string node_id should still set the attribute (not be treated as None)."""
        factory, exporter = self._make_factory()

        with factory.transform_span("my_transform", node_id="", token_id="t-1"):
            pass

        spans = exporter.get_finished_spans()
        attrs = dict(spans[0].attributes or {})
        # Before fix: `if node_id:` skips "" → attribute missing
        # After fix: `if node_id is not None:` sets "" → attribute present
        assert "node.id" in attrs
        assert attrs["node.id"] == ""

    def test_gate_span_empty_string_node_id_sets_attribute(self) -> None:
        """Gate span: empty string node_id should set attribute."""
        factory, exporter = self._make_factory()

        with factory.gate_span("my_gate", node_id=""):
            pass

        spans = exporter.get_finished_spans()
        attrs = dict(spans[0].attributes or {})
        assert "node.id" in attrs

    def test_aggregation_span_empty_string_batch_id_sets_attribute(self) -> None:
        """Aggregation span: empty string batch_id should set attribute."""
        factory, exporter = self._make_factory()

        with factory.aggregation_span("my_agg", batch_id=""):
            pass

        spans = exporter.get_finished_spans()
        attrs = dict(spans[0].attributes or {})
        assert "batch.id" in attrs

    def test_sink_span_empty_string_node_id_sets_attribute(self) -> None:
        """Sink span: empty string node_id should set attribute."""
        factory, exporter = self._make_factory()

        with factory.sink_span("my_sink", node_id=""):
            pass

        spans = exporter.get_finished_spans()
        attrs = dict(spans[0].attributes or {})
        assert "node.id" in attrs
