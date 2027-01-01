"""Graph handlers have distinct success receipts and a small shared repair vocabulary."""

from __future__ import annotations

import json

import pytest

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_freeze
from elspeth.web.composer.redaction import NodeOptionSubstringTarget
from elspeth.web.composer.tools import graph_mutation_responses as graph
from elspeth.web.composer.tools._common import _saved_graph_credential_wiring_contract_failure
from elspeth.web.composer.tools.mutation_responses import PROMPT_UNCHANGED_NOTE, MutationResponseContract
from tests.unit.web.composer.test_tools import _empty_state


@pytest.mark.parametrize(
    "contract",
    [
        graph.CLEAR_SOURCE_RESPONSE,
        graph.REMOVE_OUTPUT_RESPONSE,
        graph.UPSERT_EDGE_RESPONSE,
        graph.REMOVE_NODE_RESPONSE,
        graph.REMOVE_EDGE_RESPONSE,
        graph.SET_OUTPUT_RESPONSE,
        graph.PATCH_OUTPUT_OPTIONS_RESPONSE,
    ],
)
def test_no_success_data(contract: MutationResponseContract) -> None:
    assert contract.admit(success=True, data=None) is None
    assert contract.admit(success=False, data=None) is None
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data={})


@pytest.mark.parametrize(
    "contract,kind,component_id",
    [
        (graph.SET_SOURCE_RESPONSE, "source", "source:orders"),
        (graph.PATCH_SOURCE_OPTIONS_RESPONSE, "source", "source:orders"),
        (graph.SET_OUTPUT_RESPONSE, "output", "main"),
        (graph.PATCH_OUTPUT_OPTIONS_RESPONSE, "output", "main"),
        (graph.UPSERT_NODE_RESPONSE, "node", "classifier"),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, "node", "classifier"),
        (graph.SPLICE_TRANSFORM_RESPONSE, "node", "classifier"),
    ],
)
def test_real_repair_is_scoped_to_the_failed_component(contract: MutationResponseContract, kind: str, component_id: str) -> None:
    plugin_type = {"source": "source", "output": "sink", "node": "transform"}[kind]
    plugin_name, field = ("database", "url") if kind == "output" else ("llm", "api_key")
    refusal = _saved_graph_credential_wiring_contract_failure(
        _empty_state(),
        component_type=kind,
        component_id=component_id,
        plugin_type=plugin_type,
        plugin_name=plugin_name,
        options={field: "literal-test-value"},
    )
    assert refusal is not None and not refusal.success and refusal.data is not None
    repair = contract.admit(success=False, data=refusal.data)
    assert repair is not None
    assert json.dumps(repair.model_dump(mode="json", exclude_unset=True)) == json.dumps(refusal.to_dict()["data"])
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data=refusal.data)
    wrong_component = graph.SET_SOURCE_RESPONSE if kind == "node" else graph.PATCH_NODE_OPTIONS_RESPONSE
    with pytest.raises(FrameworkBugError):
        wrong_component.admit(success=False, data=refusal.data)
    with pytest.raises(FrameworkBugError):
        graph.CHANGE_SUBSTRING_RESPONSE.admit(success=False, data=refusal.data)


_NOTE = {"server_owned_metadata_note": "Server-owned metadata was preserved."}
_KEPT = {"prompt_unchanged_node_ids": ["classifier"], "prompt_unchanged_note": PROMPT_UNCHANGED_NOTE}
_REPLACED = {"superseded_review_ids": ["second", "first"]}
_REVIEW = {"component_id": "classifier", "kind": "vague_term", "user_term": "high"}
_ROUTES = {
    "routing_update": {"id": "classifier", "input": "rows", "on_success": "main", "on_error": None},
    "options_preserved": True,
    "reopened_reviews": [],
    "reopened_review_count": 0,
}
_SPLICE = {
    "already_applied": False,
    "predecessor_id": "source",
    "successor_id": "classifier",
    "inserted_node_id": "clean",
    "derived_connection": "clean_rows",
}
_EDGES = {"replaced_edge_id": "before", "new_edge_id": "after"}
_EDIT = {
    "target": {"kind": "node_option", "node_id": "classifier", "option": "system_prompt"},
    "changed": False,
    "replacement_count": 1,
    "length_chars": 3,
    "size_bytes": 4,
    "sha256": "a" * 64,
}
_NO_CHANGE = {"changed_fields": [], "message": "No field changed: the supplied values match the saved metadata."}


