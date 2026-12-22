"""Tell the plugin payload port which rows the current plugin call works on."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from elspeth.contracts import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.payload_ledger.plugin_access import PluginPayloadStore
from elspeth.core.replay_payload_store import SourceBoundPayloadStore


@contextmanager
def payload_row_scope(ctx: PluginContext, tokens: Sequence[TokenInfo]) -> Iterator[None]:
    """An audit-only store records no refusals, so it needs no scope."""
    store = ctx.payload_store
    if not isinstance(store, (PluginPayloadStore, SourceBoundPayloadStore)):
        yield
        return
    with store.reading_rows(tuple(dict.fromkeys(token.row_id for token in tokens))):
        yield
