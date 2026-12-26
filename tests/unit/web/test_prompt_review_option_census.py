"""Every option of an LLM step has a decided place: in the prompt review or not.

The option names come from the step's own config classes, so a new option
fails here until it is put into one of the groups below.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from elspeth.contracts.hashing import stable_hash
from elspeth.core.llm_provider_validation import LLM_PROVIDER_NAMES
from elspeth.plugins.transforms.llm.multi_query import QueryDefinition
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.web.interpretation_state import prompt_review_anchor_hash_from_options

SINGLE: dict[str, Any] = {"prompt_template": "Rate {{ row | tojson }}."}
ANSWER_FIELD: dict[str, Any] = {"suffix": "score", "type": "integer"}
QUERY: dict[str, Any] = {
    "name": "tone",
    "template": "Rate {{ row.text }}.",
    "input_fields": {"text": "body"},
    "output_fields": [ANSWER_FIELD],
}
SEVERAL: dict[str, Any] = {"queries": [QUERY]}

# What the prompt review covers, with a value that differs from the step it is put into.
COVERED: dict[str, tuple[dict[str, Any], object]] = {
    "prompt_template": (SINGLE, "Judge {{ row | tojson }}."),
    "system_prompt": (SINGLE, "Be brief."),
    "lookup": (SINGLE, {"rates": "low"}),
    "image_inputs": (SINGLE, [{"field": "photo", "format": "png"}]),
    "required_input_fields": (SINGLE, ["body"]),
    "queries": (SINGLE, [QUERY]),
    "output_fields": (SINGLE, [ANSWER_FIELD]),
    "response_format": ({**SINGLE, "output_fields": [ANSWER_FIELD]}, "structured"),
    "query_input_mode": (SEVERAL, "ordered"),
}
COVERED_PER_QUERY: dict[str, object] = {
    "name": "style",
    "template": "Judge {{ row.text }}.",
    "input_fields": {"text": "title"},
    "output_fields": [{"suffix": "mark", "type": "number"}],
    "response_format": "structured",
}

# The model has its own review.
MODEL = {"model"}
# How the call is made.
CALL = {
    "provider",
    "temperature",
    "max_tokens",
    "deployment_name",
    "endpoint",
    "base_url",
    "api_version",
    "region_name",
    "contract_major",
    "required_capabilities",
    "timeout_seconds",
    "api_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "pool_size",
    "min_dispatch_delay_ms",
    "max_dispatch_delay_ms",
    "backoff_multiplier",
    "recovery_step_ms",
    "max_capacity_retry_seconds",
}
# Whether a row is sent at all.
ADMISSION = {"input_checks", "allow_blank_input_fields", "max_image_bytes", "max_images_per_call"}
# What happens to the answer, and what is recorded about the step.
AFTERWARDS = {
    "schema",
    "response_field",
    "result_checks",
    "pricing_model",
    "tracing",
    "prompt_template_source",
    "lookup_source",
    "system_prompt_source",
    "approved_prompt_artifact_hash",
}
NOT_COVERED = (MODEL, CALL, ADMISSION, AFTERWARDS)
# What happens to the answer of one query. The step itself has no such option.
QUERY_ONLY = {"structured_output_prefix"}


def _option_names(model: type[BaseModel]) -> set[str]:
    return {field.alias or name for name, field in model.model_fields.items()}


def _step_options() -> set[str]:
    return set().union(*(_option_names(LLMTransform.get_config_model({"provider": name})) for name in LLM_PROVIDER_NAMES))


def _anchor(options: dict[str, Any]) -> str:
    return prompt_review_anchor_hash_from_options(options) or stable_hash(options["prompt_template"])


def test_every_option_of_the_step_is_in_exactly_one_group() -> None:
    groups = (set(COVERED), *NOT_COVERED)
    assert sum(len(group) for group in groups) == len(set().union(*groups))
    assert _step_options() == set().union(*groups)


def test_every_option_of_a_query_is_in_a_group() -> None:
    not_covered = set().union(*NOT_COVERED, QUERY_ONLY)
    names = _option_names(QueryDefinition)
    assert QUERY_ONLY.isdisjoint(_step_options())
    assert set(COVERED_PER_QUERY) <= names
    assert names - set(COVERED_PER_QUERY) <= not_covered


@pytest.mark.parametrize("name", sorted(COVERED))
def test_a_covered_option_changes_the_review_anchor(name: str) -> None:
    step, value = COVERED[name]
    assert _anchor({**step, name: value}) != _anchor(step)


@pytest.mark.parametrize("name", sorted(COVERED_PER_QUERY))
def test_a_covered_option_of_a_query_changes_the_review_anchor(name: str) -> None:
    changed = {"queries": [{**QUERY, name: COVERED_PER_QUERY[name]}]}
    assert _anchor(changed) != _anchor(SEVERAL)


@pytest.mark.parametrize("name", sorted(set().union(*NOT_COVERED)))
def test_an_option_outside_the_review_leaves_the_anchor_as_it_is(name: str) -> None:
    for step in (SINGLE, SEVERAL):
        assert _anchor({**step, name: "changed"}) == _anchor(step)


@pytest.mark.parametrize("name", sorted(_option_names(QueryDefinition) - set(COVERED_PER_QUERY)))
def test_an_option_of_a_query_outside_the_review_leaves_the_anchor_as_it_is(name: str) -> None:
    assert _anchor({"queries": [{**QUERY, name: "changed"}]}) == _anchor(SEVERAL)
