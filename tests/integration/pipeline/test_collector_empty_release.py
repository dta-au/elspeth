"""A top-level collector can consume a nonempty group and successfully emit no children."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine, select

from elspeth.contracts import PipelineRow
from elspeth.contracts.enums import FrameKind, NodeStateStatus, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.schema import (
    group_losses_table,
    group_records_table,
    node_states_table,
    runs_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.batch_stats import BatchStats
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_barrier_hold_payload import resume_pipeline, run_pipeline
from tests.integration.pipeline.test_collector_happy_path import _build_and_run
from tests.integration.pipeline.test_collector_release_identity import _release_tokens
from tests.integration.pipeline.test_collector_release_restart import _interrupt_release, _quarantine_pipeline
from tests.integration.pipeline.test_stop_probe_sweep import _undecided_tokens


def _summary_with_input_fields(result: TransformResult, rows: list[PipelineRow]) -> TransformResult:
    assert result.row is not None
    input_contract = rows[0].contract
    output_contract = result.row.contract
    input_names = {field.normalized_name for field in input_contract.fields}
    combined_contract = SchemaContract(
        mode=output_contract.mode,
        fields=(*input_contract.fields, *(field for field in output_contract.fields if field.normalized_name not in input_names)),
        locked=output_contract.locked,
    )
    data = rows[0].to_dict()
    data.update(result.row.to_dict())
    return TransformResult.success(
        PipelineRow(data, combined_contract),
        success_reason=result.success_reason,
        context_after=result.context_after,
    )


@pytest.mark.parametrize(
    ("empty_sizes", "expected_sums"),
    [
        pytest.param((), [6, 12], id="ordinary"),
        pytest.param((3,), [12], id="empty-then-ordinary"),
        pytest.param((3, 2), [], id="all-empty"),
    ],
)
def test_top_level_collector_consumes_members_even_without_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_sizes: tuple[int, ...], expected_sums: list[int]
) -> None:
    original = BatchStats.process
    calls: list[list[int]] = []
    monkeypatch.setattr(BatchStats, "passes_through_input", True)
    monkeypatch.setattr(BatchStats, "can_drop_rows", True)

    def flush(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        calls.append([row["item"] for row in rows])
        if len(rows) in empty_sizes:
            return TransformResult.success_empty(success_reason={"action": "processed"})
        return _summary_with_input_fields(original(self, rows, ctx), rows)

    monkeypatch.setattr(BatchStats, "process", flush)
    db_path, result, output = _build_and_run(tmp_path)
    assert calls == [[3, 1, 2], [5, 7]]
    assert [row["sum"] for row in output] == expected_sums
    assert result["rows_processed"] == 2
    assert result["rows_succeeded"] == len(expected_sums)
    assert result["rows_quarantined"] == result["rows_coalesce_failed"] == 0
    assert result["rows_coalesced"] == result["rows_failed"] == result["collector_groups_failed"] == 0
    # Consumed members supply no clean output indicator. A nonempty run
    # without successes or quarantines keeps the RunResult failure policy.
    assert result["status"] == (RunStatus.COMPLETED if expected_sums else RunStatus.FAILED).value

    groups = group_records_table.c
    work = token_work_items_table.c
    outcomes = token_outcomes_table.c
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            assert conn.execute(select(runs_table.c.status)).scalar_one() == result["status"]
            expansions = conn.execute(
                select(groups.member_count, groups.opener_token_id).where(groups.kind == FrameKind.EXPAND.value)
            ).all()
            journal = conn.execute(select(work.token_id, work.status, work.collector_name)).all()
            terminals = conn.execute(select(outcomes.token_id, outcomes.outcome, outcomes.path, outcomes.sink_name)).all()
    finally:
        engine.dispose()

    # Each flush mints a durable release opened by a consumed member, even at size zero.
    members = {row.token_id for row in journal if row.collector_name == "page_stitcher"}
    assert len(members) == 5
    assert all(row.status == TokenWorkStatus.TERMINAL.value for row in journal)
    release_sizes = sorted(group.member_count for group in expansions if group.opener_token_id in members)
    assert release_sizes == [0] * len(empty_sizes) + [1] * len(expected_sums)
    consumed = [row for row in terminals if row.path == TerminalPath.COALESCED.value]
    assert sorted(row.token_id for row in consumed) == sorted(members)
    assert all(row.outcome == TerminalOutcome.SUCCESS.value and row.sink_name is None for row in consumed)
    routed = [(row.outcome, row.sink_name) for row in terminals if row.path == TerminalPath.DEFAULT_FLOW.value]
    assert routed == [(TerminalOutcome.SUCCESS.value, "out")] * len(expected_sums)


@pytest.mark.parametrize("lose_first", [False, True], ids=["require-all", "best-effort-loss"])
def test_restart_settles_empty_release_with_quarantine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lose_first: bool) -> None:
    """The quarantine index addresses compact plugin input, even after a lost page."""
    shape = _quarantine_pipeline(monkeypatch)
    if lose_first:
        settings, loss = nested._SHAPES[shape]
        settings = settings.replace("policy: require_all", "policy: best_effort").replace("on_success: page_in", "on_success: check_page")
        settings += """
gates:
  - name: check
    input: check_page
    condition: "row['item'] < 0"
    on_error: discard
    routes: {{"true": discard, "false": page_in}}
