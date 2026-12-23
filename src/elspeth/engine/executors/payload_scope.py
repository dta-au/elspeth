"""Tell the plugin payload port which step and which rows the current plugin call works on."""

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
    row_ids = tuple(dict.fromkeys(token.row_id for token in tokens))
    if isinstance(store, PluginPayloadStore):
        state = (ctx.state_id, tokens[0].row_data) if len(tokens) == 1 and ctx.state_id is not None else None
        scope = store.reading_rows(row_ids, node_id=ctx.node_id, state=state)
    else:
        scope = store.reading_rows(row_ids, node_id=ctx.node_id)
    with scope:
        yield
