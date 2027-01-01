"""Editable recovery eligibility is independent of execution readiness."""

import json
from dataclasses import replace
from types import MappingProxyType
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import ValidationError

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.graph_recovery import (
    _NODE_SHAPE,
    GraphRecoveryIntent,
    checkpoint_identity_problems,
    qualify_editable_checkpoint,
)
from elspeth.web.composer.recovery_controls import parse_recovery_tool_call
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from tests.fixtures.resource_identity import BLOB_UUID, PARK_UUID_SPELLINGS, case_bearing_uuid, park_uuid_spelling


def _empty_state() -> CompositionState:
    return CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _draft_node(**overrides: Any) -> NodeSpec:
    return replace(
        NodeSpec(
            id="draft",
            node_type="transform",
            plugin="llm",
            input="unfinished_input",
            on_success=None,
            on_error=None,
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        ),
        **overrides,
    )


def test_empty_authoring_seed_is_eligible_without_validation() -> None:
    with patch.object(CompositionState, "validate", autospec=True, side_effect=AssertionError("must not run validation")):
        result = qualify_editable_checkpoint(_empty_state())
    assert result.eligible
    assert result.reason_codes == ()


@pytest.mark.parametrize("source_name", ["source", "input"])
def test_clearing_a_source_leaves_only_the_default_slot_addressable(source_name: str) -> None:
    edge = EdgeSpec("input-edge", source_name, "draft", "on_success", None)
    state = replace(
        _empty_state(),
        sources={source_name: SourceSpec("csv", "unfinished_input", {}, "discard")},
        nodes=(_draft_node(),),
        edges=(edge,),
    )
    assert qualify_editable_checkpoint(state).eligible
    draft = state.without_named_source(source_name)
    assert draft is not None and draft.edges == (edge,)
    errors = {entry.error_code for entry in draft.validate().errors}
    assert {"no_source_configured", "node_input_not_reachable"} <= errors
    qualification = qualify_editable_checkpoint(draft)
    if source_name == "source":
        assert "edge_unknown_node" not in errors
        assert qualification.eligible
    else:
        assert "edge_unknown_node" in errors
        assert qualification.reason_codes == ("edge_unknown_node",)
        assert not qualification.eligible


def test_missing_resources_credentials_reviews_and_topology_do_not_block_recovery() -> None:
    state = replace(
        _empty_state(),
        sources={
            "input": SourceSpec(
                plugin="csv",
                on_success="not_authored_yet",
                options={"path": "/unavailable-resource/input.csv"},
                on_validation_failure="discard",
            )
        },
        nodes=(
            _draft_node(
                options={
                    "api_key": {"secret_ref": "UNAVAILABLE_CREDENTIAL"},
                    "interpretation_requirements": [{"status": "pending"}],
                }
            ),
        ),
    )
    with (
        patch.object(CompositionState, "validate", autospec=True, side_effect=AssertionError("must not run validation")),
        patch("elspeth.web.composer.state.ValidationProbeCache", autospec=True, side_effect=AssertionError("no plugin probes")),
    ):
        assert qualify_editable_checkpoint(state).eligible


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (replace(_empty_state(), nodes=(_draft_node(), _draft_node())), "duplicate_node_id"),
        (
            replace(
                _empty_state(),
                sources={"draft": SourceSpec("csv", "missing", {}, "discard")},
                nodes=(_draft_node(),),
            ),
            "graph_namespace_collision",
        ),
        (
            replace(_empty_state(), outputs=(OutputSpec("out", "csv", {}, "discard"), OutputSpec("out", "csv", {}, "discard"))),
            "duplicate_output_name",
        ),
        (replace(_empty_state(), nodes=(_draft_node(id="source"),)), "reserved_node_id"),
        (replace(_empty_state(), nodes=(_draft_node(id="bad node"),)), "node_id_invalid"),
        (
            replace(_empty_state(), nodes=(_draft_node(node_type="gate", on_error="discard", plugin="csv"),)),
            "structural_node_plugin_forbidden",
        ),
        (replace(_empty_state(), nodes=(_draft_node(node_type="queue", plugin=None),)), "queue_shape_invalid"),
        (replace(_empty_state(), edges=(EdgeSpec("e", "missing", "gone", "on_success", None),)), "edge_unknown_node"),
    ],
)
def test_malformed_identity_or_spec_is_not_a_recovery_checkpoint(state: CompositionState, reason: str) -> None:
    result = qualify_editable_checkpoint(state)
    assert not result.eligible
    assert reason in result.reason_codes


