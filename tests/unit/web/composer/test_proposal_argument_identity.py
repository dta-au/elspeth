"""A pending proposal survives an upgrade only while its tool reads the stored arguments the same way."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, get_args

import pytest
from pydantic import BaseModel

from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.admitted_arguments import project_admitted_arguments
from elspeth.web.composer.tools.discovery import is_proposal_eligible_tool

_BLOB = "00000000-0000-4000-8000-000000000001"
_SOURCE = {"plugin": "csv", "on_success": "rows", "options": {}, "on_validation_failure": "discard"}
_TRIGGER = {"count": 2}

# The smallest calls that use every nested argument model. Optional fields are left
# out, so that a changed default or an added field changes the digest.
_CALLS: dict[str, tuple[dict[str, Any], ...]] = {
    "change_substring": (
        {
            "target": {"kind": "node_option", "node_id": "step", "option": "system_prompt"},
            "expected_sha256": "a" * 64,
            "expected_state_id": "state-1",
            "edits": [{"old": "one", "replacement": "two", "replace_all": False}],
        },
        {
            "target": {"kind": "prompt_part", "node_id": "step", "part_index": 0},
            "expected_sha256": "a" * 64,
            "expected_state_id": "state-1",
            "edits": [{"old": "one", "replacement": "two", "replace_all": False}],
        },
    ),
    "clear_source": ({},),
    "delete_blob": ({"blob_id": _BLOB},),
    "patch_node_options": ({"node_id": "step", "patch": {}},),
    "patch_output_options": ({"sink_name": "main", "patch": {}},),
    "patch_source_options": ({"patch": {}},),
    "remove_edge": ({"id": "edge"},),
    "remove_node": ({"id": "step"},),
    "remove_output": ({"sink_name": "main"},),
    "set_metadata": ({"patch": {"name": "Named"}},),
    "set_output": ({"sink_name": "main", "plugin": "json", "options": {}},),
    "set_pipeline": (
        {
            "source": {**_SOURCE, "inline_blob": {"filename": "in.csv", "mime_type": "text/csv", "content": "a\n1\n"}},
            "nodes": [],
            "edges": [],
            "outputs": [],
        },
        {
            "sources": {"rows": _SOURCE},
            "nodes": [{"id": "step", "node_type": "aggregation", "input": "rows", "trigger": _TRIGGER}],
            "edges": [{"id": "edge", "from_node": "source", "to_node": "step", "edge_type": "on_success"}],
            "outputs": [{"sink_name": "main", "plugin": "json", "options": {}, "on_write_failure": "discard"}],
            "metadata": {},
        },
    ),
    "set_source": (_SOURCE,),
    "set_source_from_blob": ({"blob_id": _BLOB, "on_success": "rows"},),
    "set_source_from_blobs": ({"blob_ids": [_BLOB], "on_success": "rows"},),
    "splice_transform": (
        {"predecessor_id": "before", "successor_id": "after", "node": {"id": "step", "plugin": "passthrough", "options": {}}},
    ),
    "update_blob": ({"blob_id": _BLOB, "content": "text"},),
    "upsert_edge": ({"id": "edge", "from_node": "before", "to_node": "after", "edge_type": "on_success"},),
    "upsert_node": ({"id": "step", "node_type": "aggregation", "input": "rows", "trigger": _TRIGGER},),
    "wire_blob_inline_ref": ({"blob_id": _BLOB, "field_path": "source.options.prompt"},),
    "wire_secret_ref": ({"name": "TOKEN", "target": "source", "option_key": "api_key"},),
}

_PINNED: dict[str, str] = {
    "change_substring": "a66e3aba4acb04c1b3a403fa80a07c6055ab3c63aab95c4f47db33db9a4f4949",
    "clear_source": "242ea243e1468ea1f55e18528d4715235e3a7843135b9d63a1c6fb0245e78c27",
    "delete_blob": "4cd5c312b5e915c885484fd55f232926ad96641654cd5fc818137753ce52b997",
    "patch_node_options": "8b6892841238ff26fe305443c7d2332daa1086b62966ff3a4a85819904b10dcc",
    "patch_output_options": "752a56c2b0226d1bdf54ac4bcff379a643f391c8b9d4cbc6b08c1bd2e36b6de7",
    "patch_source_options": "b4a1e893ce0dd8e937abbaeda191282e335817213efe90757c2a367cb46fa3a3",
    "remove_edge": "259a9ca40899586baa414a714b3dd773e8e451fbbdfb529ab50cbc63f0621ea5",
    "remove_node": "e0bbc42b8bbd32fdc28479e16c98a192beba2d35cd6394da7adb7201cde0e2ba",
    "remove_output": "372fa964f7ea5fb68968105b1e5245aa15457cf345a39384f3a35d71ed8e6596",
    "set_metadata": "87558db442c8638c59ca507a873d3c72827aef2d7dc8dda21cd03b93d15242ee",
    "set_output": "c99f1c1e9a0fbc6de40b5896e81fb836182000f5b8a859cb47add90c2c253d80",
    "set_pipeline": "751b806bbed2c32ad219a83c963f05217805e154b1264153916ba65cddb75c62",
    "set_source": "9fc9628a811217a87e3eb0ae4a4cc5a4c07f7137a29ec2f473a95651e4d57a80",
    "set_source_from_blob": "4401e2e5d762ea5b2c8365b1d909e46ca6d75e425177887cddfe82eedf70dd7b",
    "set_source_from_blobs": "e48f18a539e9e6f806d1bb29a849c39f400746163a1a9966b4cfd490407aca75",
    "splice_transform": "56f50c8d6aa94a5a79c877d9e0d4ec3b37f081c9878977b0af791163729c4b65",
    "update_blob": "441ac89fae4226c31110780fa365c328259fd946efe3d33b78a7311d51ad0cd2",
    "upsert_edge": "7125976122a117514179f617698fe615f50cafa8758484637937c7eecfbc4490",
    "upsert_node": "57140bc47d44be14d6569d38f7f1aca8a6386623f43c03f8fa61d286c9611ec2",
    "wire_blob_inline_ref": "6b0ac3ee5a1648f864e1aa0059d9aa5fc8af32f19d8dd0bd8ef6e665078e4b66",
    "wire_secret_ref": "a82d6901ae6babe22c5cba811711362b8ead248f5c0c522076e7de7240ef84fa",
}

_REFUSED = "will be refused with proposal_from_earlier_version and must be asked for again"
# A pipeline is stored whole after preparation and is not compared with what the model sent.
_REINTERPRETED = "will be accepted with the new reading"
_CHANGED = (
    "{tool} now reads the same stored arguments differently. Pending {tool} proposals from earlier builds {effect}. "
    "Say so in the upgrade notes in CHANGELOG.md (the Sessions epoch entry), then pin {digest}."
)


def _models(annotation: Any) -> Iterator[type[BaseModel]]:
    """Name every argument model an annotation can hold."""
    pending, seen = [annotation], set()
    while pending:
        item = pending.pop()
        if isinstance(item, type) and issubclass(item, BaseModel):
            if item not in seen:
                seen.add(item)
                yield item
                pending.extend(field.annotation for field in item.model_fields.values())
        else:
            pending.extend(get_args(item))


def _used(value: object) -> Iterator[type[BaseModel]]:
    if isinstance(value, BaseModel):
        yield type(value)
        for _name, item in value:
            yield from _used(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _used(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _used(item)


def test_every_proposal_eligible_tool_and_argument_model_is_pinned() -> None:
    assert _CALLS.keys() == _PINNED.keys() == {name for name in _DECLARATIONS_BY_NAME if is_proposal_eligible_tool(name)}
    for tool, calls in _CALLS.items():
        model = _DECLARATIONS_BY_NAME[tool].binding.model
        used = {item for call in calls for item in _used(model.model_validate(call))}
        assert used == set(_models(model)), tool


@pytest.mark.parametrize("tool", sorted(_CALLS))
def test_a_proposal_eligible_tool_keeps_the_identity_of_its_stored_arguments(tool: str) -> None:
    model = _DECLARATIONS_BY_NAME[tool].binding.model
    digest = stable_hash([project_admitted_arguments(model.model_validate(call)).to_dict() for call in _CALLS[tool]])
    assert digest == _PINNED[tool], _CHANGED.format(tool=tool, digest=digest, effect=_REINTERPRETED if tool == "set_pipeline" else _REFUSED)
