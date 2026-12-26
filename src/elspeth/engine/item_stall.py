"""How long a living worker may keep a row without renewing its lease."""

from __future__ import annotations

from collections.abc import Iterable

from elspeth.contracts.batch_runtime import TimeBoundedCall
from elspeth.contracts.coordination import DEFAULT_ITEM_STALL_BUDGET_SECONDS


def item_stall_seconds(plugins: Iterable[object]) -> float:
    """Seconds past its lease after which a living worker's row goes to another worker.

    A worker renews the lease between plugin calls and while it waits for the
    local rate limiter, for its next attempt or for a service that is away,
    never inside a request. A plugin's stated time includes its own waits. So the
    longest stretch without a renewal is the longest call that a configured
    transform states, plus the engine's own work around it, for which the
    default budget is the margin.

    Only the leader takes rows back, so only the leader uses this value. It
    fits the calls of every worker of the run: the stated times come from the
    transform options, a join requires the settings of the run, and a resume
    requires the same options in every node (``CheckpointCompatibilityValidator``).
    """
    longest = max((plugin.longest_call_seconds for plugin in plugins if isinstance(plugin, TimeBoundedCall)), default=0.0)
    return DEFAULT_ITEM_STALL_BUDGET_SECONDS + longest