@pytest.mark.parametrize(
    ("node_fields", "write_error"),
    [
        pytest.param({"node_type": "not_a_node"}, "node.node_type must be a known composer node kind", id="unknown-node-kind"),
        pytest.param({"input": 47}, "node.input must be text", id="nontext-input"),
        pytest.param({"expected_output_count": True}, "node.expected_output_count must be an integer", id="boolean-count"),
    ],
)
def test_malformed_in_memory_producer_result_is_not_an_editable_checkpoint(node_fields: dict[str, object], write_error: str) -> None:
    # A malformed producer result is not stored data. Exercise qualification
    # without first sending the values through the closed storage reader. The
    # writer now refuses these scalars before shape reconstruction can begin.
    state = replace(_empty_state(), nodes=(_draft_node(**node_fields),))
    with pytest.raises(CompositionRestoreError) as exc:
        state.to_dict()
    assert str(exc.value) == write_error
    result = qualify_editable_checkpoint(state)
    assert not result.eligible
    assert result.reason_codes == ("checkpoint_not_representable",)


@pytest.mark.parametrize("unrepresentable", [object(), float("nan"), float("inf"), frozenset({"private-value"})])
def test_unrepresentable_candidate_returns_safe_reason_without_capture(unrepresentable: object) -> None:
    state = replace(_empty_state(), nodes=(_draft_node(options={"private-option": unrepresentable}),))
    result = qualify_editable_checkpoint(state)
    assert not result.eligible
    assert result.reason_codes == ("checkpoint_not_representable",)
    assert "private" not in repr(result)


def test_canonical_shapes_round_trip_without_changing_checkpoint() -> None:
    state = replace(
        _empty_state(),
        nodes=(
            _draft_node(node_type="coalesce", plugin=None, branches={"left": "left_input", "right": "right_input"}),
            _draft_node(id="waiting", node_type="queue", plugin=None, input="waiting"),
        ),
    )
    before = state.to_dict()
    assert qualify_editable_checkpoint(state).eligible
    assert state.to_dict() == before
    restored = CompositionState.from_dict(before)
    assert restored.to_dict() == before
    assert qualify_editable_checkpoint(restored).eligible


@pytest.mark.parametrize(
    ("trigger", "accepted"),
    [
        ({"count": "invalid"}, True),
        (MappingProxyType({"count": "invalid"}), True),
        ({"count": True, "extra": [None, 1]}, True),
        (None, True),
        ([], False),
        ("text", False),
        (1, False),
    ],
)
def test_node_shape_preserves_unparsed_trigger_mappings_and_null(trigger: object, accepted: bool) -> None:
    payload = {
        "id": "batch",
        "node_type": "aggregation",
        "plugin": "batch_stats",
        "input": "raw",
        "on_success": "out",
        "on_error": "discard",
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
        "trigger": trigger,
    }
    if accepted:
        stored = _NODE_SHAPE.validate_python(payload).trigger
        assert json.dumps(deep_thaw(stored)) == json.dumps(deep_thaw(trigger))
    else:
        with pytest.raises(ValidationError) as exc:
            _NODE_SHAPE.validate_python(payload)
        assert [(error["loc"], error["type"]) for error in exc.value.errors()] == [(("trigger",), "dict_type")]


def test_checkpoint_supplies_only_constructor_arguments_missing_from_storage() -> None:
    state = replace(_empty_state(), nodes=(_draft_node(),))
    stored = state.to_dict()["nodes"][0]
    with patch.object(_NODE_SHAPE, "validate_python", wraps=_NODE_SHAPE.validate_python) as validate:
        assert qualify_editable_checkpoint(state).eligible

    supplied = validate.call_args.args[0]
    assert {name: value for name, value in supplied.items() if name not in stored} == {
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
    }


def test_unsaveable_current_draft_does_not_taint_independent_checkpoint() -> None:
    invalid = replace(_empty_state(), nodes=(_draft_node(options={"bad": object()}),))
    assert not qualify_editable_checkpoint(invalid).eligible
    assert qualify_editable_checkpoint(_empty_state()).eligible


@pytest.mark.parametrize(
    "options",
    [
        {"api_key": "literal-credential-value"},
        {"connection_string": "literal-connection-material"},
    ],
)
def test_checkpoint_literal_option_values_do_not_block_recovery(options: dict[str, str]) -> None:
    # Recovery restores the session's own graph; credential admission ran when the text arrived.
    state = replace(_empty_state(), nodes=(_draft_node(options=options),))
    result = qualify_editable_checkpoint(state)
    assert result.eligible
    assert result.reason_codes == ()


def test_checkpoint_managed_reference_needs_no_secret_resolution() -> None:
    state = replace(_empty_state(), outputs=(OutputSpec("out", "database", {"url": {"secret_ref": "MISSING_DB_URL"}}, "discard"),))
    assert qualify_editable_checkpoint(state).eligible


