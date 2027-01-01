from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, ReadOnly, Required, TypedDict

import pytest
from pydantic import BaseModel, Field, JsonValue, ValidationError, create_model

from elspeth.composer_mcp.server import SESSION_TOOL_RESPONSES
from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME, _REGISTERED_TOOLS, should_augment_with_plugin_schemas
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.prompt_target_responses import PromptTargetsResponse
from elspeth.web.sessions.schemas import AcceptProposalRequest, CompositionProposalResponse
from tests.unit.web.composer.tool_dictionary.facts import (
    Presence,
    _data_leaves,
    _either,
    _presence,
    _shape,
    accept_request_fields,
)
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars
from tests.unit.web.composer.tool_dictionary.surfaces import (
    RegistrarSnapshot,
)


@pytest.fixture(scope="module")
def live() -> RegistrarSnapshot:
    return snapshot_live_registrars()


def _response_models() -> tuple[type[BaseModel], ...]:
    contracts = [tool.response_contract for tool in _REGISTERED_TOOLS if isinstance(tool.response_contract, MutationResponseContract)]
    writes = (model for contract in contracts for model in (*contract.success, *contract.failure))
    return tuple(dict.fromkeys((*writes, PromptTargetsResponse, CompositionProposalResponse)))


@pytest.mark.parametrize("model", _response_models(), ids=lambda model: model.__name__)
def test_a_position_with_a_default_can_be_absent(model: type[BaseModel]) -> None:
    """Such a position is null until it is filled, so that an answer which writes the default shows it as absent."""
    presence = _presence(model.model_json_schema())
    defaulted = {
        name: field.get_default(call_default_factory=True) for name, field in model.model_fields.items() if not field.is_required()
    }
    assert all(value is None for value in defaulted.values())
    assert all(presence[(name,)] is Presence.OPTIONAL for name in defaulted)


@pytest.mark.parametrize("default", [Field(default=0), Field(default_factory=list)], ids=["value", "factory"])
def test_a_default_that_is_not_null_has_no_known_presence(default: Any) -> None:
    model = create_model("Answer", count=(Any, default))
    with pytest.raises(ValueError, match="unsupported response default: count"):
        _presence(model.model_json_schema())


def test_a_null_default_can_be_absent_even_if_the_type_forbids_null() -> None:
    model = create_model("Answer", count=(int, Field(default=None)), total=(int, ...))
    assert _presence(model.model_json_schema()) == {("count",): Presence.OPTIONAL, ("total",): Presence.ALWAYS}


_READS = {
    "list_transforms": "available available/*/name available/*/description available/*/capability_tags available/*/web_config_authority "
    "available/*/policy_capabilities available/*/policy_capabilities/*/capability available/*/policy_capabilities/*/control_role? "
    "available/*/policy_capabilities/*/blocks_positive_detection prohibited prohibited/*/name prohibited/*/reason "
    "prohibited/*/explanation details_tool",
    "get_audit_info": "enabled composer_modifiable summary audit_export_summary",
    "get_plugin_assistance": "plugin_type plugin_name issue_code? summary? suggested_fixes examples examples/*/title examples/*/before? "
    "examples/*/after? composer_hints composer_hints/*/text composer_hints/*/requires_tools",
    "list_composer_blobs": "blobs blobs/*/blob_id blobs/*/created_at blobs/*/filename blobs/*/mime_type blobs/*/size_bytes blobs/*/content_hash",
    "list_blobs": "*/id */created_at */filename */mime_type */size_bytes */status */created_by */creation_modality",
    "list_models": "models? count? truncated? providers? total_models? hint?",
    "read_attachment": "blob_id filename mime_type content truncated size_bytes created_by creation_modality content_hash total_chars "
    "start_char end_char next_offset_chars? encoding",
}


@pytest.mark.parametrize("name", _READS)
def test_the_answer_of_a_read_has_the_positions_of_its_own_type(name: str) -> None:
    data = _data_leaves(_DECLARATIONS_BY_NAME[name])
    assert data.pop(("data",)) is Presence.ALWAYS
    told = {"/".join(path[1:]) + ("" if presence is Presence.ALWAYS else "?") for path, presence in data.items()}
    assert told == set(_READS[name].split())


def test_declared_response_kinds(live: RegistrarSnapshot) -> None:
    reads = {tool.name for tool in _REGISTERED_TOOLS if not isinstance(tool.response_contract, MutationResponseContract)}
    assert len(reads) == 21 and reads == {name for name, kind in live.declared_kinds if not kind.value.endswith("mutation")}
    assert all(_data_leaves(_DECLARATIONS_BY_NAME[name])[("data",)] is Presence.ALWAYS for name in reads)
    assert should_augment_with_plugin_schemas("upsert_node") and not should_augment_with_plugin_schemas("set_metadata")
    writes = {tool.name: tool for tool in _REGISTERED_TOOLS if isinstance(tool.response_contract, MutationResponseContract)}
    assert len(writes) == 23
    assert writes.keys() == {name for name, kind in live.declared_kinds if kind.value.endswith("mutation")}
    without_data = set()
    for name, tool in writes.items():
        contract = tool.response_contract
        assert isinstance(contract, MutationResponseContract)

        own = {path[1] for path in _data_leaves(tool) if len(path) > 1}
        assert own == {field for model in (*contract.success, *contract.failure) for field in model.model_fields}
        if not own:
            without_data.add(name)
    assert without_data == {"clear_source", "upsert_edge", "remove_node", "remove_edge", "remove_output", "wire_secret_ref"}


