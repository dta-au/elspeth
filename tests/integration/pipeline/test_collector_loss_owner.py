"""An EXPAND frame proves membership. Its durable opener determines which collector owns it."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape.scheduler_repository import GroupLoss, TokenSchedulerRepository
from elspeth.core.landscape.schema import collector_group_failures_table, group_losses_table
from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested


@pytest.mark.parametrize("fault", ["none", "ledger", "notification"])
def test_collector_loss_must_belong_to_the_declared_opener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    # Both expansions have real node states. Null values fail only the first
    # branch's multiplication, so the second collector has no natural losses.
    env = nested._build(tmp_path, "collector-in-coalesce-losing-all", docs=[dict(nested._DOCS[0], items=[None, None])])
    read = TokenSchedulerRepository.list_unadopted_group_losses
    notify = CollectorExecutor.notify_member_lost
    target: set[str] = set()

    def move_loss(scheduler: TokenSchedulerRepository, **kwargs: Any) -> list[GroupLoss]:
        rows = read(scheduler, **kwargs)
        for row in rows:
            if row.closer_name == "stitch":
                target.add(row.group_id)
                if fault == "ledger":
                    with env["db"].write_connection() as conn:
                        changed = conn.execute(
                            update(group_losses_table).where(group_losses_table.c.loss_id == row.loss_id).values(closer_name="stitch_b")
                        )
                        assert changed.rowcount == 1
        return read(scheduler, **kwargs) if fault == "ledger" else rows

    def misdirect(
        executor: CollectorExecutor, collector_name: str, group_id: str, member_key: str, reason: str, ctx: PluginContext
    ) -> CollectorOutcome | None:
        if collector_name == "stitch":
            collector_name = "stitch_b"
        return notify(executor, collector_name, group_id, member_key, reason, ctx)

    monkeypatch.setattr(TokenSchedulerRepository, "list_unadopted_group_losses", move_loss)
    if fault == "notification":
        monkeypatch.setattr(CollectorExecutor, "notify_member_lost", misdirect)
    try:
        if fault == "none":
            nested._run(env, threading.Event())
        else:
            with pytest.raises(AuditIntegrityError, match=r"stitch_b.*opener.*stitch"):
                nested._run(env, threading.Event())
        (group_id,) = target
        with env["db"].connection() as conn:
            failures = collector_group_failures_table.c
            verdicts = conn.execute(select(failures.collector_node_id).where(failures.group_id == group_id)).scalars().all()
            losses = group_losses_table.c
            epochs = conn.execute(select(losses.adopted_epoch).where(losses.group_id == group_id)).scalars().all()
        if fault == "none":
            bindings = nested.group_binding_view_from_graph(env["graph"])
            assert verdicts == [bindings.collector_closer_nodes["stitch"]]
            assert epochs == [1, 1]
            assert nested._status(env) == "completed_with_failures"
        else:
            assert verdicts == []
            assert epochs == ([None] if fault == "ledger" else [1])
    finally:
        env["db"].close()
