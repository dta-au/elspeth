"""Tests for the named OTel counters introduced in spec §1.4 / §5.7.4."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions import telemetry as telemetry_module
from elspeth.web.sessions.telemetry import (
    _FakeCounter,
    build_sessions_telemetry,
    observed_value,
    record_fork_settled_close_failed,
    record_import_archive_failed,
)

# Spec §1.4 NFR table plus Phase 3 audit-grade transcript access counters.
# Verified end-to-end by ``test_production_meter_registers_named_metrics`` below.
EXPECTED_METRIC_NAMES = {
    "composer.audit.tool_row_tier1_violation_total",
    "composer.audit.state_rolled_back_during_persist_total",
    "composer.audit.tool_row_persist_failed_during_unwind_total",
    "composer.audit.tool_row_integrity_violation_total",
    "composer.tool_call_cap_exceeded_total",
    "composer.audit.audit_grade_view_total",
    "composer.audit.audit_access_log_write_failed_total",
    # Phase 5b Task 5 follow-on (F-15): operational telemetry for
    # ``request_interpretation_review`` rate-cap breaches.
    "composer.interpretation_rate_cap_exceeded_total",
    # Phase 5b Task 5 follow-on (F-17 / F-21): operational telemetry
    # for /execute attempts that hit an unresolved
    # ``{{interpretation:<term>}}`` placeholder at runtime.
    "composer.interpretation_placeholder_unresolved_at_runtime_total",
    "execution.progress.broadcast_dropped_total",
    "execution.loop_bridge_slow_total",
    # 0.6.0 multi-worker: runs cancelled by startup / periodic orphan
    # cleanup (emitted from web/app.py orphan-cleanup sites).
    "execution.orphaned_runs_cancelled_total",
    "web.session.import_archive_failed_total",
    "web.session.fork_settled_close_failed_total",
    "web.session.fork_settle_error_after_commit_total",
    "web.session.fork_settle_reread_failed_total",
    # ── Phase 8 wire names ──
    # Per-session + tutorial + completion + B3 cohorts + B5.
    # NOTE: ``composer.tutorial.replayed_total`` is DELIBERATELY ABSENT
    # (Phase 9 deferred per Decision 2 / Option C). Do NOT add it back
    # without re-opening that decision. ``composer.phase_8.probe_failed_total``
    # is also absent — it's a module-local counter in
    # ``elspeth.web.composer.telemetry_phase8`` (W8-r2 — not a slot on
    # ``_SessionsTelemetry``); covered separately by the Q1 test in
    # ``tests/unit/web/composer/test_telemetry_phase8.py``.
    "composer.session.switched_total",
    "composer.tutorial.started_total",
    # composer.tutorial.completed_total — registered only by
    # composer/tutorial_telemetry.py; a second sessions-meter slot
    # double-counted completions and was removed.
    "composer.session.completed_total",
    "composer.share.token_verify_failure_total",
    "composer.share.link_expiry_hit_total",
    "composer.interpretation.opt_out_total",
    "composer.audit.fetch_failure_total",
    "composer.source.dynamic_created_total",
}


def test_telemetry_field_names_match_spec_exactly():
    """Use ``set ==`` (not ``issubset``) so an accidental rename — say
    ``tier1_violation_total`` losing its ``tool_row_`` prefix — fails
    the test rather than passing under ``issubset``. Closes synthesised
    review finding L10 / Q-F-13."""
    telem = build_sessions_telemetry()
    expected_fields = {
        "tool_row_tier1_violation_total",
        "state_rolled_back_during_persist_total",
        "tool_row_persist_failed_during_unwind_total",
        "tool_row_integrity_violation_total",
        "tool_call_cap_exceeded_total",
        "audit_grade_view_total",
        "audit_access_log_write_failed_total",
        # Phase 5b Task 5 follow-on (F-15).
        "interpretation_rate_cap_exceeded_total",
        # Phase 5b Task 5 follow-on (F-17 / F-21).
        "interpretation_placeholder_unresolved_at_runtime_total",
        "progress_broadcast_dropped_total",
        "execution_loop_bridge_slow_total",
        # 0.6.0 multi-worker: orphan-run cleanup lifecycle counter.
        "orphaned_runs_cancelled_total",
        "import_archive_failed_total",
        "fork_settled_close_failed_total",
        "fork_settle_error_after_commit_total",
        "fork_settle_reread_failed_total",
        # ── Phase 8 fields ──
        # Tutorial-replayed slot DELIBERATELY ABSENT (Phase 9 / Decision 2).
        # Probe-failed counter DELIBERATELY ABSENT (W8-r2 module-local).
        "session_switched_total",
        "tutorial_started_total",
        "session_completed_total",
        "share_token_verify_failure_total",
        "share_link_expiry_hit_total",
        "interpretation_opt_out_total",
        "audit_fetch_failure_total",
        "source_dynamic_created_total",
    }
    actual = set(telem.__dataclass_fields__)
    assert actual == expected_fields, f"field-name mismatch — added: {actual - expected_fields}; removed: {expected_fields - actual}"


def test_counter_increments_visible_via_observed_value_helper():
    """Test path: build_sessions_telemetry() with no meter returns
    fake counters; the ``observed_value`` helper extracts cumulative
    sum after type-narrowing to ``_FakeCounter``. Production code
    never reads ``observed_value`` — it only writes via ``add()`` —
    so the helper makes the test-only inspection explicit at the
    call site."""
    telem = build_sessions_telemetry()
    starting = observed_value(telem.tool_row_tier1_violation_total)
    telem.tool_row_tier1_violation_total.add(1)
    assert observed_value(telem.tool_row_tier1_violation_total) == starting + 1


def test_counter_records_attributes_dict():
    """Real OTel ``Counter.add`` accepts ``attributes`` as the second
    positional/keyword argument. Production code at composer/service.py
    and routes.py uses this for structured emission (e.g.,
    ``add(1, {"outcome": "failure"})``). The fake must mirror the
    signature so tests with attributed metrics do not raise
    ``TypeError`` against a fake-narrow ``add(amount)`` signature.
    Closes synthesised review finding H6."""
    telem = build_sessions_telemetry()
    telem.tool_row_tier1_violation_total.add(1, {"reason": "commit_failure", "session_id": "s_test"})
    fake = telem.tool_row_tier1_violation_total
    assert isinstance(fake, _FakeCounter)
    assert fake.calls == [
        (1, {"reason": "commit_failure", "session_id": "s_test"}, None),
    ]


def test_import_archive_counter_exporter_failure_is_best_effort():
    telemetry = build_sessions_telemetry()
    route = "/api/library/{entry_id}/fork"
    with (
        patch.object(telemetry.import_archive_failed_total, "add", side_effect=RuntimeError("private exporter error")) as emit,
        capture_logs() as logs,
    ):
        record_import_archive_failed(telemetry, route=route, archive_error=OSError("archive failed"))

    emit.assert_called_once_with(1, attributes={"route": route, "exc_class": "OSError"})
    assert logs == [
        {
            "event": "sessions_telemetry_emit_failed",
            "log_level": "error",
            "counter": "import_archive_failed_total",
            "exc_class": "RuntimeError",
        }
    ]


def test_fork_settled_close_counter_exporter_failure_is_best_effort():
    telemetry = build_sessions_telemetry()
    with (
        patch.object(telemetry.fork_settled_close_failed_total, "add", side_effect=RuntimeError("private exporter error")) as emit,
        capture_logs() as logs,
    ):
        record_fork_settled_close_failed(telemetry, leaf=OSError("private close error"))

    emit.assert_called_once_with(1, attributes={"exc_class": "OSError"})
    assert logs == [
        {
            "event": "sessions_telemetry_emit_failed",
            "log_level": "error",
            "counter": "fork_settled_close_failed_total",
            "exc_class": "RuntimeError",
        }
    ]


@pytest.mark.parametrize("error", [RuntimeError("logging backend failed"), AuditIntegrityError("logging integrity failure")])
def test_sessions_counter_fallback_only_propagates_logging_integrity_failure(error):
    telemetry = build_sessions_telemetry()
    with (
        patch.object(telemetry.fork_settled_close_failed_total, "add", side_effect=RuntimeError("exporter failed")),
        patch.object(telemetry_module.structlog, "get_logger") as get_logger,
    ):
        log = get_logger.return_value.error
        log.side_effect = error
        if isinstance(error, AuditIntegrityError):
            with pytest.raises(AuditIntegrityError) as raised:
                record_fork_settled_close_failed(telemetry, leaf=OSError("close failed"))
            assert raised.value is error
        else:
            record_fork_settled_close_failed(telemetry, leaf=OSError("close failed"))

    log.assert_called_once_with("sessions_telemetry_emit_failed", counter="fork_settled_close_failed_total", exc_class="RuntimeError")


def test_sessions_counter_emit_integrity_failure_propagates_unlogged():
    telemetry = build_sessions_telemetry()
    integrity = AuditIntegrityError("exporter integrity failure")
    with (
        patch.object(telemetry.fork_settled_close_failed_total, "add", side_effect=integrity),
        capture_logs() as logs,
        pytest.raises(AuditIntegrityError) as raised,
    ):
        record_fork_settled_close_failed(telemetry, leaf=OSError("close failed"))

    assert raised.value is integrity
    assert logs == []


def test_production_meter_registers_named_metrics():
    """Closes synthesised review finding F-10 / L7. Verifies that the
    four Phase-1 ``meter.create_counter(...)`` strings in
    ``build_sessions_telemetry`` match spec §1.4 exactly. Without this
    test, a typo (e.g. ``tool_row_tier1_violations_total`` with a
    spurious ``s``) would pass the field-name check (which inspects
    Python attribute names, not OTel metric names) and silently break
    production observability."""

    class _RecordingMeter:
        """Captures the names passed to ``create_counter`` so the
        test can assert them as a set."""

        def __init__(self) -> None:
            self.registered: dict[str, _FakeCounter] = {}

        def create_counter(self, name: str, *, description: str = "") -> _FakeCounter:
            # ``description`` kwarg matches the widened ``_Meter`` Protocol
            # (Phase 8: production wiring passes operator-readable HELP text
            # to ``Meter.create_counter``). We don't assert on it here —
            # the description is operational documentation, not part of the
            # wire contract this test guards.
            del description
            counter = _FakeCounter()
            self.registered[name] = counter
            return counter

    meter = _RecordingMeter()
    build_sessions_telemetry(meter=meter)
    assert set(meter.registered.keys()) == EXPECTED_METRIC_NAMES
