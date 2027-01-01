"""Owned carriers for the shared content-protection route decision."""

from __future__ import annotations

from dataclasses import dataclass

from elspeth.contracts.plugin_capabilities import PluginCapability


@dataclass(frozen=True, slots=True)
class BlockingControlRoute:
    """One blocking control and the sink named by its direct error route."""

    node_id: str
    node_name: str
    capabilities: frozenset[PluginCapability]
    error_sink_id: str | None
    node_position: int | None = None


@dataclass(frozen=True, slots=True)
class BlockingControlSharedOutput:
    """A sink reached by both the control's error and success routes."""

    node_name: str
    output_name: str
    capabilities: frozenset[PluginCapability]
    rejection_path: tuple[str, ...] = ()
    node_position: int | None = None
    output_position: int | None = None
    rejection_positions: tuple[int, ...] = ()
