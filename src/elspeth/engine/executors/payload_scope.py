"""Tell the plugin payload port which rows the current plugin call works on."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from elspeth.contracts import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore


@contextmanager
def payload_row_scope(ctx: PluginContext, tokens: Sequence[TokenInfo]) -> Iterator[None]:
    """A replay store carries the source run's refusals, and an audit-only store has none."""
    store = ctx.payload_store
    if not isinstance(store, PluginPayloadStore):
        yield
        return
    with store.reading_rows(tuple(dict.fromkeys(token.row_id for token in tokens))):
        yield