@pytest.mark.parametrize(
    "contract,data",
    [
        (graph.SET_SOURCE_RESPONSE, _NOTE),
        (graph.PATCH_SOURCE_OPTIONS_RESPONSE, _NOTE),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, _NOTE),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, _KEPT),
        (graph.UPSERT_NODE_RESPONSE, _NOTE | _KEPT),
        (graph.UPSERT_NODE_RESPONSE, _REPLACED),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, _NOTE | _REPLACED),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"reopened_reviews": [_REVIEW] * 32, "reopened_review_count": 40}),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE | _EDGES),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE | {"already_applied": True}),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": ["name", "description"]}),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": ["description"]}),
        (graph.SET_METADATA_RESPONSE, _NO_CHANGE),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT),
        (
            graph.CHANGE_SUBSTRING_RESPONSE,
            _EDIT | {"target": {"kind": "prompt_part", "node_id": "classifier", "part_index": 0}, "changed": True},
        ),
    ],
)
def test_frozen_success_round_trips_in_wire_order(contract: MutationResponseContract, data: dict[str, object]) -> None:
    receipt = contract.admit(success=True, data=deep_freeze(data))
    assert receipt is not None
    assert json.dumps(receipt.model_dump(mode="json", exclude_unset=True)) == json.dumps(data)
    assert contract.admit(success=False, data=None) is None
    with pytest.raises(FrameworkBugError):
        contract.admit(success=False, data=deep_freeze(data))
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data=deep_freeze(data | {"extra": "unselected"}))


@pytest.mark.parametrize(
    "contract",
    [graph.SET_SOURCE_RESPONSE, graph.PATCH_SOURCE_OPTIONS_RESPONSE, graph.UPSERT_NODE_RESPONSE, graph.PATCH_NODE_OPTIONS_RESPONSE],
)
def test_optional_notes_are_absent_or_populated(contract: MutationResponseContract) -> None:
    assert contract.admit(success=True, data=None) is None
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data={})


@pytest.mark.parametrize(
    "contract,data",
    [
        (graph.SET_SOURCE_RESPONSE, _KEPT),
        (graph.SET_SOURCE_RESPONSE, {"server_owned_metadata_note": ""}),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, _ROUTES),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, _KEPT | _REPLACED),
        (graph.PATCH_NODE_OPTIONS_RESPONSE, {"prompt_unchanged_node_ids": ["classifier"]}),
        (graph.UPSERT_NODE_RESPONSE, {"prompt_unchanged_note": PROMPT_UNCHANGED_NOTE}),
        (graph.UPSERT_NODE_RESPONSE, _KEPT | {"prompt_unchanged_note": "different"}),
        (graph.UPSERT_NODE_RESPONSE, _KEPT | {"prompt_unchanged_node_ids": ["a", "b"]}),
        (graph.UPSERT_NODE_RESPONSE, {"server_owned_metadata_note": None}),
        (graph.UPSERT_NODE_RESPONSE, {"superseded_review_ids": []}),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"options_preserved": 1}),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"options_preserved": False}),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"reopened_review_count": 1}),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"reopened_review_count": 33, "reopened_reviews": [_REVIEW] * 33}),
        (graph.UPSERT_NODE_RESPONSE, _ROUTES | {"reopened_review_count": 1, "reopened_reviews": [_REVIEW | {"kind": "unknown"}]}),
        (graph.SPLICE_TRANSFORM_RESPONSE, None),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE | {"new_edge_id": "new"}),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE | {"replaced_edge_id": "old"}),
        (graph.SPLICE_TRANSFORM_RESPONSE, _SPLICE | _EDGES | {"already_applied": True}),
        (graph.SET_METADATA_RESPONSE, None),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": []}),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": ["description", "name"]}),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": ["name", "name"]}),
        (graph.SET_METADATA_RESPONSE, _NO_CHANGE | {"changed_fields": ["name"]}),
        (graph.SET_METADATA_RESPONSE, _NO_CHANGE | {"message": "changed"}),
        (graph.SET_METADATA_RESPONSE, {"changed_fields": ["name"], "message": None}),
        (graph.CHANGE_SUBSTRING_RESPONSE, None),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"target": NodeOptionSubstringTarget.model_validate(_EDIT["target"])}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"replacement_count": 0}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"changed": 1}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"size_bytes": -1}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"sha256": "A" * 64}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"target": {"kind": "prompt_part", "node_id": "n", "part_index": -1}}),
        (graph.CHANGE_SUBSTRING_RESPONSE, _EDIT | {"state_id": "revision"}),
    ],
)
def test_wrong_receipt_is_a_producer_error(contract: MutationResponseContract, data: dict[str, object] | None) -> None:
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data=deep_freeze(data))
