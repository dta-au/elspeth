"""What the expression reference has to mean. The truth of its text is checked against the expression language."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from types import MappingProxyType
from typing import Any

from elspeth.web.composer.tool_dictionary.records import ProofCell, RequirementKind, Scenario
from elspeth.web.composer.tools import get_expression_grammar
from tests.unit.web.composer.tool_dictionary.claim_rules import LEFT_OUT, ClaimRule, Facet, Ground, decided, never_filled, result_rule
from tests.unit.web.composer.tool_dictionary.evidence import Run, Step
from tests.unit.web.composer.tool_dictionary.test_grammar_meaning import (
    test_documented_builtin_signatures_and_types as check_functions,
)
from tests.unit.web.composer.tool_dictionary.test_grammar_meaning import (
    test_examples_and_forbidden_constructs_match_the_language as check_examples,
)
from tests.unit.web.composer.tool_dictionary.test_grammar_meaning import (
    test_missing_fields_methods_and_conversions as check_fields,
)
from tests.unit.web.composer.tool_dictionary.test_grammar_meaning import (
    test_operators_and_literal_values as check_operators,
)


@cache
def _true_of_the_language(text: str) -> bool:
    """The checks that need only the language. What the text says of transforms and gates has its own tests beside them."""
    for check in (check_examples, check_fields, check_operators, check_functions):
        check(text)
    return True


def _own_value(run: Run, step: Step, path: tuple[str, ...], value: Any) -> None:
    assert path[0] == "data", f"a read fills {path[0]}"
    text = value["grammar"] if path == ("data",) else value
    if path == ("data",):
        assert set(value) == {"grammar"}
    assert text == get_expression_grammar() and _true_of_the_language(text)


def _nothing_but_the_reference(run: Run, step: Step) -> Mapping[str, Any]:
    """The reference says nothing about the draft but which version it is."""
    return {
        "version": step.before["version"],
        "affected_nodes": [],
        "applied_component": LEFT_OUT,
        "post_call_hints": LEFT_OUT,
        "validation_delta": LEFT_OUT,
    }


def reference_is_taught(run: Run, cell: ProofCell, ground: Ground) -> Facet | None:
    """The reference itself, and the description that promises it. A strict description also shows the exact call."""
    if cell.scenario is not Scenario.TEACHING:
        return None
    (span,) = cell.subject
    shown = None
    for step in run.steps:
        if not step.succeeded:
            continue
        text = step.product("result")["data"]["grammar"]
        assert _true_of_the_language(text)
        if span != text:
            assert "The result carries the full reference text under `grammar`." in span and text == get_expression_grammar()
            assert not run.strict or f"Call it with {json.dumps(step.received)} exactly." in span
        shown = Facet.SHOWN
    return shown


GRAMMAR_RULES: Mapping[str, ClaimRule] = MappingProxyType(
    {
        "reference_returned": ClaimRule(RequirementKind.RESULT, result_rule(_own_value)),
        "read_decides_nothing": ClaimRule(RequirementKind.RESULT, decided(_nothing_but_the_reference)),
        "read_fills_no_change_keys": ClaimRule(
            RequirementKind.RESULT,
            never_filled("affected_nodes", "applied_component", "post_call_hints", "runtime_preflight", "validation_delta"),
        ),
        "reference_is_taught": ClaimRule(RequirementKind.TEACHING, reference_is_taught),
    }
)
