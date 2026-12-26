"""Independent meaning checks for the expression reference returned by direct dispatch."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from elspeth.contracts.routing import RouteDestination
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.token_usage import TokenUsage
from elspeth.contracts.types import NodeID
from elspeth.core.config import GateSettings
from elspeth.core.expression_parser import ExpressionEvaluationError, ExpressionParser, ExpressionSecurityError
from elspeth.engine.executors import GateExecutor
from elspeth.plugins.transforms.llm.provider import FinishReason, LLMQueryResult
from elspeth.plugins.transforms.value_transform import ValueTransform, ValueTransformConfig
from elspeth.testing import make_contract, make_pipeline_row
from elspeth.web.composer.planner_authoring_aids import planner_expression_grammar
from elspeth.web.composer.tools import get_expression_grammar, get_tool_definitions
from tests.fixtures.executors import _make_factory, _make_span_factory, _make_token
from tests.fixtures.factories import make_context, make_source_context
from tests.unit.engine.conftest import make_test_step_resolver
from tests.unit.plugins.llm.test_transform import _make_config, _make_ctx, _make_row, _make_transform_with_mock_provider
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool


@pytest.fixture(scope="module")
def grammar() -> str:
    result = execute_tool("get_expression_grammar", {}, _empty_state(), _mock_catalog())
    assert result.success
    data = result.to_dict()["data"]
    assert data == {"grammar": get_expression_grammar()}
    text = data["grammar"]
    assert type(text) is str and text
    return text


def _covered(grammar: str) -> str:
    (covered,) = (line.removeprefix("Applies to ") for line in grammar.splitlines() if line.startswith("Applies to "))
    return covered.removesuffix(".")


def test_the_description_names_every_use_that_the_reference_covers(grammar: str) -> None:
    (description,) = (tool["description"] for tool in get_tool_definitions() if tool["name"] == "get_expression_grammar")
    assert description.startswith(f"Get the expression syntax reference for {_covered(grammar)}. ")


def test_the_built_in_copy_names_every_use_that_the_reference_covers(grammar: str) -> None:
    guidance = planner_expression_grammar()["guidance"]
    assert guidance.startswith(f"This is the expression syntax reference for {_covered(grammar)}, verbatim ")


_CATEGORY = "row['category'] in ('A', 'B', 'C')"
_EXAMPLES = {
    "row['confidence'] >= 0.85": ({"confidence": 0.85}, {"confidence": 0.849}),
    "row['status'] == 'approved'": ({"status": "approved"}, {"status": "Approved"}),
    _CATEGORY: ({"category": "B"}, {"category": "D"}),
    "row.get('optional_field') is not None": ({"optional_field": False}, {}),
    "row['score'] > 0.5 and row['status'] != 'rejected'": ({"score": 0.6, "status": "ok"}, {"score": 0.6, "status": "rejected"}),
    "len(row['name']) > 0": ({"name": "A"}, {"name": ""}),
}
_FORBIDDEN = ("row.get('field', default)", "int(row['x'])", "row['x'] is row['y']")
_FAMILIES = {
    "Imports": "__import__('math')",
    "lambdas": "lambda: True",
    "comprehensions": "[1 for item in [1]]",
    "attribute access (except row.get)": "row.field",
}


def _check_examples(text: str) -> None:
    _, teaching = text.split("\nExamples:\n")
    examples, forbidden = teaching.split("\nForbidden:\n")
    expressions = tuple(line.strip() for line in examples.strip().splitlines())
    assert expressions == tuple(_EXAMPLES)
    for expression in expressions:
        positive, negative = _EXAMPLES[expression]
        parser = ExpressionParser(expression)
        assert parser.evaluate(positive) is True, expression
        assert parser.evaluate(negative) is False, expression

    *explicit, families = forbidden.strip().splitlines()
    prohibited = tuple(line.strip().split("  ", 1)[0] for line in explicit)
    assert prohibited == _FORBIDDEN
    assert families.strip().split(", ") == list(_FAMILIES)
    for expression in (*prohibited, *_FAMILIES.values()):
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser(expression)


def test_examples_and_forbidden_constructs_match_the_language(grammar: str) -> None:
    _check_examples(grammar)
    # Both alterations still leave readable text and valid expressions.
    for before, after in ((">= 0.85", "> 0.85"), ("int(row['x'])", "abs(row['x'])")):
        with pytest.raises(AssertionError):
            _check_examples(grammar.replace(before, after))


def test_missing_fields_methods_and_conversions(grammar: str) -> None:
    assert "row['field_name']" in grammar and "row.get('field_name')" in grammar
    assert "NO default argument allowed" in grammar
    assert "Type coercion functions (int, str, float, bool) are NOT available." in grammar
    assert "row['x'].lower(), .startswith(), .split() and slices are rejected" in grammar
    with pytest.raises(ExpressionEvaluationError) as missing:
        ExpressionParser("row['field_name']").evaluate({})
    assert missing.value.kind == "missing_key"
    assert ExpressionParser("row.get('field_name')").evaluate({}) is None
    assert ExpressionParser("row.get('field_name')").evaluate({"field_name": 0}) == 0
    for expression in (
        "row.get('field', 0)",
        "row['x'] is not row['y']",
        "row['x'].lower()",
        "row['x'].startswith('x')",
        "row['x'].split()",
        "row['x'][:1]",
        "str(1)",
        "float(1)",
        "bool(1)",
    ):
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser(expression)


def test_operators_and_literal_values(grammar: str) -> None:
    # test_tools_discovery checks the full token inventory against the operator maps.
    assert "x if condition else y" in grammar
    assert "[..] lists, (..) tuples, {..} sets, {'k': v} dicts" in grammar
    assert ExpressionParser("1 < 2 and 3 > 2 and 2 <= 2 and 3 >= 3 and 1 != 2 and 3 == 3").evaluate({}) is True
    assert ExpressionParser("row.get('x') is None or not row['x']").evaluate({}) is True
    assert ExpressionParser("2 in {1, 2} and 3 not in [1, 2]").evaluate({}) is True
    assert ExpressionParser("(-3 + 5) * 4 - 1").evaluate({}) == 7
    assert ExpressionParser("(7 / 2, 7 // 2, 7 % 2)").evaluate({}) == (3.5, 3, 1)
    assert ExpressionParser("{'k': [True, False, None]} if row['ok'] else {}").evaluate({"ok": True}) == {"k": [True, False, None]}
    with pytest.raises(ExpressionEvaluationError):
        ExpressionParser("row['amount'] + 1").evaluate({"amount": "2"})


# Each entry pairs the printed label with a valid call, its value and a wrong type.
# Empty parentheses in the first six labels denote names. No zero-argument call is legal.
_FUNCTIONS = (
    ("len()", ("'ab'",), 2, "1"),
    ("abs()", ("-3",), 3, "'3'"),
    ("lower()", ("'Ab'",), "ab", "1"),
    ("upper()", ("'Ab'",), "AB", "1"),
    ("strip()", ("'zabz'", "'z'"), "ab", "1"),
    ("casefold()", ("'Straße'",), "strasse", "1"),
    ("starts_with(value, prefix)", ("'Ab'", "'A'"), True, "1"),
    ("word_count(value)", ("'  a,b  c '",), 2, "1"),
    ("decimal_within(left, right, tolerance)", ("2.35", "2.30", "0.05"), True, "'2.35'"),
)


def test_documented_builtin_signatures_and_types(grammar: str) -> None:
    _, definitions = grammar.split("Built-in functions (only these are allowed):\n")
    entries, _ = definitions.split("\n\n", 1)
    assert [line.strip().split("  ", 1)[0] for line in entries.splitlines()] == [case[0] for case in _FUNCTIONS]
    for signature, args, expected, wrong in _FUNCTIONS:
        name = signature.split("(")[0]
        value = ExpressionParser(f"{name}({', '.join(args)})").evaluate({})
        assert type(value) is type(expected) and value == expected, signature
        short = () if name == "strip" else args[:-1]
        for invalid in (short, (*args, "1")):
            with pytest.raises(ExpressionSecurityError):
                ExpressionParser(f"{name}({', '.join(invalid)})")
        with pytest.raises(ExpressionEvaluationError):
            ExpressionParser(f"{name}({', '.join((wrong, *args[1:]))})").evaluate({})
    assert ExpressionParser("strip(' a ')").evaluate({}) == "a"
    assert ExpressionParser("starts_with('Ab', 'a')").evaluate({}) is False
    assert ExpressionParser("decimal_within(2.351, 2.30, 0.05)").evaluate({}) is False


def test_consumed_set_is_legal_but_not_a_stored_transform_result(grammar: str) -> None:
    assert "A stored value_transform result cannot be a set: use a list." in grammar
    schema = SchemaConfig.from_dict({"mode": "observed"})
    with pytest.raises(ValidationError, match="can produce a set"):
        ValueTransformConfig(operations=[{"target": "out", "expression": "{1, 2}"}], schema_config=schema)
    transform = ValueTransform(
        {"schema": {"mode": "observed"}, "operations": [{"target": "out", "expression": "[len({1, 2}), row['n'] in {1, 2}]"}]}
    )
    result = transform.process(make_pipeline_row({"n": 2}), make_source_context())
    assert result.status == "success" and result.row is not None
    assert result.row.to_dict()["out"] == [2, True]


@pytest.mark.parametrize(("category", "allowed"), [("B", True), ("D", False)])
def test_same_taught_predicate_routes_stores_and_checks_generated_output(grammar: str, category: str, allowed: bool) -> None:
    assert "Applies to gate conditions, value_transform expressions and LLM result_checks." in grammar
    assert f"  {_CATEGORY}" in grammar.split("\nExamples:\n")[1].splitlines()
    row = {"category": category}
    gate = NodeID("cg_1")
    routes = {"true": "accepted", "false": "rejected"}
    executor = GateExecutor(
        _make_factory().execution,
        _make_span_factory(),
        make_test_step_resolver(),
        edge_map={(gate, label): f"edge_{label}" for label in routes},
        route_resolution_map={(gate, label): RouteDestination.processing_node(NodeID(dest)) for label, dest in routes.items()},
    )
    config = GateSettings(name="g", input="rows", condition=_CATEGORY, routes=routes, on_error="discard")
    outcome = executor.execute_config_gate(config, "cg_1", _make_token(row, make_contract(row)), make_context(), attempt_offset=0)
    assert outcome.next_node_id == NodeID("accepted" if allowed else "rejected")

    transform = ValueTransform({"schema": {"mode": "observed"}, "operations": [{"target": "match", "expression": _CATEGORY}]})
    result = transform.process(make_pipeline_row(row), make_source_context())
    assert result.status == "success" and result.row is not None and result.row["match"] is allowed

    llm, provider = _make_transform_with_mock_provider(
        _make_config(
            output_fields=[{"suffix": "category", "type": "string"}],
            result_checks=[{"name": "category_allowed", "expression": _CATEGORY}],
        )
    )
    provider.execute_query.return_value = LLMQueryResult(
        content=json.dumps(row), usage=TokenUsage.known(1, 1), model="approved-model", finish_reason=FinishReason.STOP
    )
    checked = llm._process_row(_make_row(), _make_ctx())
    provider.execute_query.assert_called_once()
    if allowed:
        assert checked.status == "success" and checked.row["category"] == category
    else:
        assert checked.status == "error" and checked.row is None
        assert checked.reason == {"reason": "validation_failed", "operation": "category_allowed", "error_type": "result_check_false"}
