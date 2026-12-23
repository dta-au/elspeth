"""Property proofs for deterministic sink-effect identity."""

from __future__ import annotations

from dataclasses import dataclass

from hypothesis import given
from hypothesis import strategies as st

from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.sink_effects import SinkEffectMemberCandidate, SinkEffectRole
from elspeth.core.landscape.execution.sink_effect_identity import (
    compute_pipeline_effect_identity,
    resolve_sink_effect_members,
)


@dataclass(frozen=True)
class _Token:
    token_id: str
    row_id: str
    run_id: str = "run-1"
    join_group_id: str | None = None
    lineage_path: tuple[LineageFrame, ...] = ()


@dataclass(frozen=True)
class _Row:
    row_id: str
    run_id: str
    ingest_sequence: int


@dataclass(frozen=True)
class _Parent:
    token_id: str
    parent_token_id: str
    ordinal: int


class _Source:
    def __init__(self, size: int) -> None:
        self.query = self
        self.tokens = {f"t{i}": _Token(f"t{i}", "r0") for i in range(size)}
        self.rows = {"r0": _Row("r0", "run-1", 0)}

    def get_tokens_by_ids(self, token_ids: tuple[str, ...]) -> list[_Token]:
        return [self.tokens[token_id] for token_id in token_ids if token_id in self.tokens]

    def get_token_parents_for_tokens(self, token_ids: tuple[str, ...]) -> list[_Parent]:
        return [_Parent(token_id, f"t{int(token_id[1:]) - 1}", int(token_id[1:]) % 2) for token_id in token_ids if token_id != "t0"]

    def get_rows_by_ids(self, row_ids: tuple[str, ...]) -> list[_Row]:
        return [self.rows[row_id] for row_id in row_ids if row_id in self.rows]


@given(st.integers(min_value=1, max_value=40))
def test_reversed_arrival_converges_on_membership_and_effect(size: int) -> None:
    source = _Source(size)
    candidates = tuple(SinkEffectMemberCandidate(token_id=f"t{i}", row={"index": i}) for i in range(size))
    first_members = resolve_sink_effect_members(source, candidates)
    second_members = resolve_sink_effect_members(source, reversed(candidates))
    assert first_members == second_members
    kwargs = {
        "run_id": "run-1",
        "sink_node_id": "sink-1",
        "role": SinkEffectRole.PRIMARY,
        "sink_config": {"format": "json"},
        "target_config": {"path": "safe/out.json"},
    }
    assert compute_pipeline_effect_identity(members=first_members, **kwargs) == compute_pipeline_effect_identity(
        members=second_members, **kwargs
    )
