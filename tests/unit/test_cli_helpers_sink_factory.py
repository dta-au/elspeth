"""Tests for make_sink_factory() — fresh sink instances from config."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from elspeth.contracts.errors import AuditIntegrityError


@dataclass(frozen=True, slots=True)
class _SinkConfigFake:
    plugin: str
    options: dict[str, Any]
    on_write_failure: str


@dataclass(frozen=True, slots=True)
class _ConfigFake:
    sinks: dict[str, _SinkConfigFake]


class _SinkFake:
    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self._on_write_failure = "fail"


def _make_recording_sink_class() -> type[_SinkFake]:
    """Build a fresh sink CLASS whose instances are recorded on the class.

    The plugin manager hands ``make_sink_factory`` a registered class, and the
    factory reasons about it with ``issubclass`` — so the double must be a real
    class, not a callable instance. A fresh subclass per test keeps the
    instance record isolated.
    """

    class _RecordingSink(_SinkFake):
        instances: ClassVar[list[_SinkFake]] = []

        def __init__(self, options: dict[str, Any]) -> None:
            super().__init__(options)
            type(self).instances.append(self)

    return _RecordingSink


class _PluginManagerFake:
    def __init__(self, sink_cls: type[_SinkFake]) -> None:
        self._sink_cls = sink_cls

    def get_sink_by_name(self, _name: str) -> type[_SinkFake]:
        return self._sink_cls


class TestMakeSinkFactory:
    """Tests for runtime_factory.make_sink_factory()."""

    def _make_config_with_sink(self, sink_name: str = "csv_out", plugin_name: str = "csv", on_write_failure: str = "fail") -> _ConfigFake:
        sink_config = _SinkConfigFake(
            plugin=plugin_name,
            options={"path": "/tmp/out.csv"},
            on_write_failure=on_write_failure,
        )
        return _ConfigFake(sinks={sink_name: sink_config})

    def test_raises_on_unknown_sink_name(self) -> None:
        from elspeth.plugins.infrastructure.runtime_factory import make_sink_factory

        config = self._make_config_with_sink("csv_out")
        factory = make_sink_factory(config)

        with pytest.raises(ValueError, match="not found in sink configuration"):
            factory("nonexistent")

    def test_copies_on_write_failure(self) -> None:
        from elspeth.plugins.infrastructure.runtime_factory import make_sink_factory

        config = self._make_config_with_sink(on_write_failure="quarantine")

        sink_cls = _make_recording_sink_class()
        manager = _PluginManagerFake(sink_cls)

        with patch("elspeth.plugins.infrastructure.manager.get_shared_plugin_manager", return_value=manager):
            factory = make_sink_factory(config)
            binding = factory("csv_out")

        assert binding.sink._on_write_failure == "quarantine"

    def test_returns_fresh_instances(self) -> None:
        from elspeth.plugins.infrastructure.runtime_factory import make_sink_factory

        config = self._make_config_with_sink()

        manager = _PluginManagerFake(_SinkFake)

        with patch("elspeth.plugins.infrastructure.manager.get_shared_plugin_manager", return_value=manager):
            factory = make_sink_factory(config)
            sink1 = factory("csv_out").sink
            sink2 = factory("csv_out").sink

        assert sink1 is not sink2

    @pytest.mark.parametrize("close_failure", [None, OSError("close failed"), AuditIntegrityError("audit failed")])
    def test_binding_failure_closes_constructed_sink(self, close_failure: Exception | None) -> None:
        from elspeth.plugins.infrastructure.runtime_factory import make_sink_factory
        from elspeth.plugins.sinks.json_sink import JSONSink

        config = self._make_config_with_sink(plugin_name="json")
        config.sinks["csv_out"].options["schema"] = {"mode": "observed"}
        failure = ValueError("invalid export capability")
        expected = close_failure if isinstance(close_failure, AuditIntegrityError) else failure
        with (
            patch.object(JSONSink, "_resolve_sink_effect_mode", side_effect=failure),
            patch.object(JSONSink, "close", autospec=True, side_effect=close_failure) as close,
            pytest.raises(type(expected)) as caught,
        ):
            make_sink_factory(config)("csv_out")

        assert caught.value is expected
        close.assert_called_once()