"""
        monkeypatch.setitem(nested._SHAPES, shape, (settings, loss))
    docs = [dict(nested._DOCS[0], items=[-1, 1, 0] if lose_first else [1, 0])]
    original = BatchReplicate.process
    calls: list[list[int]] = []
    monkeypatch.setattr(BatchReplicate, "can_drop_rows", True)

    def empty(self: BatchReplicate, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        calls.append([row["item"] for row in rows])
        result = original(self, rows, ctx)
        assert result.success_reason is not None
        return TransformResult.success_empty(success_reason=result.success_reason)

    monkeypatch.setattr(BatchReplicate, "process", empty)
    control = nested._build(tmp_path / "control", shape, docs=docs)
    try:
        control["catalog"] = read_openrouter_catalog_snapshot_id()
        expected = run_pipeline(control).to_dict()
        assert expected["status"] == RunStatus.COMPLETED_WITH_FAILURES.value
        assert expected["rows_failed"] == expected["rows_quarantined"] == 1
        assert expected["collector_groups_failed"] == expected["rows_coalesced"] == 0
    finally:
        control["db"].close()

    root = tmp_path / "cut"
    env = nested._build(root, shape, docs=docs)
    groups, work, parents = group_records_table.c, token_work_items_table.c, token_parents_table.c
    outcomes, losses = token_outcomes_table.c, group_losses_table.c
    release = select(groups.group_id, groups.closes_group_id, groups.opener_token_id, groups.member_count).where(
        groups.closes_group_id.is_not(None)
    )
    try:
        _interrupt_release(env, monkeypatch, "before-terminals")
        with env["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            journal = select(work.token_id).order_by(work.token_id)
            original_work = conn.execute(journal).all()
            minted = conn.execute(release).one()
            assert minted.member_count == 0
            assert not conn.execute(_release_tokens()).all()
            blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            ordered = select(parents.token_id, parents.ordinal).where(parents.token_id.in_(blocked)).order_by(parents.ordinal)
            survivor, quarantined = conn.execute(ordered).all()
            assert minted.opener_token_id == survivor.token_id
            assert quarantined.ordinal == (2 if lose_first else 1)
            decisions = select(outcomes.token_id, outcomes.outcome, outcomes.path, outcomes.error_hash).where(
                outcomes.token_id.in_([survivor.token_id, quarantined.token_id]), outcomes.completed == 1
            )
            quarantine = (
                quarantined.token_id,
                TerminalOutcome.FAILURE,
                TerminalPath.QUARANTINED_AT_SOURCE,
                compute_error_hash(f"quarantined_in_group:{minted.closes_group_id}:1"),
            )
            assert conn.execute(decisions).all() == [quarantine]
    finally:
        env["db"].close()

    env = nested._build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        actual = resume_pipeline(env).to_dict()
        assert calls == [[1, 0], [1, 0]]
        assert actual == dict(expected, run_id=run_id)
        assert not _undecided_tokens(env)
        with env["db"].connection() as conn:
            assert conn.execute(release).one() == minted
            assert conn.execute(journal).all() == original_work
            assert not conn.execute(_release_tokens()).all()
            assert not conn.execute(select(work.token_id).where(work.status == TokenWorkStatus.BLOCKED)).all()
            assert sorted(conn.execute(decisions)) == sorted(
                [quarantine, (survivor.token_id, TerminalOutcome.SUCCESS, TerminalPath.COALESCED, None)]
            )
            if lose_first:
                lost = conn.execute(
                    select(losses.token_id).where(losses.group_id == minted.closes_group_id, losses.adopted_epoch.is_not(None))
                ).scalar_one()
                assert conn.execute(select(parents.ordinal).where(parents.token_id == lost)).scalar_one() == 0
                assert (
                    conn.execute(select(outcomes.path).where(outcomes.token_id == lost, outcomes.completed == 1)).scalar_one()
                    == TerminalPath.GATE_DISCARDED
                )
        output = root / "out.jsonl"
        assert not output.exists() or not output.read_text()
    finally:
        env["db"].close()


def test_empty_success_without_filter_declaration_fails_each_group_without_a_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[int]] = []

    def empty(_self: BatchStats, rows: list[PipelineRow], _ctx: PluginContext) -> TransformResult:
        calls.append([row["item"] for row in rows])
        return TransformResult.success_empty(success_reason={"action": "processed"})

    monkeypatch.setattr(BatchStats, "process", empty)
    db_path, result, output = _build_and_run(tmp_path)

    assert calls == [[3, 1, 2], [5, 7]]
    assert output == []
    assert result["collector_groups_failed"] == 2

    groups = group_records_table.c
    work = token_work_items_table.c
    outcomes = token_outcomes_table.c
    states = node_states_table.c
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            members = conn.execute(select(work.token_id, work.node_id, work.status).where(work.collector_name == "page_stitcher")).all()
            member_ids = [member.token_id for member in members]
            collector_node_ids = {member.node_id for member in members}
            terminals = conn.execute(
                select(outcomes.token_id, outcomes.outcome, outcomes.path).where(outcomes.token_id.in_(member_ids))
            ).all()
            holds = conn.execute(
                select(states.token_id, states.status).where(states.token_id.in_(member_ids), states.node_id.in_(collector_node_ids))
            ).all()
            releases = conn.execute(select(groups.group_id).where(groups.closes_group_id.is_not(None))).all()
    finally:
        engine.dispose()

    assert len(member_ids) == len(set(member_ids)) == 5
    assert all(member.status == TokenWorkStatus.TERMINAL.value for member in members)
    assert sorted(terminals) == sorted((token_id, TerminalOutcome.FAILURE.value, TerminalPath.UNROUTED.value) for token_id in member_ids)
    assert sorted(holds) == sorted((token_id, NodeStateStatus.FAILED.value) for token_id in member_ids)
    assert releases == []