def test_response_fields() -> None:
    data = _data_leaves(_DECLARATIONS_BY_NAME["set_metadata"])
    assert data["data",] is data["data", "changed_fields"] is Presence.ALWAYS
    assert data["data", "message"] is Presence.OPTIONAL
    targets = _data_leaves(_DECLARATIONS_BY_NAME["inspect_prompt_targets"])
    assert targets["data", "state_id"] is Presence.OPTIONAL
    base = ("data", "targets", "*")
    for key in ("length_chars", "size_bytes", "sha256"):
        assert targets[*base, key] is Presence.ALWAYS
    for key in ("kind", "node_id", "option", "part_index"):
        assert (*base, "target", key) in targets
    assert targets[*base, "target", "node_id"] is Presence.ALWAYS
    assert targets[*base, "target", "part_index"] is Presence.OPTIONAL
    assert (*base, "text") not in targets


type _Alias = tuple[int | None, ...]


class _Inner(TypedDict):
    kept: str


class _Keys(TypedDict, total=False):
    sure: Required[int]
    maybe: str


class _Nested(TypedDict):
    left_out: NotRequired[int]
    nothing: ReadOnly[str | None]
    plain: JsonValue
    one_of: Literal["a", None]
    counted: _Alias
    rows: list[_Inner]
    keyed: Mapping[str, _Inner]
    either: _Inner | _Keys


@dataclass(frozen=True)
class _Owned:
    inner: _Keys
    pair: tuple[int, _Inner]


@pytest.mark.parametrize(
    ("kind", "told"),
    [
        (_Keys, "sure maybe?"),
        (
            _Nested,
            "left_out? nothing? plain? one_of? counted rows rows/*/kept keyed keyed/*/kept either either/kept? either/sure? either/maybe?",
        ),
        (_Owned, "inner inner/sure inner/maybe? pair pair/*/kept?"),
        (list[_Inner], "*/kept"),
        (JsonValue, ""),
    ],
    ids=["totality", "nested", "owned", "list", "plain-json"],
)
def test_a_type_says_where_its_keys_are_and_which_can_be_missing(kind: Any, told: str) -> None:
    found = {"/".join(path) + ("" if presence is Presence.ALWAYS else "?") for path, presence in _shape(kind).items()}
    assert found == set(told.split())


class _Loop(TypedDict):
    again: list[_Loop]


@pytest.mark.parametrize("kind", [_Loop, set[int]], ids=["contains-itself", "unknown-form"])
def test_a_type_that_nobody_can_read_out_has_no_facts(kind: Any) -> None:
    with pytest.raises(ValueError, match="unsupported response type"):
        _shape(kind)


@pytest.mark.parametrize("default", [Field(default=0), Field(default_factory=list)], ids=["value", "factory"])
def test_a_read_with_a_default_that_is_not_null_has_no_facts(default: Any) -> None:
    with pytest.raises(ValueError, match="unsupported response default: count"):
        _shape(create_model("Answer", count=(Any, default)))


def test_session_facts_follow_the_live_arguments_and_typed_answers(live: RegistrarSnapshot) -> None:
    answers = {
        "new_session": "success data data/name data/session_id state",
        "save_session": "success data? data/session_id state? error? code? requested_session_id? active_session_id?",
        "load_session": "success data? data/session_id error? state?",
        "delete_session": "success data? data/session_id error?",
        "list_sessions": "success data data/sessions data/sessions/*/session_id data/sessions/*/name data/sessions/*/version",
        # Successful exports include the decisions separately, failed calls can omit them.
        "generate_yaml": "success data? open_decisions? error? validation? state",
    }
    assert {d["name"] for d in SESSION_TOOL_DEFS} == answers.keys()
    for definition in SESSION_TOOL_DEFS:
        name = definition["name"]
        assert name in live.mcp_management
        answer = _either([_shape(response) for response in SESSION_TOOL_RESPONSES[name]])
        keys = {
            "/".join(path) + ("?" if value is Presence.OPTIONAL else "")
            for path, value in answer.items()
            if len(path) == 1 or path[0] == "data"
        }
        assert keys == set(answers[name].split()), name
        assert (("state", "nodes") in answer) is (name not in {"delete_session", "list_sessions"})
        assert (("validation", "errors", "*", "message") in answer) is (name == "generate_yaml")


def test_the_request_to_accept_a_proposal_brings_no_arguments() -> None:
    assert accept_request_fields() == (("body", "draft_hash"), ("path", "proposal_id"), ("path", "session_id"))
    with pytest.raises(ValidationError):
        AcceptProposalRequest.model_validate({"arguments": {"patch": {"name": "Another"}}})
