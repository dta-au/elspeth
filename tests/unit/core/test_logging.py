# tests/core/test_logging.py
"""Tests for structured logging configuration."""

import json
import logging
from collections.abc import Iterator

import pytest


class TestLoggingConfig:
    """Tests for logging configuration."""

    @pytest.fixture(autouse=True)
    def _restore_root_logger(self) -> Iterator[None]:
        """Save/restore root logger handlers so configure_logging() doesn't leak.

        configure_logging() adds a StreamHandler(sys.stdout) to the root logger.
        Under pytest, sys.stdout is a capture wrapper that gets closed after each
        test. Without cleanup, subsequent tests hit the dead stream (221 times).
        """
        from elspeth.core.logging import _elspeth_handler_ids

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        saved_ids = set(_elspeth_handler_ids)
        yield
        root.handlers = saved_handlers
        root.level = saved_level
        _elspeth_handler_ids.clear()
        _elspeth_handler_ids.update(saved_ids)

    def test_logger_outputs_structured(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Logger outputs structured JSON."""
        from elspeth.core.logging import configure_logging, get_logger

        configure_logging(json_output=True)
        logger = get_logger("test")

        logger.info("test message", key="value")

        captured = capsys.readouterr()
        # Should be valid JSON
        log_line = captured.out.strip().split("\n")[-1]
        data = json.loads(log_line)
        assert data["event"] == "test message"
        assert data["key"] == "value"

    def test_logger_console_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Logger outputs human-readable in console mode."""
        from elspeth.core.logging import configure_logging, get_logger

        configure_logging(json_output=False)
        logger = get_logger("test")

        logger.info("test message", key="value")

        captured = capsys.readouterr()
        assert "test message" in captured.out
        # Should NOT be JSON
        assert not captured.out.strip().startswith("{")

    def test_logger_console_output_auto_disables_color_for_non_tty(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Console output must stay plain text when stdout is redirected."""
        from elspeth.core.logging import configure_logging, get_logger

        configure_logging(json_output=False)
        logger = get_logger("test")

        logger.info("test message", key="value")

        captured = capsys.readouterr()
        assert "test message" in captured.out
        assert "\x1b[" not in captured.out

    def test_logger_console_exception_output_auto_disables_color_for_non_tty(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Console exception output must stay plain text when stdout is redirected."""
        from elspeth.core.logging import configure_logging, get_logger

        configure_logging(json_output=False)
        logger = get_logger("test")

        try:
            raise RuntimeError("color check")
        except RuntimeError:
            logger.exception("exception message")

        captured = capsys.readouterr()
        assert "exception message" in captured.out
        assert "RuntimeError" in captured.out
        assert "\x1b[" not in captured.out

    def test_logger_binds_context(self) -> None:
        """Logger can bind context."""
        from elspeth.core.logging import get_logger

        logger = get_logger("test")
        bound = logger.bind(run_id="abc123")

        assert bound is not None
        # Bound logger is a new instance
        assert bound is not logger

    def test_configure_logging_preserves_non_elspeth_handlers(self) -> None:
        """configure_logging must not remove handlers it didn't create.

        Bug: elspeth-afb11494b7 — root.handlers = [] drops ALL handlers
        including pytest caplog. Only ELSPETH-owned handlers should be replaced.
        """
        from elspeth.core.logging import configure_logging

        root = logging.getLogger()

        # Add a foreign handler (simulates pytest caplog or other tools)
        foreign_handler = logging.StreamHandler()
        foreign_handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(foreign_handler)

        # Reconfigure logging — should NOT remove the foreign handler
        configure_logging(json_output=True)

        # The foreign handler must still be present
        assert foreign_handler in root.handlers, "configure_logging removed a handler it did not create"

        # Clean up
        root.removeHandler(foreign_handler)

    def test_configure_logging_replaces_own_handler_on_reconfig(self) -> None:
        """Repeated configure_logging calls should not accumulate ELSPETH handlers."""
        from elspeth.core.logging import _elspeth_handler_ids, configure_logging

        root = logging.getLogger()
        handlers_before = list(root.handlers)

        try:
            configure_logging(json_output=True)
            elspeth_count_first = len([h for h in root.handlers if id(h) in _elspeth_handler_ids])

            configure_logging(json_output=False)
            elspeth_count_second = len([h for h in root.handlers if id(h) in _elspeth_handler_ids])

            # Should have exactly one ELSPETH handler after each call
            assert elspeth_count_first == 1
            assert elspeth_count_second == 1
        finally:
            # Restore root logger state to avoid polluting other tests
            root.handlers = handlers_before
            _elspeth_handler_ids.clear()

    def test_noisy_third_party_loggers_silenced(self) -> None:
        """Third-party loggers (Azure SDK, urllib3, etc.) are silenced to WARNING.

        Even when ELSPETH runs in DEBUG mode, we don't want HTTP connection
        spam from Azure SDK, urllib3, and OpenTelemetry internals.
        """
        import logging

        from elspeth.core.logging import configure_logging

        # Configure with DEBUG level (verbose mode)
        configure_logging(level="DEBUG")

        # Root logger should be at DEBUG
        assert logging.getLogger().level == logging.DEBUG

        # Noisy third-party loggers should be silenced to WARNING
        noisy_loggers = [
            "azure",
            "azure.core.pipeline.policies.http_logging_policy",
            "azure.identity",
            "urllib3",
            "opentelemetry",
        ]

        for name in noisy_loggers:
            logger = logging.getLogger(name)
            assert logger.getEffectiveLevel() >= logging.WARNING, (
                f"Logger '{name}' should be WARNING or higher, got level {logger.getEffectiveLevel()}"
            )

    def test_noisy_loggers_respect_higher_root_threshold(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Noisy loggers must not bypass stricter root thresholds."""
        from elspeth.core.logging import configure_logging

        configure_logging(level="ERROR")
        capsys.readouterr()  # Clear prior output from earlier tests

        # Root logger should be at ERROR
        assert logging.getLogger().level == logging.ERROR

        noisy_logger = logging.getLogger("azure")
        assert noisy_logger.getEffectiveLevel() >= logging.ERROR

        noisy_logger.warning("this warning should be suppressed")
        captured = capsys.readouterr()
        assert "this warning should be suppressed" not in captured.out

    def test_stdlib_loggers_emit_json_when_json_output_enabled(self, capsys: pytest.CaptureFixture[str]) -> None:
        """stdlib loggers emit JSON when json_output=True.

        This is the critical test for P2-2026-01-31-json-logs-mixed-output.
        Modules using logging.getLogger(__name__) must produce JSON output
        when json_output=True, not plain text mixed with structlog JSON.
        """
        from elspeth.core.logging import configure_logging

        configure_logging(json_output=True)

        # Get a stdlib logger (simulates what plugins do)
        stdlib_logger = logging.getLogger("test.stdlib.module")
        stdlib_logger.info("message from stdlib logger")

        captured = capsys.readouterr()
        log_line = captured.out.strip().split("\n")[-1]

        # MUST be valid JSON
        data = json.loads(log_line)
        assert data["event"] == "message from stdlib logger"
        assert "level" in data  # Should have standard structlog fields
        assert "timestamp" in data

    def test_stdlib_loggers_emit_console_when_console_mode(self, capsys: pytest.CaptureFixture[str]) -> None:
        """stdlib loggers emit console format when json_output=False.

        Ensures stdlib loggers go through ConsoleRenderer in console mode.
        """
        from elspeth.core.logging import configure_logging

        configure_logging(json_output=False)

        stdlib_logger = logging.getLogger("test.stdlib.console")
        stdlib_logger.info("message from stdlib logger")

        captured = capsys.readouterr()
        # Should contain the message
        assert "message from stdlib logger" in captured.out
        # Should NOT be JSON
        assert not captured.out.strip().split("\n")[-1].startswith("{")


class TestBoundContextvarsInJsonOutput:
    """Tier 2+3 of elspeth-cd98ea9d82 jointly: with JSON output configured,
    a contextvar-bound request_id appears as a first-class field on every
    event in scope — the shape CloudWatch Logs Insights auto-parses, making
    `filter request_id = "..."` a working query."""

    def test_json_line_carries_bound_request_id(self, capsys: pytest.CaptureFixture[str]) -> None:
        import json as _json

        import structlog

        from elspeth.core.logging import configure_logging

        configure_logging(json_output=True)
        with structlog.contextvars.bound_contextvars(request_id="rid-cd98-probe"):
            structlog.get_logger("probe").warning("correlation_probe_event", detail="x")

        line = capsys.readouterr().out.strip().splitlines()[-1]
        payload = _json.loads(line)
        assert payload["event"] == "correlation_probe_event"
        assert payload["request_id"] == "rid-cd98-probe"

    def test_unbound_scope_has_no_request_id_field(self, capsys: pytest.CaptureFixture[str]) -> None:
        import json as _json

        import structlog

        from elspeth.core.logging import configure_logging

        configure_logging(json_output=True)
        structlog.get_logger("probe").warning("uncorrelated_probe_event")

        payload = _json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert "request_id" not in payload


class TestRouteElspethLogsToStderr:
    """``route_elspeth_logs_to_stderr`` — the log channel for stdout-owning CLI modes."""

    @pytest.fixture(autouse=True)
    def _restore_root_logger(self) -> Iterator[None]:
        from elspeth.core.logging import _elspeth_handler_ids

        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_level = root.level
        saved_ids = set(_elspeth_handler_ids)
        yield
        root.handlers = saved_handlers
        root.level = saved_level
        _elspeth_handler_ids.clear()
        _elspeth_handler_ids.update(saved_ids)

    def test_route_elspeth_logs_to_stderr_moves_only_owned_handlers(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A machine-readable CLI mode owns stdout; ELSPETH log lines move to stderr.

        elspeth-4b27604bb7: the deployment doctor's ``--json`` report was
        corrupted by a structlog WARNING emitted on the shared stdout handler.
        Re-targeting must touch ONLY the handlers configure_logging installed —
        a foreign handler (pytest caplog, an operator's own sink) keeps its stream.
        """
        import io as _io

        import structlog

        from elspeth.core.logging import _elspeth_handler_ids, configure_logging, route_elspeth_logs_to_stderr

        root = logging.getLogger()
        foreign_sink = _io.StringIO()
        foreign_handler = logging.StreamHandler(foreign_sink)
        foreign_handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(foreign_handler)
        try:
            configure_logging(json_output=True)
            route_elspeth_logs_to_stderr()

            structlog.get_logger("probe").warning("routed_probe_event")

            captured = capsys.readouterr()
            assert captured.out == ""
            assert "routed_probe_event" in captured.err
            assert "routed_probe_event" in foreign_sink.getvalue()
            assert foreign_handler.stream is foreign_sink
            assert len([h for h in root.handlers if id(h) in _elspeth_handler_ids]) == 1
        finally:
            root.removeHandler(foreign_handler)

    def test_route_elspeth_logs_to_stderr_resolves_the_live_stderr(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The re-targeted stream must resolve sys.stderr at write time, like the stdout one does."""
        import structlog

        from elspeth.core.logging import configure_logging, route_elspeth_logs_to_stderr

        configure_logging(json_output=False, color_output=False)
        route_elspeth_logs_to_stderr()
        # A swap of sys.stderr AFTER routing (what CliRunner / pytest capture do)
        # must still receive the record.
        structlog.get_logger("probe").warning("late_swap_probe")
        first = capsys.readouterr()
        assert "late_swap_probe" in first.err
        assert first.out == ""

    def test_json_lines_render_every_record_as_one_object_with_a_level(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A second routing without the argument, as each command callback makes, keeps the rendering."""
        import json

        import structlog

        from elspeth.core.logging import configure_logging, route_elspeth_logs_to_stderr

        configure_logging(json_output=False)
        route_elspeth_logs_to_stderr(json_lines=True)
        route_elspeth_logs_to_stderr()
        logging.getLogger("probe").warning("stdlib %s", "record")
        try:
            raise ValueError("first\nsecond")
        except ValueError:
            structlog.get_logger("probe").error("structlog record", level="shadowed", exc_info=True)
        captured = capsys.readouterr()
        assert captured.out == ""
        lines = [json.loads(line) for line in captured.err.splitlines()]
        assert [(line["event"], line["level"]) for line in lines] == [("stdlib record", "warning"), ("structlog record", "error")]
        assert "ValueError: first\nsecond" in lines[1]["exception"]

    def test_routing_alone_keeps_text_records(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A ``--json`` report must stay the only JSON line where both streams are merged."""
        import structlog

        from elspeth.core.logging import configure_logging, route_elspeth_logs_to_stderr

        configure_logging(json_output=False, color_output=False)
        route_elspeth_logs_to_stderr()
        structlog.get_logger("probe").warning("text_probe")
        (line,) = capsys.readouterr().err.splitlines()
        assert "[warning" in line and "text_probe" in line

    def test_route_elspeth_logs_to_stderr_requires_a_configured_handler(self) -> None:
        """Fail closed: with no ELSPETH handler installed there is nothing governing the log channel."""
        from elspeth.core.logging import _elspeth_handler_ids, route_elspeth_logs_to_stderr

        root = logging.getLogger()
        root.handlers = [h for h in root.handlers if id(h) not in _elspeth_handler_ids]
        _elspeth_handler_ids.clear()

        with pytest.raises(RuntimeError, match="configure_logging"):
            route_elspeth_logs_to_stderr()
