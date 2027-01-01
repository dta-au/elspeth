"""Prompt-shield coverage for model image inputs."""

from __future__ import annotations

from dataclasses import replace

import pytest
from tests.unit.web.plugin_policy.test_coverage import _model, _node, _shield, _state

from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.web.composer.state import NodeSpec
from elspeth.web.interpretation_state import PROMPT_SHIELD_USER_TERM, prompt_shield_recommendation_warning_groups
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.validation import _control_coverage_finding


def _with_image_inputs(value: object, *, prompt_fields: tuple[str, ...] = ("text",)) -> NodeSpec:
    node = _model(input_fields=prompt_fields)
    return replace(node, options={**node.options, "image_inputs": value})


def _all_fields_shield() -> NodeSpec:
    shield = _shield("shield", "model_in", "shielded", fields=("text",))
    return replace(shield, options={**shield.options, "fields": "all"})


@pytest.mark.parametrize("fields", [("text",), ("page",), "all"])
def test_images_are_not_covered_by_a_text_prompt_shield(fields: tuple[str, ...] | str) -> None:
    shield = _shield("shield", "model_in", "shielded", fields=("text",))
    shield = replace(shield, options={**shield.options, "fields": fields})
    model = replace(_with_image_inputs([{"field": "page", "format": "png"}]), input="shielded")

    [finding] = control_coverage_findings(_state(shield, model), PluginCapability.PROMPT_SHIELD)

    assert (finding.component_id, finding.reason) == ("judge", "input_media_unsupported")


@pytest.mark.parametrize("image_inputs", [pytest.param(None, id="null"), pytest.param([], id="empty")])
def test_null_or_empty_image_inputs_do_not_change_text_coverage(image_inputs: object) -> None:
    model = replace(_with_image_inputs(image_inputs), input="shielded")

    assert control_coverage_findings(_state(_all_fields_shield(), model), PluginCapability.PROMPT_SHIELD) == ()


def test_absent_image_inputs_do_not_change_text_coverage() -> None:
    model = replace(_model(input_fields=("text",)), input="shielded")

    assert control_coverage_findings(_state(_all_fields_shield(), model), PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    "image_inputs",
    [
        pytest.param("page", id="not_a_list"),
        pytest.param({}, id="empty_mapping"),
        pytest.param([None], id="entry_not_a_mapping"),
        pytest.param([{"field": 7, "format": "png"}], id="field_not_text"),
        pytest.param([{"field": "page"}], id="format_missing"),
    ],
)
def test_malformed_image_inputs_never_raise_or_count_as_covered(image_inputs: object) -> None:
    model = replace(_with_image_inputs(image_inputs), input="shielded")

    [finding] = control_coverage_findings(_state(_all_fields_shield(), model), PluginCapability.PROMPT_SHIELD)

    assert (finding.component_id, finding.reason) == ("judge", "input_media_unsupported")


def test_recommended_shield_warns_that_images_are_not_checked() -> None:
    model = replace(_with_image_inputs([{"field": "page", "format": "png"}]), input="shielded")

    ((component, message),) = prompt_shield_recommendation_warning_groups(_state(_all_fields_shield(), model))

    assert (component, message) == (
        "node:judge",
        "LLM node 'judge' has incomplete prompt-injection shield coverage — a shield cannot read the image, "
        "so whoever supplies the image could steer the model, but you can go on.",
    )


def test_partial_shield_warning_also_names_unchecked_images() -> None:
    shield = _shield("shield", "model_in", "shielded", fields=("text",))
    model = replace(
        _with_image_inputs([{"field": "page", "format": "png"}], prompt_fields=("text", "other")),
        input="shielded",
    )

    ((component, message),) = prompt_shield_recommendation_warning_groups(_state(shield, model))

    assert (component, message) == (
        "node:judge",
        "LLM node 'judge' has incomplete prompt-injection shield coverage — a shield cannot read the image, "
        "so whoever supplies the text or image could steer the model, but you can go on.",
    )


def test_existing_recommendation_card_does_not_gain_a_second_warning() -> None:
    model = _with_image_inputs([{"field": "page", "format": "png"}])
    requirement = {
        "id": "prompt-shield:judge",
        "kind": "pipeline_decision",
        "user_term": PROMPT_SHIELD_USER_TERM,
        "status": "pending",
        "draft": "Whoever supplies the image could steer the answer.",
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }
    model = replace(model, options={**model.options, "interpretation_requirements": [requirement]})

    assert prompt_shield_recommendation_warning_groups(_state(model)) == ()


def test_refusal_names_the_step_and_one_catalogue_neutral_repair() -> None:
    model = replace(_with_image_inputs([{"field": "page", "format": "png"}]), input="shielded")
    [finding] = control_coverage_findings(_state(_all_fields_shield(), model), PluginCapability.PROMPT_SHIELD)

    shown = _control_coverage_finding(finding)

    assert shown.message == (
        'The step "judge" sends images to the model, and no prompt shield can read images. '
        "Read the text out of the document first, check it with the prompt shield, then give the text to the model."
    )
    assert all(name not in shown.message for name in ("aws_textract", "azure_document"))


@pytest.mark.parametrize(
    ("reader_plugin", "text_output_option"),
    [
        pytest.param("azure_document_intelligence", "content_field", id="azure"),
        pytest.param("aws_textract_inline_analysis", "text_field", id="aws"),
    ],
)
def test_following_the_document_text_advice_is_accepted(reader_plugin: str, text_output_option: str) -> None:
    reader = _node(
        "read_document",
        reader_plugin,
        "model_in",
        "document_text_ready",
        options={text_output_option: "text"},
    )
    shield = _shield("shield", "document_text_ready", "shielded", fields=("text",))
    model = replace(_model(input_fields=("text",)), input="shielded")

    assert control_coverage_findings(_state(reader, shield, model), PluginCapability.PROMPT_SHIELD) == ()
