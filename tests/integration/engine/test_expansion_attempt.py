"""An ordinary expansion must commit under the claim that produced its children."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, PluginSchema, Token
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.data_flow.tokens import RowTokenRepository, _PreparedChild
from elspeth.core.landscape.schema import (
    group_records_table,
    payload_uses_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import _TestSchema, create_observed_contract
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.engine.test_follower_retry_and_reclaim import _begin_run, _rotations, _Run


class _Expand(BaseTransform):
    name = "expand_attempt"
    creates_tokens = True
    determinism = Determinism.NON_DETERMINISTIC
    input_schema: ClassVar[type[PluginSchema]] = _TestSchema
    output_schema: type[PluginSchema] = _TestSchema

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.input = "inbound"
        self.on_success = "output"
        self.on_error = "discard"
        self.values = (1, 2)

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        return TransformResult.success_multi(
            [PipelineRow({**row.to_dict(), "value": value}, row.contract) for value in self.values],
            success_reason={"action": "split"},
        )


def _assert_committed(run: _Run, expected: dict[str, str]) -> None:
    """Check committed token owners independently of any acquired payload bytes."""
    t, u = tokens_table.c, payload_uses_table.c
    with run.db.read_only_connection() as conn:
        children = conn.execute(select(t.token_id, t.token_data_ref).where(t.token_id != run.token_id)).all()
        groups = conn.execute(select(group_records_table.c.opener_token_id, group_records_table.c.member_count)).all()
        refs = conn.execute(select(u.site, u.digest).where(u.owner_id == run.run_id, u.site.endswith(stable_hash("token_data_ref")))).all()
    assert set(refs) == {
        (stable_hash((run.run_id, "tokens", key)) + stable_hash("token_data_ref"), digest) for key, digest in expected.items()
    }
    assert sorted(children) == sorted(expected.items())
    assert [tuple(group) for group in groups] == ([(run.token_id, len(expected))] if expected else [])
    assert run.outcomes() == ([("transient", "expand_parent", True)] if expected else [])


def test_scheduled_expansion_requires_the_parent_claim(tmp_path: Path) -> None:
    run = _begin_run(tmp_path, lambda _sweep, _clock: [_Expand()])
    try:
        work = run.initial_work
        child = {"src": "orders", "value": 1}
        with pytest.raises(AuditIntegrityError, match="scheduled parent"):
            run.factory.data_flow.expand_token(
                TokenRef(token_id=run.token_id, run_id=run.run_id),
                work.row_id,
                [child],
                member_token=run.leader.membership,
                output_contract=create_observed_contract(child),
                node_id=work.node_id,
            )
        _assert_committed(run, {})
        assert run.work_items() == [("ready", 1, None, None)]
    finally:
        run.db.close()


@pytest.mark.parametrize("before_commit", [True, False], ids=["stale-after-prepare", "replay-after-commit"])
def test_ordinary_expansion_respects_claim_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_commit: bool) -> None:
    _rotate_expansion(tmp_path, monkeypatch, before_commit=before_commit, db_url=None)


@pytest.mark.testcontainer
def test_ordinary_expansion_respects_claim_rotation_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _rotate_expansion(tmp_path, monkeypatch, before_commit=True, db_url=url)


def _rotate_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, before_commit: bool, db_url: str | None) -> None:
    transform = _Expand()
    sweeps: list[Callable[[str], None]] = []

    def build(sweep: Callable[[str], None], _clock: MockClock) -> list[BaseTransform]:
        sweeps.append(sweep)
        return [transform]

    run = _begin_run(tmp_path, build, db_url=db_url)
    (rotate,) = sweeps
    prepare = RowTokenRepository._prepare_outputs
    expand = RowTokenRepository.expand_token
    staged: list[dict[str, str]] = []

    def after_prepare(self: RowTokenRepository, store: RunPayloadStore | None, **kwargs: Any) -> list[_PreparedChild]:
        outputs = prepare(self, store, **kwargs)
        if kwargs["verb"] == "expand_token" and not kwargs["replay"]:
            assert store is not None
            refs = {}
            for output, envelope in zip(outputs, kwargs["envelopes"], strict=True):
                assert [(u.site, u.digest) for u in output.uses] == [
                    (stable_hash((run.run_id, "tokens", output.token_id)) + stable_hash("token_data_ref"), envelope.digest)
                ]
                assert (store.binding.root / envelope.digest[:2] / envelope.digest).read_bytes() == envelope.content
                refs[output.token_id] = envelope.digest
            assert len(refs) == 2
            staged.append(refs)
            if before_commit and len(staged) == 1:
                rotate(run.run_id)
        return outputs

    def after_commit(self: RowTokenRepository, *args: Any, **kwargs: Any) -> tuple[list[Token], str]:
        result = expand(self, *args, **kwargs)
        rotate(run.run_id)
        return result

    monkeypatch.setattr(RowTokenRepository, "_prepare_outputs", after_prepare)
    try:
        first, ctx = run.follower()
        with monkeypatch.context() as first_claim:
            if not before_commit:
                first_claim.setattr(RowTokenRepository, "expand_token", after_commit)
            assert first._processor.drain_follower_ready_work(ctx) == []
        assert _rotations(run) == [(1, 2)]
        assert run.work_items() == [("ready", 2, None, None)]
        (original,) = staged
        _assert_committed(run, {} if before_commit else original)

        # An uncommitted proposal may change. A committed expansion must
        # instead replay its original token IDs and publication receipts.
        if before_commit:
            transform.values = (3, 4)
        second, ctx = run.follower("worker:expansion-retry")
        second._processor.drain_follower_ready_work(ctx)
        assert len(staged) == (2 if before_commit else 1)
        if before_commit:
            assert set(original.values()).isdisjoint(staged[-1].values())
        _assert_committed(run, staged[-1])
        work = token_work_items_table.c
        with run.db.read_only_connection() as conn:
            parked = conn.execute(select(work.token_id, work.row_payload_json).where(work.status == "pending_sink")).all()
        assert {row.token_id for row in parked} == set(staged[-1])
        values = [run.factory.scheduler.deserialize_row_payload(row.row_payload_json)["value"] for row in parked]
        assert sorted(values) == list(transform.values)
        assert run.work_items() == [("terminal", 2, None, None)]
    finally:
        run.db.close()
