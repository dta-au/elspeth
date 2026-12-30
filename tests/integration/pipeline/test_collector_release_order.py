"""Collector restart must verify the original output order before settlement."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import CommittedCollect
from elspeth.contracts.enums import FrameKind, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.schema import (
    group_records_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_collector_release_identity import _release_tokens
from tests.integration.pipeline.test_collector_release_restart import _interrupt_release, _quarantine_pipeline
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run


@pytest.mark.parametrize("damage", ["reverse", "empty_edge", "empty_frame"])
def test_collector_verdict_replay_checks_original_child_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    """Replay the recorder request under the same leader, including a zero-output close."""
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[1, 0, 2])])
    collect = DataFlowRepository.collect_tokens

    def replay(repo: DataFlowRepository, **kwargs: Any) -> CommittedCollect:
        empty = damage != "reverse"
        if empty:
            kwargs.update(output_payloads=[], output_contracts=[])
        original = collect(repo, **kwargs)
        assert len(original.children) == (0 if empty else 3)
        assert collect(repo, **kwargs) == original
        if empty:
            representative = kwargs["member_refs"][0]
            with env["db"].engine.begin() as conn:
                # Supply only one contradictory witness, leaving every arrival intact.
                source = select(tokens_table).where(tokens_table.c.token_id == representative.token_id)
                child = dict(conn.execute(source).mappings().one(), token_id="unexpected-child")
                conn.execute(tokens_table.insert().values(**child))
                identity = {"token_id": child["token_id"], "run_id": representative.run_id}
                if damage == "empty_edge":
                    conn.execute(token_parents_table.insert().values(**identity, parent_token_id=representative.token_id, ordinal=0))
                else:
                    conn.execute(
                        token_lineage_frames_table.insert().values(
                            **identity, depth=0, kind=FrameKind.EXPAND, group_id=original.release_group_id, member_key=child["token_id"]
                        )
                    )
            with pytest.raises(AuditIntegrityError, match="divergent collect replay"):
                collect(repo, **kwargs)
        else:
            # Even a re-drive proposing the same permutation as the damaged
            # edges must agree with the original successful flush.
            ids = [child.token_id for child in original.children]
            edges = token_parents_table.c
            with env["db"].engine.begin() as conn:
                reverse = token_parents_table.update().where(edges.token_id.in_(ids)).values(ordinal=2 - edges.ordinal)
                assert conn.execute(reverse).rowcount == 3
            kwargs["output_payloads"] = kwargs["output_payloads"][::-1]
            kwargs["output_contracts"] = kwargs["output_contracts"][::-1]
            with pytest.raises(AuditIntegrityError, match=r"(?i)collector"):
                collect(repo, **kwargs)
        raise nested._ProcessFault("checked recorder replay")

    monkeypatch.setattr(DataFlowRepository, "collect_tokens", replay)
    try:
        with pytest.raises(nested._ProcessFault, match="checked recorder replay"):
            _run(env, threading.Event())
    finally:
        env["db"].close()


@pytest.mark.parametrize(
    ("damage", "match"),
    [("wrong_hash", "prior collector terminal disagrees"), ("missing", "missing collector quarantine terminal")],
)
def test_collector_replay_requires_the_committed_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, match: str
) -> None:
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[1, 0, 2])])
    collect = DataFlowRepository.collect_tokens

    def replay(repo: DataFlowRepository, **kwargs: Any) -> CommittedCollect:
        original = collect(repo, **kwargs)
        assert len(original.children) == 3
        assert collect(repo, **kwargs) == original
        outcomes = token_outcomes_table.c
        quarantine = outcomes.path == TerminalPath.QUARANTINED_AT_SOURCE
        with env["db"].engine.begin() as conn:
            if damage == "missing":
                assert conn.execute(token_outcomes_table.delete().where(quarantine)).rowcount == 1
            else:
                assert conn.execute(token_outcomes_table.update().where(quarantine).values(error_hash="0" * 16)).rowcount == 1
        with pytest.raises(AuditIntegrityError, match=match):
            collect(repo, **kwargs)
        groups = group_records_table.c
        with env["db"].connection() as conn:
            releases = select(groups.group_id).where(groups.closes_group_id.is_not(None))
            assert conn.execute(releases).scalar_one() == original.release_group_id
            assert set(conn.execute(_release_tokens()).scalars()) == {child.token_id for child in original.children}
        raise nested._ProcessFault("checked quarantine replay")

    monkeypatch.setattr(DataFlowRepository, "collect_tokens", replay)
    try:
        with pytest.raises(nested._ProcessFault, match="checked quarantine replay"):
            _run(env, threading.Event())
    finally:
        env["db"].close()


def test_restart_refuses_swapped_collector_release_ordinals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_swapped_ordinals(tmp_path, monkeypatch, database_url=None)


@pytest.mark.testcontainer
def test_restart_refuses_swapped_collector_ordinals_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _refuse_swapped_ordinals(tmp_path, monkeypatch, database_url=url)


def _refuse_swapped_ordinals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, database_url: str | None) -> None:
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[1, 0, 2])], database_url=database_url)
    parents, work, outcomes = token_parents_table.c, token_work_items_table.c, token_outcomes_table.c
    blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
    try:
        _interrupt_release(env, monkeypatch, "before-terminals")
        with env["db"].engine.begin() as conn:
            members = set(conn.execute(blocked).scalars())
            assert len(members) == 3
            decisions = select(outcomes.outcome_id).where(outcomes.token_id.in_(members), outcomes.completed == 1)
            quarantine = conn.execute(decisions).scalar_one()
            ordered = select(parents.token_id).where(parents.token_id.in_(_release_tokens())).order_by(parents.ordinal)
            first, second, third = conn.execute(ordered).scalars()
            # Keep a contiguous permutation with every payload and parent intact.
            swap = token_parents_table.update().where(parents.token_id.in_((first, second))).values(ordinal=1 - parents.ordinal)
            assert conn.execute(swap).rowcount == 2
            assert conn.execute(ordered).scalars().all() == [second, first, third]
    finally:
        env["db"].close()

    env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        with pytest.raises(AuditIntegrityError, match=r"(?i)collector"):
            _resume(env)
        with env["db"].connection() as conn:
            assert set(conn.execute(blocked).scalars()) == members
            assert conn.execute(decisions).scalar_one() == quarantine
            assert not conn.execute(select(work.token_id).where(work.token_id.in_((first, second, third)))).all()
    finally:
        env["db"].close()