@pytest.mark.parametrize(
    "overrides",
    [
        {"action": "unknown"},
        {"message": "   "},
        {"message": "x" * 16001},
        {"tool_call_id": ""},
        {"tool_call_id": "x" * 1025},
        {"park_id": "unexpected"},
        {"action": "restore_parked_graph"},
        {"action": "restore_parked_graph", "park_id": " "},
        {"action": "restore_parked_graph", "park_id": "x" * 129},
        {"action": "restore_parked_graph", "park_id": 12},
        {"action": "restore_parked_graph", "park_id": False},
        {"action": "restore_parked_graph", "park_id": " " * 93 + BLOB_UUID},
    ],
)
def test_owned_recovery_intent_enforces_invariants(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"action": "park", "message": "Let's clarify.", "park_id": None, "tool_call_id": "call_1"}
    with pytest.raises(ValueError):
        GraphRecoveryIntent(**(values | overrides))


@pytest.mark.parametrize("spelling", PARK_UUID_SPELLINGS)
def test_restore_intent_and_parser_canonicalize_only_external_park_selector(spelling: str) -> None:
    selector = park_uuid_spelling(BLOB_UUID, spelling)
    message = " \tRestore that draft.\n"
    arguments = {"park_id": selector, "message": message}
    direct = GraphRecoveryIntent("restore_parked_graph", message, selector, " restore-call ")
    parsed = parse_recovery_tool_call("restore_parked_graph", arguments, " restore-call ")
    assert direct == parsed
    assert direct.park_id == BLOB_UUID
    assert direct.message == message
    assert direct.tool_call_id == " restore-call "
    assert arguments == {"park_id": selector, "message": message}


@pytest.mark.parametrize("selector", ["park-one", " \tpark-one\n", "URN:UUID:" + BLOB_UUID])
def test_non_uuid_park_selector_stays_exact_for_unavailable_target(selector: str) -> None:
    direct = GraphRecoveryIntent("restore_parked_graph", "Restore.", selector, "restore-call")
    parsed = parse_recovery_tool_call("restore_parked_graph", {"park_id": selector, "message": "Restore."}, "restore-call")
    assert parsed == direct
    assert direct.park_id == selector


@pytest.mark.parametrize("selector", [None, 12, False, "", " \t\n", "x" * 129, " " * 93 + BLOB_UUID])
def test_restore_parser_keeps_original_type_length_and_nonblank_constraints(selector: object) -> None:
    with pytest.raises(ValueError):
        parse_recovery_tool_call("restore_parked_graph", {"park_id": selector, "message": "Restore."}, "restore-call")


def test_park_alias_fixture_keeps_case_changes_nonvacuous_for_numeric_uuid_seeds() -> None:
    with patch("tests.fixtures.resource_identity.uuid4", autospec=True, side_effect=(UUID(int=1), UUID(int=2))):
        first, second = case_bearing_uuid(), case_bearing_uuid()
    assert first != second
    for value in (first, second):
        for spelling in ("uppercase", "mixed"):
            selector = park_uuid_spelling(str(value), spelling)
            assert selector != str(value)
            assert UUID(selector) == value


@pytest.mark.parametrize(
    ("action", "park_id"),
    [("park", None), ("reset_to_turn_start", None), ("reset_to_safe_checkpoint", None), ("restore_parked_graph", "saved")],
)
def test_recovery_intent_accepts_each_action(action, park_id: str | None) -> None:
    intent = GraphRecoveryIntent(action=action, message="Recover draft", park_id=park_id, tool_call_id="call_1")
    assert intent.action == action


class _RecoveryString(str):
    pass


@pytest.mark.parametrize("action", ["unlisted", _RecoveryString("park")])
def test_recovery_intent_refuses_unknown_or_non_exact_action(action) -> None:
    with pytest.raises(ValueError, match="Graph recovery action is invalid"):
        GraphRecoveryIntent(action=action, message="Recover draft", park_id=None, tool_call_id="call_1")


def test_the_sentences_and_the_check_know_the_same_problems() -> None:
    source = SourceSpec(plugin="csv", on_success="main", options={}, on_validation_failure="discard")
    output = OutputSpec(name="MAIN", plugin="json", options={}, on_write_failure="discard")
    state = CompositionState(
        sources={"Orders": source, "twice": source},
        nodes=(),
        edges=(),
        outputs=(output, output, OutputSpec(name="twice", plugin="json", options={}, on_write_failure="discard")),
        metadata=PipelineMetadata(name="Names"),
        version=1,
    )
    problems = checkpoint_identity_problems(state)
    assert tuple(sorted({code for code, _ in problems})) == qualify_editable_checkpoint(state).reason_codes
    assert [code for code, _ in problems] == [
        "duplicate_output_name",
        "graph_namespace_collision",
        "source_name_invalid",
        "output_name_invalid",
        "output_name_invalid",
    ]
    assert problems[0][1] == "More than one output has the name 'MAIN'."
    assert problems[1][1] == "The name 'twice' is used by a source and an output."
