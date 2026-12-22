"""Tests for CSVSink resume capability."""

import pytest

from elspeth.contracts.plugin_context import PluginContext
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import make_factory, make_landscape_db

# Strict schema for tests - CSVSink requires fixed columns
STRICT_SCHEMA = {"mode": "fixed", "fields": ["id: int"]}


@pytest.fixture
def ctx() -> PluginContext:
    """Create test context."""
    db = make_landscape_db()
    factory = make_factory(db)
    return make_context(landscape=factory.plugin_audit_writer())


class TestCSVSinkResumeContract:
    """Tests for CSVSink resume contract (public API)."""

    def test_csv_sink_supports_resume(self) -> None:
        """CSVSink should declare supports_resume=True."""
        assert CSVSink.supports_resume is True


class TestCSVSinkResumeModeResolution:
    """elspeth-fc9906e398: resolved effect mode must claim what resume executes.

    Resume executes the configured mode. These tests used to pin a switch to
    append; that switch kept an earlier run's bytes under a resumed write-mode
    run's rows, so the pin now says the opposite.
    """

    @pytest.mark.parametrize(
        ("mode", "collision_policy"),
        [("write", None), ("write", "fail_if_exists"), ("write", "auto_increment"), ("append", "append_or_create")],
    )
    def test_resume_purpose_resolves_the_configured_mode(self, mode: str, collision_policy: str | None) -> None:
        from elspeth.contracts.sink_effects import ResolvedSinkEffectMode, SinkEffectExecutionPurpose

        config = {"path": "/tmp/out.csv", "schema": STRICT_SCHEMA, "mode": mode, "collision_policy": collision_policy}

        resolved = CSVSink._resolve_sink_effect_mode(config, purpose=SinkEffectExecutionPurpose.RESUME)

        assert resolved == ResolvedSinkEffectMode(mode)

    @pytest.mark.parametrize(
        ("mode", "collision_policy"),
        [("write", None), ("write", "fail_if_exists"), ("write", "auto_increment"), ("append", "append_or_create")],
    )
    def test_configure_for_resume_keeps_mode_and_collision_policy(self, mode: str, collision_policy: str | None) -> None:
        """Resolver claim and the live sink must agree, and neither may differ from the configuration."""
        from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
        from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

        config = {"path": "/tmp/out.csv", "schema": STRICT_SCHEMA, "mode": mode, "collision_policy": collision_policy}
        with plugin_preflight_mode(True):
            sink = inject_write_failure(CSVSink(dict(config)))
        sink.configure_for_resume()

        resolved = CSVSink._resolve_sink_effect_mode(config, purpose=SinkEffectExecutionPurpose.RESUME)

        assert resolved is not None
        assert resolved.value == sink._mode == mode
        assert sink._collision_policy == collision_policy

    def test_fresh_purpose_keeps_configured_mode(self) -> None:
        from elspeth.contracts.sink_effects import ResolvedSinkEffectMode, SinkEffectExecutionPurpose

        config = {"path": "/tmp/out.csv", "schema": STRICT_SCHEMA, "mode": "write"}

        resolved = CSVSink._resolve_sink_effect_mode(config, purpose=SinkEffectExecutionPurpose.FRESH)

        assert resolved == ResolvedSinkEffectMode("write")
