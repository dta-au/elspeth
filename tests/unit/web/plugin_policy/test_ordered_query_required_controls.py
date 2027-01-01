from __future__ import annotations

from dataclasses import replace

import pytest
from tests.unit.web.plugin_policy.test_coverage import _model, _safety, _shield, _state

from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.plugins.transforms.llm import query_input_fields
from elspeth.web.composer.required_controls import GAP_REASON_RANK, site_gap_worsened
from elspeth.web.plugin_policy.coverage import control_coverage_findings

_REASON = "inter_query_control_required"
_CAPABILITIES = (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY)


def _ordered_state(dependency: str, *, ordered: bool = True):
    queries = [
        {
            "name": "draft",
            "input_fields": {"text": "text"},
            "template": "Draft {{ row.text }}.",
            "response_format": "structured",
            "output_fields": [{"suffix": "score", "type": "integer"}],
        },
        {
            "name": "polish",
            "input_fields": {"value": dependency, "text": "text"},
            "template": "Polish {{ row.value }} using {{ row.text }}.",
        },
    ]
    model = _model(input_fields=("text",), queries=queries, on_success="safety_in")
    model = replace(
        model,
        options={
            **model.options,
            "query_input_mode": "ordered" if ordered else "upstream",
            "pool_size": 1,
        },
    )
    state = _state(
        _shield("shield", "raw", "model_in", fields=("text",)),
        model,
        _safety(
            "safety",
            "safety_in",
            "main",
            fields=("draft_llm_response", "polish_llm_response"),
        ),
        source_target="raw",
    )
    return model, state


def _reasons(state) -> dict[PluginCapability, tuple[tuple[str, str], ...]]:
    return {
        capability: tuple((finding.component_id, finding.reason) for finding in control_coverage_findings(state, capability))
        for capability in _CAPABILITIES
    }


def test_raw_answer_dependency_requires_inter_query_control() -> None:
    model, state = _ordered_state("draft_llm_response")

    # The earlier answer is generated inside the step, not a row field that the
    # preceding shield could inspect. Keep that existing contract unchanged.
    assert query_input_fields(model.options).external == frozenset({"text"})
    assert _reasons(state) == {
        PluginCapability.PROMPT_SHIELD: (("judge", _REASON),),
        PluginCapability.CONTENT_SAFETY: (("judge", _REASON),),
    }


@pytest.mark.parametrize(
    ("dependency", "needs_boundary"),
    [
        ("draft_score", True),
        ("draft_llm_response_usage", False),
        ("draft_llm_response_model", False),
    ],
)
def test_answer_fields_exclude_operational_metadata(dependency: str, needs_boundary: bool) -> None:
    _model_step, state = _ordered_state(dependency)
    expected = (("judge", _REASON),) if needs_boundary else ()
    assert _reasons(state) == dict.fromkeys(_CAPABILITIES, expected)


@pytest.mark.parametrize("ordered", [False, True])
def test_independent_queries_remain_allowed(ordered: bool) -> None:
    _model_step, state = _ordered_state("text", ordered=ordered)
    assert _reasons(state) == dict.fromkeys(_CAPABILITIES, ())


@pytest.mark.parametrize(
    ("mode", "form"),
    [("upstream", "list"), ("upstream", "mapping"), ("ordered", "list")],
)
@pytest.mark.parametrize("fields", [("text",), "all"], ids=("named-fields", "all-fields"))
def test_file_backed_independent_query_keeps_its_typed_field_contract(
    mode: str,
    form: str,
    fields: tuple[str, ...] | str,
) -> None:
    model, _state_without_file = _ordered_state("text", ordered=mode == "ordered")
    queries = [dict(query) for query in model.options["queries"]]
    queries[0]["template"] = {
        "blob_ref": "52dddfbd-221f-4467-b393-03a9e5e87131",
        "mode": "inline_content",
        "sha256": "a" * 64,
    }
    authored: object = queries
    if form == "mapping":
        authored = {query.pop("name"): query for query in queries}
    model = replace(model, options={**model.options, "queries": authored, "query_input_mode": mode})
    safety_fields = ("draft_llm_response", "polish_llm_response") if fields != "all" else "all"
    state = _state(
        _shield("shield", "raw", "model_in", fields=fields),
        model,
        _safety("safety", "safety_in", "main", fields=safety_fields),
        source_target="raw",
    )

    assert query_input_fields(model.options).external == frozenset({"text"})
    assert _reasons(state) == dict.fromkeys(_CAPABILITIES, ())


def test_unreadable_upstream_query_shape_never_claims_an_inter_query_dependency() -> None:
    model, state = _ordered_state("text", ordered=False)
    malformed = replace(model, options={**model.options, "queries": [{"name": "draft", "input_fields": 7}]})
    state = replace(state, nodes=(state.nodes[0], malformed, state.nodes[2]))

    assert query_input_fields(malformed.options) is None
    assert all(reason != _REASON for findings in _reasons(state).values() for _component, reason in findings)


@pytest.mark.parametrize(
    "change", ({"pool_size": "1"}, {"response_field": 3}, {"queries": None}), ids=("number as text", "field", "queries")
)
def test_options_that_leave_it_open_need_the_boundary_too(change: dict[str, object]) -> None:
    model, _state_with_named_fields = _ordered_state("draft_llm_response")
    state = _state(
        _shield("shield", "raw", "model_in", fields="all"),
        replace(model, options={**model.options, **change}),
        _safety("safety", "safety_in", "main", fields="all"),
        source_target="raw",
    )
    assert all(("judge", _REASON) in reasons for reasons in _reasons(state).values())


def test_inter_query_reason_is_ranked_and_an_unchanged_gap_is_not_worse() -> None:
    assert GAP_REASON_RANK[_REASON] == 3
    assert not site_gap_worsened((_REASON,), (_REASON,))


def test_existing_rank_comparison_control() -> None:
    assert not site_gap_worsened(("input_not_dominated",), ("input_not_dominated",))
