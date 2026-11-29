"""Route-only collection from nominally typed plugin instances."""

from __future__ import annotations

import structlog

from elspeth.contracts.plugin_cost import KnownRowCost, NoKnownCost
from elspeth.core.llm_pricing import KnownInputPricingError
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.web.execution._validation_model import InstantiatedRuntime
from elspeth.web.execution.schemas import KnownCostNode, KnownCostsReport

slog = structlog.get_logger()


def _node_known_cost(node_id: str, plugin: object) -> KnownCostNode:
    """One transform node's entry.

    The price catalogue is the only outside input here: an entry it holds
    that cannot be read or applied is the node's price-unavailable state.
    Anything else raised by the plugin's own cost method, or a return that is
    not one of the two owned declarations, is a plugin contract break and
    propagates.
    """
    # ADR-032: the capability is a method of the owned BaseTransform,
    # admitted nominally; any other transform has no cost data.
    if not isinstance(plugin, BaseTransform):
        return KnownCostNode.no_cost_data()
    try:
        cost = plugin.known_row_cost()
    except KnownInputPricingError as exc:
        # Only the class name is logged; a message could carry configuration
        # values or prompt text.
        slog.warning("known_cost_pricing_failed", node_id=node_id, exc_class=type(exc).__name__)
        return KnownCostNode.price_unavailable()
    # ADR-032: both declarations are owned classes, admitted nominally.
    if isinstance(cost, NoKnownCost):
        return KnownCostNode.no_cost_data()
    if not isinstance(cost, KnownRowCost):
        raise TypeError(f"{type(plugin).__name__}.known_row_cost() returned {type(cost).__name__}, not a known-row-cost declaration")
    return KnownCostNode.known(cost)


def collect_known_costs(instantiated: InstantiatedRuntime) -> KnownCostsReport:
    """Give every transform node an entry."""
    return KnownCostsReport(
        status="computed",
        reason=None,
        nodes={wired.settings.name: _node_known_cost(wired.settings.name, wired.plugin) for wired in instantiated.bundle.transforms},
    )
