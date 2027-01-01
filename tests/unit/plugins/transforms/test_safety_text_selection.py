"""Safety controls judge text without charging a row for fields that hold none."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

from elspeth.core.dag.models import GraphValidationError
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.aws.bedrock_content_safety import AWSBedrockContentSafety
from elspeth.plugins.transforms.aws.bedrock_prompt_shield import AWSBedrockPromptShield
from elspeth.plugins.transforms.aws.guardrails_client import BedrockGuardrailsClient
from elspeth.plugins.transforms.azure.content_safety import AzureContentSafety
from elspeth.plugins.transforms.azure.prompt_shield import AzurePromptShield
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.fixtures.mock_audit import mock_item_audit_authority
from tests.unit.core.dag.test_transform_string_typed_input_fields import _build, _shield_settings, _truncate_settings
from tests.unit.plugins.transforms.aws.test_bedrock_prompt_shield import _config as _bedrock_config
from tests.unit.plugins.transforms.aws.test_bedrock_prompt_shield import _safe_decision
from tests.unit.plugins.transforms.aws.test_guardrails_client import FakeExecution
from tests.unit.plugins.transforms.azure.test_safety_all_fields import _run_scan, _submitted_text

type AzureSafetyType = type[AzureContentSafety] | type[AzurePromptShield]
type AWSSafetyType = type[AWSBedrockContentSafety] | type[AWSBedrockPromptShield]

AZURE_TYPES: tuple[AzureSafetyType, ...] = (AzurePromptShield, AzureContentSafety)
AWS_TYPES: tuple[AWSSafetyType, ...] = (AWSBedrockPromptShield, AWSBedrockContentSafety)
NO_TEXT_VALUES: tuple[tuple[object, str], ...] = (
    ("", "empty"),
    (None, "null"),
    (12, "whole-number"),
    (1.25, "fraction"),
    (True, "boolean"),
)


class _SDK:
    def close(self) -> None:
        return None


def _started_aws(plugin_type: AWSSafetyType, fields: list[str]) -> tuple[Any, Any]:
    config = _bedrock_config(fields=fields)
    if plugin_type is AWSBedrockContentSafety:
        config["source"] = "OUTPUT"
    transform = plugin_type(config)
    transform._sdk_client = _SDK()
    context = make_context(state_id="state-b602", landscape=FakeExecution(), **mock_item_audit_authority())
    transform.on_start(context)
    return transform, context


def _patch_safe_aws(monkeypatch: pytest.MonkeyPatch, submitted: list[str]) -> None:
    def apply(_client: BedrockGuardrailsClient, **kwargs: object) -> Any:
        submitted.append(str(kwargs["text"]))
        return _safe_decision()

    monkeypatch.setattr(BedrockGuardrailsClient, "apply_guardrail", apply)


def _assert_row_preserved(result: TransformResult, expected: dict[str, object]) -> None:
    assert result.status == "success"
    assert result.row is not None
    assert result.rows is None
    assert result.row.to_dict() == expected


def _assert_record(
    result: TransformResult,
    *,
    action: str,
    fields_checked: int,
    nothing_to_check: list[str],
) -> None:
    expected: dict[str, object] = {
        "action": action,
        "metadata": {"fields_checked": fields_checked},
    }
    if nothing_to_check:
        expected["validation_warnings"] = [f"field {name!r} not scanned: nothing to check" for name in nothing_to_check]
    assert result.success_reason == expected
    written = serialize_completion_metadata(success_reason=result.success_reason, context_after=None).success_reason_json
    assert written is not None
    assert json.loads(written) == expected


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
@pytest.mark.parametrize("fields", [["subject"], "all"], ids=["named", "all"])
@pytest.mark.parametrize(("value", "_case"), NO_TEXT_VALUES, ids=[case for _value, case in NO_TEXT_VALUES])
def test_azure_no_text_preserves_row_without_call_and_records_skip(
    plugin_type: AzureSafetyType,
    fields: str | list[str],
    value: object,
    _case: str,
) -> None:
    row = {"subject": value}
    result, requests, _request_bytes = _run_scan(plugin_type, row, fields=fields)

    _assert_row_preserved(result, row)
    assert requests == []
    _assert_record(result, action="skipped", fields_checked=0, nothing_to_check=["subject"])


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
@pytest.mark.parametrize(("value", "_case"), NO_TEXT_VALUES, ids=[case for _value, case in NO_TEXT_VALUES])
def test_aws_no_text_preserves_row_without_call_and_records_skip(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
    value: object,
    _case: str,
) -> None:
    transform, context = _started_aws(plugin_type, ["subject"])
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    row = {"subject": value}
    try:
        result = transform.process(make_pipeline_row(row), context)
    finally:
        transform.close()

    _assert_row_preserved(result, row)
    assert submitted == []
    _assert_record(result, action="skipped", fields_checked=0, nothing_to_check=["subject"])


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
@pytest.mark.parametrize("fields", [["empty", "none"], "all"], ids=["named", "all"])
def test_azure_records_every_unsent_field_by_name(plugin_type: AzureSafetyType, fields: str | list[str]) -> None:
    row = {"empty": "", "none": None}
    result, requests, _request_bytes = _run_scan(plugin_type, row, fields=fields)

    _assert_row_preserved(result, row)
    assert requests == []
    _assert_record(result, action="skipped", fields_checked=0, nothing_to_check=["empty", "none"])


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
def test_aws_records_every_unsent_field_by_name(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
) -> None:
    transform, context = _started_aws(plugin_type, ["empty", "none"])
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    row = {"empty": "", "none": None}
    try:
        result = transform.process(make_pipeline_row(row), context)
    finally:
        transform.close()

    _assert_row_preserved(result, row)
    assert submitted == []
    _assert_record(result, action="skipped", fields_checked=0, nothing_to_check=["empty", "none"])


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
@pytest.mark.parametrize("fields", [["safe", "empty"], "all"], ids=["named", "all"])
def test_azure_mixed_row_checks_text_and_records_only_unsent_field(
    plugin_type: AzureSafetyType,
    fields: str | list[str],
) -> None:
    row = {"safe": "one", "empty": None}
    result, requests, _request_bytes = _run_scan(plugin_type, row, fields=fields)

    _assert_row_preserved(result, row)
    assert [_submitted_text(request) for request in requests] == ["one"]
    _assert_record(result, action="validated", fields_checked=1, nothing_to_check=["empty"])


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
def test_aws_mixed_row_checks_text_and_records_only_unsent_field(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
) -> None:
    transform, context = _started_aws(plugin_type, ["safe", "empty"])
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    row = {"safe": "one", "empty": None}
    try:
        result = transform.process(make_pipeline_row(row), context)
    finally:
        transform.close()

    _assert_row_preserved(result, row)
    assert submitted == ["one"]
    _assert_record(result, action="validated", fields_checked=1, nothing_to_check=["empty"])


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
@pytest.mark.parametrize("fields", [["subject"], "all"], ids=["named", "all"])
def test_azure_nested_text_and_keys_make_one_joined_request(
    plugin_type: AzureSafetyType,
    fields: str | list[str],
) -> None:
    value = {"": "", "key": "value", "outer": [{"inner": "deep"}]}
    result, requests, _request_bytes = _run_scan(plugin_type, {"subject": value}, fields=fields)

    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == ["key\nvalue\nouter\ninner\ndeep"]
    assert result.success_reason == {"action": "validated", "metadata": {"fields_checked": 1}}


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
@pytest.mark.parametrize("value", [{"key": "text"}, ["text"]], ids=["object", "list"])
def test_aws_named_containers_send_every_text_part(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
    value: object,
) -> None:
    transform, context = _started_aws(plugin_type, ["subject"])
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    try:
        result = transform.process(make_pipeline_row({"subject": value}), context)
    finally:
        transform.close()

    _assert_row_preserved(result, {"subject": value})
    assert submitted == ["key\ntext" if isinstance(value, dict) else "text"]
    _assert_record(result, action="validated", fields_checked=1, nothing_to_check=[])


@pytest.mark.parametrize("plugin_type", (*AWS_TYPES, *AZURE_TYPES))
def test_named_container_with_an_unread_part_fails_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType | AzureSafetyType,
) -> None:
    row = {"subject": ["hello", b"unread"]}
    if plugin_type in AWS_TYPES:
        transform, context = _started_aws(plugin_type, ["subject"])
        submitted: list[str] = []
        _patch_safe_aws(monkeypatch, submitted)
        try:
            result = transform.process(make_pipeline_row(row), context)
        finally:
            transform.close()
    else:
        result, requests, _request_bytes = _run_scan(plugin_type, row, fields=["subject"])
        submitted = [_submitted_text(request) for request in requests]

    assert result.status == "error"
    assert result.reason == {"reason": "non_string_field", "field": "subject", "actual_type": "bytes"}
    assert submitted == []


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
def test_all_fields_empty_text_keeps_row_when_another_field_is_unread(plugin_type: AzureSafetyType) -> None:
    row = {"empty": "", "when": date(2027, 1, 1)}
    result, requests, _request_bytes = _run_scan(plugin_type, row, fields="all")

    _assert_row_preserved(result, row)
    assert requests == []
    assert result.success_reason is not None
    warnings = result.success_reason["validation_warnings"]
    assert "field 'empty' not scanned: nothing to check" in warnings
    assert any("'when'" in warning and "date" in warning for warning in warnings)


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
def test_all_fields_without_any_text_still_fails_when_a_field_is_unread(plugin_type: AzureSafetyType) -> None:
    result, requests, _request_bytes = _run_scan(plugin_type, {"empty": None, "when": date(2027, 1, 1)}, fields="all")

    assert result.status == "error"
    assert result.reason == {"reason": "no_scannable_fields"}
    assert requests == []


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
def test_azure_missing_named_field_still_fails_before_any_call(plugin_type: AzureSafetyType) -> None:
    result, requests, _request_bytes = _run_scan(plugin_type, {"safe": "one"}, fields=["safe", "missing"])

    assert result.status == "error"
    assert result.reason == {"reason": "missing_field", "field": "missing"}
    assert requests == []


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
def test_aws_missing_named_field_still_fails_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
) -> None:
    transform, context = _started_aws(plugin_type, ["safe", "missing"])
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    try:
        result = transform.process(make_pipeline_row({"safe": "one"}), context)
    finally:
        transform.close()

    assert result.status == "error"
    assert result.reason == {"reason": "missing_field", "field": "missing"}
    assert submitted == []


@pytest.mark.parametrize("plugin_type", AZURE_TYPES)
@pytest.mark.parametrize("fields", [["digits", "blanks", "invisible"], "all"], ids=["named", "all"])
def test_azure_nonempty_text_is_never_stripped_or_skipped(
    plugin_type: AzureSafetyType,
    fields: str | list[str],
) -> None:
    row = {"digits": "123", "blanks": "   ", "invisible": "\u200b"}
    result, requests, _request_bytes = _run_scan(plugin_type, row, fields=fields)

    _assert_row_preserved(result, row)
    assert [_submitted_text(request) for request in requests] == list(row.values())


@pytest.mark.parametrize("plugin_type", AWS_TYPES)
def test_aws_nonempty_text_is_never_stripped_or_skipped(
    monkeypatch: pytest.MonkeyPatch,
    plugin_type: AWSSafetyType,
) -> None:
    fields = ["digits", "blanks", "invisible"]
    transform, context = _started_aws(plugin_type, fields)
    submitted: list[str] = []
    _patch_safe_aws(monkeypatch, submitted)
    row = {"digits": "123", "blanks": "   ", "invisible": "\u200b"}
    try:
        result = transform.process(make_pipeline_row(row), context)
    finally:
        transform.close()

    _assert_row_preserved(result, row)
    assert submitted == list(row.values())
    _assert_record(result, action="validated", fields_checked=3, nothing_to_check=[])


@pytest.mark.parametrize(
    ("plugin_type", "expected_bytes"),
    [
        (AzureContentSafety, b'{"text":"one"}'),
        (AzurePromptShield, b'{"userPrompt":"one","documents":["one"]}'),
    ],
)
def test_azure_real_text_request_bytes_control(plugin_type: AzureSafetyType, expected_bytes: bytes) -> None:
    result, requests, request_bytes = _run_scan(plugin_type, {"subject": "one"}, fields=["subject"])

    assert result.status == "success"
    assert [_submitted_text(request) for request in requests] == ["one"]
    assert request_bytes == [expected_bytes]


@pytest.mark.parametrize("plugin_type", (*AWS_TYPES, *AZURE_TYPES))
def test_named_safety_fields_are_reads_without_claiming_an_input_type(
    plugin_type: AWSSafetyType | AzureSafetyType,
) -> None:
    if plugin_type in AWS_TYPES:
        config = _bedrock_config(fields=["subject"])
        if plugin_type is AWSBedrockContentSafety:
            config["source"] = "OUTPUT"
    else:
        config = {
            "endpoint": "https://test.cognitiveservices.azure.com",
            "api_key": "test-key",
            "fields": ["subject"],
            "schema": {"mode": "observed"},
        }
        if plugin_type is AzureContentSafety:
            config["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    transform = plugin_type(config)

    assert transform.declared_input_fields == frozenset()
    assert transform.declared_string_input_fields == frozenset()
    assert "subject" in transform.declared_read_fields


def test_a_checked_field_named_by_its_column_heading_is_refused_before_the_run(plugin_manager: Any) -> None:
    with pytest.raises(GraphValidationError, match="Sentence Num"):
        _build(_shield_settings(field_spec="sentence_num: str", checked="Sentence Num"))


def test_shield_on_declared_int_field_builds_without_a_string_type_claim(plugin_manager: Any) -> None:
    graph = _build(_shield_settings(field_spec="sentence_num: int"))
    [info] = [data["info"] for _node, data in graph._graph.nodes(data=True) if data["info"].plugin_name == "aws_bedrock_prompt_shield"]

    assert info.declared_input_fields == frozenset()
    assert info.declared_string_input_fields == frozenset()
    assert "sentence_num" in info.declared_read_fields


def test_truncate_on_declared_int_field_remains_rejected(plugin_manager: Any) -> None:
    with pytest.raises(GraphValidationError, match="'count' is declared int"):
        _build(_truncate_settings(field_spec="count: int"))
