"""The stream graph that a caller hands to the judging of reviews holds the sources of its own draft."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from elspeth.web import interpretation_state
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, open_unfit_reviews, reconcile_authoritative_reviews
from elspeth.web.plugin_policy.coverage import OutputStreamGraph, build_output_stream_graph
from tests.unit.web.composer.test_decision_rows_stay_owed import _decided, _unshielded


@pytest.fixture
def judged(monkeypatch: pytest.MonkeyPatch) -> list[tuple[CompositionState, OutputStreamGraph]]:
    """Each draft that was judged with a graph made beforehand, and that graph."""
    seen: list[tuple[CompositionState, OutputStreamGraph]] = []
    original = interpretation_state._node_review_artifact

    def record(node: Any, state: CompositionState, *, graph: OutputStreamGraph | None = None, **rest: Any) -> str:
        if graph is not None:
            seen.append((state, graph))
        return original(node, state, graph=graph, **rest)

    monkeypatch.setattr(interpretation_state, "_node_review_artifact", record)
    return seen


def _unfit() -> CompositionState:
    """An accepted shield decision about another way into the step."""
    accepted = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    return accepted.with_node(replace(next(node for node in accepted.nodes if node.id == "model"), input="passed"))


def _source_names(seen: list[tuple[CompositionState, OutputStreamGraph]]) -> set[str]:
    for state, graph in seen:
        assert graph.sources_by_stream == build_output_stream_graph(state.nodes, state.sources).sources_by_stream
    return {name for _state, graph in seen for names in graph.sources_by_stream.values() for name in names}


def test_a_draft_that_is_opened_is_judged_with_its_sources(judged: list[tuple[CompositionState, OutputStreamGraph]]) -> None:
    state = _unfit()

    open_unfit_reviews(state)

    assert _source_names(judged) == set(state.sources) != set()


def test_a_write_judges_each_draft_with_its_own_sources(judged: list[tuple[CompositionState, OutputStreamGraph]]) -> None:
    before = _unfit()
    [(name, source)] = before.sources.items()
    after = replace(before, sources={"renamed": source}, version=before.version + 1)

    reconcile_authoritative_reviews(before, after, turn_start=before)

    assert _source_names(judged) == {name, "renamed"}
