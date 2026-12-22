"""Rows for one output share one sink effect and each keeps its own error reference.

An error reference is the hash of the row's error message. A message that
names a line number or a match position gives every row its own reference.
These tests run the real sink executor, CSV sink and audit database.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import PendingOutcome, TerminalOutcome, TerminalPath, TokenInfo
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.sink_effects import (
    SinkEffectExecutionPurpose,
    SinkEffectMemberCandidate,
    SinkEffectRoutingContext,
    SinkEffectState,
)
from elspeth.core.canonical import canonical_json as pipeline_canonical_json
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.sink_effect_identity import compute_pipeline_membership_hash, resolve_sink_effect_members
from elspeth.core.landscape.schema import sink_effects_table
from elspeth.engine.executors.sink import SinkExecutor
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, expire_sink_effect_lease
from tests.integration.pipeline.test_csv_audit_context import _new_run, _reopen, _retention_sink
from tests.integration.pipeline.test_csv_required_row_retention import _context, _executor, _sink, _tokens

_ROUTES = [
    (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE),
    (TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED),
]
_ROUTE_IDS = ["source-reject", "transform-on-error"]


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[RecorderSetup]:
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield _new_run(db, tmp_path / "payloads", "worker-a")


def _reference(index: int) -> str:
    """A distinct 16-hex reference per row whose sort order is not the row order."""
    return f"{(index * 0x9E3779B97F4A7C15) % 2**64:016x}"


def _rows(count: int) -> list[dict[str, object]]:
    return [{"id": index, "text": f"row {index}"} for index in range(count)]


def _written(target: Path) -> list[dict[str, str]]:
    with target.open(newline="") as stream:
        return list(csv.DictReader(stream))


def _membership_hash(
    configured: RecorderSetup,
    tokens: list[TokenInfo],
    references: list[str],
    pair: tuple[TerminalOutcome, TerminalPath],
    *,
    audit_context: bool,
) -> str:
    """The effect's membership hash, computed here from each row's own reference."""
    outcome, path = pair
    candidates = []
    for token, reference in zip(tokens, references, strict=True):
        routing = SinkEffectRoutingContext(outcome=outcome, path=path, error_hash=reference) if audit_context else None
        candidates.append(
            SinkEffectMemberCandidate(
                token_id=token.token_id,
                row=json.loads(pipeline_canonical_json(token.row_data.to_dict())),
                pending_identity={"error_hash": reference, "outcome": outcome.value, "path": path.value},
                routing_context=routing,
            )
        )
    return compute_pipeline_membership_hash(resolve_sink_effect_members(configured.factory, candidates))


@pytest.mark.parametrize("pair", _ROUTES, ids=_ROUTE_IDS)
@pytest.mark.parametrize("audit_context", [True, False], ids=["audit-context-csv", "plain-csv"])
def test_rows_with_different_references_share_one_effect_and_keep_their_own(
    setup: RecorderSetup, tmp_path: Path, pair: tuple[TerminalOutcome, TerminalPath], audit_context: bool
) -> None:
    count = 12
    rows = _rows(count)
    tokens = _tokens(setup, rows)
    references = [_reference(index) for index in range(count)]
    assert len(set(references)) == count and references != sorted(references)
    target = tmp_path / "rejects.csv"
    sink = _retention_sink(setup, target) if audit_context else _sink(setup, target, name="rejects")
    outcome, path = pair

    _, counts = _executor(setup).write(
        sink,
        tokens,
        _context(setup, sink),
        1,
        sink_name="rejects",
        pending_outcome=PendingOutcome(outcome=outcome, path=path, error_hash=references[0]),
        effect_mode="write",
        join_group_id_by_token={token.token_id: None for token in tokens},
        error_hash_by_token={token.token_id: reference for token, reference in zip(tokens, references, strict=True)},
    )

    assert counts.total == 0
    effects = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert len(effects) == 1
    assert effects[0].state is SinkEffectState.FINALIZED
    members = setup.execution.sink_effects.get_members(effects[0].effect_id)
    assert [member.token_id for member in members] == [token.token_id for token in tokens]

    # Token outcomes: each row's own reference, none borrowed.
    for token, reference in zip(tokens, references, strict=True):
        recorded = setup.data_flow.get_token_outcome(token.token_id)
        assert recorded is not None and recorded.completed
        assert (recorded.outcome, recorded.path, recorded.error_hash, recorded.sink_name) == (outcome, path, reference, "rejects")

    # Effect membership: the durable hash binds each member to its own reference.
    own = _membership_hash(setup, tokens, references, pair, audit_context=audit_context)
    common = _membership_hash(setup, tokens, [references[0]] * count, pair, audit_context=audit_context)
    swapped = _membership_hash(setup, tokens, [references[1], references[0], *references[2:]], pair, audit_context=audit_context)
    assert len({own, common, swapped}) == 3
    assert effects[0].membership_or_manifest_hash == own

    # The file: every row once, in source order.
    records = _written(target)
    if audit_context:
        assert [record["token_id"] for record in records] == [token.token_id for token in tokens]
        assert [record["error_hash"] for record in records] == references
        assert [json.loads(record["row_json"]) for record in records] == rows
    else:
        assert [(int(record["id"]), record["text"]) for record in records] == [(row["id"], row["text"]) for row in rows]


def test_error_references_must_name_exactly_the_batch(setup: RecorderSetup, tmp_path: Path) -> None:
    tokens = _tokens(setup, _rows(2))
    target = tmp_path / "rejects.csv"
    sink = _sink(setup, target, name="rejects")

    def write(error_hash_by_token: dict[str, str | None]) -> None:
        _executor(setup).write(
            sink,
            tokens,
            _context(setup, sink),
            1,
            sink_name="rejects",
            pending_outcome=PendingOutcome(
                outcome=TerminalOutcome.FAILURE, path=TerminalPath.QUARANTINED_AT_SOURCE, error_hash=_reference(0)
            ),
            effect_mode="write",
            join_group_id_by_token={token.token_id: None for token in tokens},
            error_hash_by_token=error_hash_by_token,
        )

    with pytest.raises(OrchestrationInvariantError, match="do not name exactly the batch's tokens"):
        write({tokens[0].token_id: _reference(0)})
    with pytest.raises(OrchestrationInvariantError, match="do not name exactly the batch's tokens"):
        write({tokens[0].token_id: _reference(0), "another-token": _reference(1)})
    # A source reject always carries a reference; a missing one is refused, not defaulted.
    with pytest.raises(OrchestrationInvariantError, match="outcome and path do not allow"):
        write({tokens[0].token_id: _reference(0), tokens[1].token_id: None})
    assert setup.execution.sink_effects.get_effects_for_run(setup.run_id) == ()
    assert not target.exists()


_CUT_SEAMS = [
    SinkEffectExecutionSeam.BEFORE_RESERVATION,
    SinkEffectExecutionSeam.AFTER_RESERVATION,
    SinkEffectExecutionSeam.AFTER_PLAN_CAS,
    SinkEffectExecutionSeam.BEFORE_EFFECT,
    SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN,
    SinkEffectExecutionSeam.AFTER_RETURN_BEFORE_FINALIZE,
    SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE,
]


@pytest.mark.parametrize("seam", _CUT_SEAMS, ids=[seam.value for seam in _CUT_SEAMS])
@pytest.mark.parametrize("resume", [False, True], ids=["same-mode", "resume-append"])
def test_run_cut_under_one_effect_per_reference_completes_under_a_shared_write(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: SinkEffectExecutionSeam, resume: bool
) -> None:
    """A run cut while it still wrote one effect per error reference continues correctly.

    The first writes are made the way the previous grouping made them: one
    write per reference, each with one row and its reference in the pending
    outcome. The fourth is cut at ``seam``. The run then restarts and writes
    every row still owed, and the rows already written, in one shared write.
    Nothing is written twice and nothing is lost.
    """
    count = 9
    rows = _rows(count)
    tokens = _tokens(setup, rows)
    references = [_reference(index) for index in range(count)]
    target = tmp_path / "rejects.csv"
    sink = _retention_sink(setup, target)
    pair = (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)

    def write_alone(index: int) -> None:
        _executor(setup).write(
            sink,
            [tokens[index]],
            _context(setup, sink),
            1,
            sink_name="rejects",
            pending_outcome=PendingOutcome(outcome=pair[0], path=pair[1], error_hash=references[index]),
            effect_mode="write",
            join_group_id_by_token={tokens[index].token_id: None},
        )

    for index in range(3):
        write_alone(index)

    armed = True
    original_fault = SinkEffectCoordinator._fault

    def interrupt(self: SinkEffectCoordinator, actual: SinkEffectExecutionSeam) -> None:
        nonlocal armed
        if armed and actual is seam:
            armed = False
            raise SinkEffectInjectedFault(actual)
        original_fault(self, actual)

    monkeypatch.setattr(SinkEffectCoordinator, "_fault", interrupt)
    with pytest.raises(SinkEffectInjectedFault):
        write_alone(3)
    monkeypatch.setattr(SinkEffectCoordinator, "_fault", original_fault)
    effects_at_cut = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    expected_at_cut = 3 if seam is SinkEffectExecutionSeam.BEFORE_RESERVATION else 4
    assert len(effects_at_cut) == expected_at_cut

    # The process that was cut is gone. Age the lease it left behind so the
    # restart takes the open effect over now, as it would after the lease's
    # real expiry.
    with setup.db.engine.begin() as connection:
        leased = connection.execute(
            select(sink_effects_table.c.effect_id).where(
                sink_effects_table.c.run_id == setup.run_id,
                sink_effects_table.c.lease_expires_at.is_not(None),
            )
        ).scalars()
        leased_effect_ids = tuple(leased)
    for effect_id in leased_effect_ids:
        expire_sink_effect_lease(setup.db.engine, effect_id)

    recovered = _reopen(setup, tmp_path / "payloads")
    fresh_sink = inject_write_failure(CSVSink(dict(sink.config)), "discard")
    fresh_sink.node_id = sink.node_id
    effect_mode = "write"
    if resume:
        resolved = CSVSink._resolve_sink_effect_mode(dict(fresh_sink.config), purpose=SinkEffectExecutionPurpose.RESUME)
        assert resolved is not None
        fresh_sink.configure_for_resume()
        effect_mode = resolved.value
    executor = SinkExecutor(
        recovered.execution,
        recovered.data_flow,
        SpanFactory(),
        recovered.run_id,
        factory=recovered.factory,
        worker_id="worker-b",
        coordination_token=recovered.coordination_token,
    )
    _, counts = executor.write(
        fresh_sink,
        tokens,
        _context(recovered, fresh_sink),
        1,
        sink_name="rejects",
        pending_outcome=PendingOutcome(outcome=pair[0], path=pair[1], error_hash=references[0]),
        effect_mode=effect_mode,
        join_group_id_by_token={token.token_id: None for token in tokens},
        error_hash_by_token={token.token_id: reference for token, reference in zip(tokens, references, strict=True)},
    )

    assert counts.total == 0
    records = _written(target)
    assert [record["token_id"] for record in records] == [token.token_id for token in tokens]
    assert [record["error_hash"] for record in records] == references
    assert [json.loads(record["row_json"]) for record in records] == rows
    for token, reference in zip(tokens, references, strict=True):
        recorded = recovered.data_flow.get_token_outcome(token.token_id)
        assert recorded is not None and recorded.completed and recorded.error_hash == reference

    effects = recovered.execution.sink_effects.get_effects_for_run(recovered.run_id)
    assert all(effect.state is SinkEffectState.FINALIZED for effect in effects)
    # The effects made before the cut keep their identity; the rows still
    # owed share one new effect, whatever their references are.
    assert {effect.effect_id for effect in effects_at_cut} <= {effect.effect_id for effect in effects}
    assert len(effects) == expected_at_cut + 1
    assert sorted(effect.stream_sequence for effect in effects) == list(range(expected_at_cut + 1))
    member_counts = sorted(len(recovered.execution.sink_effects.get_members(effect.effect_id)) for effect in effects)
    assert member_counts == [1] * expected_at_cut + [count - expected_at_cut]
