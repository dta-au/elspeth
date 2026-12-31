"""Exact bounded JSON admission preserves authored objects and review authority."""

from copy import deepcopy

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.bounded_json import (
    JSON_MAX_DEPTH,
    JSON_MAX_ITEMS,
    JSON_MAX_TOTAL_TEXT_CHARS,
    JsonBoundaryError,
    bounded_json_loads,
)
from elspeth.web.composer.tool_batch import (
    _parse_review_json_object,
    _preserve_candidate_review_requirements,
    _ValidatedReviewComponent,
)
from elspeth.web.composer.tools import build_set_pipeline_candidate
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
)
from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _trained_context
from tests.unit.web.composer.test_set_pipeline_review_finalization import _pending_arguments
from tests.unit.web.composer.test_set_pipeline_review_finalization import prohibit_provider_or_network as prohibit_provider_or_network


def test_review_json_admission_keeps_exact_authored_objects():
    options = {"nested": [None, True, 1, 0.25, "authored"]}
    authored = {"id": "authored_node", "options": options, "other": {"provider": "authored"}}
    assert _parse_review_json_object(authored) is authored
    component = _ValidatedReviewComponent.parse(authored)
    assert component.authored is authored
    assert component.options is options
    assert component.authored["other"] is authored["other"]


@pytest.mark.parametrize("value", [{"bad": float("nan")}, {"bad": (1, 2)}, {1: "bad"}, {"bad": object()}])
def test_review_json_admission_rejects_non_json_instead_of_casting(value):
    with pytest.raises((ValueError, JsonBoundaryError)):
        _parse_review_json_object(value)


def test_review_json_admission_rejects_non_object_root():
    with pytest.raises(AuditIntegrityError, match="exact JSON objects"):
        _parse_review_json_object([])


def test_review_json_admission_bounds_recursive_container():
    value = {}
    value["cycle"] = value
    with pytest.raises(JsonBoundaryError):
        _parse_review_json_object(value)


def test_owned_component_refuses_non_object_options():
    with pytest.raises(AuditIntegrityError, match="exact JSON objects"):
        _ValidatedReviewComponent.parse({"id": "authored_node", "options": []})


@pytest.mark.parametrize("container", ["source", "sources"])
def test_review_copy_changes_only_canonical_root_and_preserves_authored_references(tmp_path, container):
    arguments = _pending_arguments(tmp_path, container)
    before = deepcopy(arguments)
    candidate = build_set_pipeline_candidate(arguments, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable is True, candidate.result.to_dict()
    canonical = _preserve_candidate_review_requirements(arguments, candidate.result.updated_state)
    assert arguments == before
    assert canonical["edges"] is arguments["edges"]
    assert canonical["outputs"] is arguments["outputs"]
    for original, copied in zip(arguments["nodes"], canonical["nodes"], strict=True):
        assert set(copied) == set(original)
        for key in original:
            if key != "options":
                assert copied[key] is original[key]
        assert set(copied["options"]) == set(original["options"])
        for key in original["options"]:
            if key != INTERPRETATION_REQUIREMENTS_KEY:
                assert copied["options"][key] is original["options"][key]


class _ForeignString(str):
    pass


@pytest.mark.parametrize("value", [_ForeignString("foreign"), _ForeignString("required_control_auto_wired")])
def test_review_boundary_refuses_foreign_string_types(value):
    with pytest.raises(ValueError, match="strict finite JSON"):
        _parse_review_json_object({"user_term": value})


def test_review_boundary_keeps_exact_string_keys():
    with pytest.raises(JsonBoundaryError, match="non-string object key"):
        _parse_review_json_object({_ForeignString("key"): "value"})


@pytest.mark.parametrize("value", [_ForeignString("foreign"), _ForeignString("required_control_auto_wired")])
def test_raw_decoder_keeps_strict_finite_json_even_with_object_hook(value):
    with pytest.raises(ValueError, match="strict finite JSON"):
        bounded_json_loads("{}", label="raw provider", object_pairs_hook=lambda _pairs: {"user_term": value})


def test_review_boundary_keeps_cycle_depth_item_and_text_budgets():
    cyclic = {}
    cyclic["cycle"] = cyclic
    with pytest.raises(JsonBoundaryError, match="depth limit"):
        _parse_review_json_object(cyclic)
    nested = {}
    for _depth in range(JSON_MAX_DEPTH + 1):
        nested = {"child": nested}
    with pytest.raises(JsonBoundaryError, match="depth limit"):
        _parse_review_json_object(nested)
    with pytest.raises(JsonBoundaryError, match="item JSON limit"):
        _parse_review_json_object({"items": [0] * JSON_MAX_ITEMS})
    with pytest.raises(JsonBoundaryError, match="aggregate JSON text limit"):
        _parse_review_json_object({"text": "a" * (JSON_MAX_TOTAL_TEXT_CHARS + 1)})
    with pytest.raises(JsonBoundaryError, match="aggregate JSON UTF-8 byte limit"):
        _parse_review_json_object({"text": "é" * (JSON_MAX_TOTAL_TEXT_CHARS // 2 + 1)})
