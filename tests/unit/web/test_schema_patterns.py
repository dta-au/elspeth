"""Server checks of whole-value patterns in published JSON schemas."""

from typing import Any

import pytest

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tools._dispatch import require_schema_valid_arguments
from elspeth.web.composer.tools.schema_contract import canonical_set_pipeline_validator
from elspeth.web.composer.tools.wire_projection import decode_wire_arguments
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.profiles import AWSS3SourceProfileSettings, _S3SourceProfileResolver
from elspeth.web.plugin_policy.validation import _ProfileOptionsValidator
from tests.unit.web.composer.test_tools import _valid_pipeline_args


@pytest.mark.parametrize(
    ("tool", "arguments", "field", "value"),
    [
        ("get_blob_content", {"blob_id": "document"}, "expected_content_hash", "a" * 64),
        ("read_attachment", {"blob_id": "document"}, "expected_content_hash", "a" * 64),
        ("get_pipeline_state", {}, "expected_sha256", "a" * 64),
        (
            "change_substring",
            {
                "target": {"kind": "node_option", "node_id": "summary", "option": "system_prompt"},
                "expected_state_id": None,
                "edits": [{"old": "one", "replacement": "two", "replace_all": False}],
            },
            "expected_sha256",
            "a" * 64,
        ),
        (
            "report_composer_bug",
            {"summary": "example", "expected_behavior": "one", "observed_behavior": "two"},
            "related_tool",
            "get_pipeline_state",
        ),
    ],
)
def test_tool_schema_checks_the_whole_value(tool: str, arguments: dict[str, Any], field: str, value: str) -> None:
    require_schema_valid_arguments(tool, {**arguments, field: value})
    with pytest.raises(ToolArgumentError) as exc:
        require_schema_valid_arguments(tool, {**arguments, field: value + "\n"})
    assert [item.loc for item in exc.value.schema_violations] == [(field,)]


def test_splice_transform_checks_the_inserted_node_id() -> None:
    node = {"id": "step", "plugin": "passthrough", "options": {"schema": {"mode": "observed"}}, "on_error": "discard"}
    args = {"predecessor_id": "source", "successor_id": "summary", "node": node}
    require_schema_valid_arguments("splice_transform", args)
    with pytest.raises(ToolArgumentError) as exc:
        require_schema_valid_arguments("splice_transform", {**args, "node": {**node, "id": "step\n"}})
    assert [item.loc for item in exc.value.schema_violations] == [("node", "id")]


@pytest.mark.parametrize("dialect", list(ToolContractDialect))
def test_wire_classification_checks_the_whole_value(dialect: ToolContractDialect) -> None:
    args = {"blob_id": "document", "offset_chars": 0, "expected_content_hash": "a" * 64}
    assert decode_wire_arguments("get_blob_content", dialect, args).wire_conformant
    args["expected_content_hash"] = "a" * 64 + "\n"
    assert not decode_wire_arguments("get_blob_content", dialect, args).wire_conformant


@pytest.mark.parametrize(("section", "field"), [("nodes", "id"), ("nodes", "input"), ("outputs", "sink_name")])
def test_planner_checks_the_whole_name(section: str, field: str) -> None:
    validator = canonical_set_pipeline_validator()
    args = _valid_pipeline_args()
    validator.validate(args)
    args[section][0][field] += "\n"
    assert [tuple(error.path) for error in validator.iter_errors(args)] == [(section, 0, field)]


def test_planner_checks_the_whole_source_key() -> None:
    validator = canonical_set_pipeline_validator()
    args = _valid_pipeline_args()
    source = args.pop("source")
    args["sources"] = {"orders": source}
    validator.validate(args)
    args["sources"] = {"orders\n": source}
    assert [tuple(error.path) for error in validator.iter_errors(args)] == [("sources",)]


@pytest.mark.parametrize(("label", "destination"), [("valid\n", "discard"), ("valid", "discard\n")])
def test_planner_checks_route_labels_and_destinations(label: str, destination: str) -> None:
    validator = canonical_set_pipeline_validator()
    args = _valid_pipeline_args()
    args["nodes"][0]["routes"] = {"valid": "discard"}
    validator.validate(args)
    args["nodes"][0]["routes"] = {label: destination}
    assert [tuple(error.path)[:3] for error in validator.iter_errors(args)] == [("nodes", 0, "routes")]


def test_planner_still_checks_the_reserved_connection_prefix() -> None:
    validator = canonical_set_pipeline_validator()
    args = _valid_pipeline_args()
    args["nodes"][0]["input"] = "_internal"
    validator.validate(args)
    args["nodes"][0]["input"] = "__internal"
    (error,) = validator.iter_errors(args)
    assert tuple(error.path) == ("nodes", 0, "input")
    assert error.validator == "not"
    matches = [branch for branch in error.validator_value["anyOf"] if validator.evolve(schema=branch).is_valid(error.instance)]
    assert matches == [{"type": "string", "pattern": "^__"}]


@pytest.mark.parametrize(
    ("pattern", "accepted", "refused"),
    [
        (r"^a$|^b$", "a", "a\n"),
        (r"^a$|^b$", "b", "b\n"),
        (r"^a\$", "a$ follows", "a"),
        (r"(?m)^a$", "before\na\nafter", "before\nab\nafter"),
    ],
)
def test_authored_schema_pattern_conventions(pattern: str, accepted: str, refused: str) -> None:
    validator = _ProfileOptionsValidator({"type": "string", "pattern": pattern})
    validator.validate(accepted)
    (error,) = validator.iter_errors(refused)
    assert error.validator == "pattern"


def test_profile_schema_checks_the_whole_relative_key() -> None:
    profile = AWSS3SourceProfileSettings(alias="demo-input", bucket="elspeth-demo-input")
    resolver = _S3SourceProfileResolver((profile,), region="ap-southeast-1")
    public = resolver.public_schema(create_catalog_service().get_schema("source", "aws_s3"), (profile.alias,))
    validator = _ProfileOptionsValidator(public.json_schema)
    options = {"profile": profile.alias, "key": "rows.csv", "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    validator.validate(options)
    assert [tuple(error.path) for error in validator.iter_errors({**options, "key": "rows.csv\n"})] == [("key",)]
