"""Producer-side contracts for blob mutations, reports and secret wiring."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_freeze
from elspeth.web.composer.tools.blob_mutation_responses import (
    CREATE_BLOB_RESPONSE,
    DELETE_BLOB_RESPONSE,
    REPORT_COMPOSER_BUG_RESPONSE,
    SET_SOURCE_FROM_BLOB_RESPONSE,
    SET_SOURCE_FROM_BLOBS_RESPONSE,
    UPDATE_BLOB_RESPONSE,
    WIRE_BLOB_INLINE_REF_RESPONSE,
    WIRE_SECRET_REF_RESPONSE,
    CreatedBlob,
    ReadyBlob,
)
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from tests.unit.web.composer import test_blob_inline_tools as inline

blob_env = inline.blob_env

_BLOB = {
    "blob_id": "2ba4cb31-12d8-443e-a83b-43241dce5b25",
    "filename": "first.csv",
    "mime_type": "text/csv",
    "size_bytes": 0,
    "content_hash": "a" * 64,
}
_OTHER = {**_BLOB, "blob_id": "05f01d28-6b41-41e9-8d17-75b427084d93", "filename": "other.csv", "size_bytes": 9, "content_hash": "b" * 64}
_CREATED = {**_BLOB, "originated_in": "this_tool_call"}
_DELETED = {"blob_id": _BLOB["blob_id"], "deleted": True}
_REPORT = {"blob_id": _BLOB["blob_id"], "filename": "report.json", "status": "suspected_unverified"}
_INLINE = {"field_path": "nodes[0].options.prompt_template", "filename": "prompt.txt"}
_NOTE = {"server_owned_metadata_note": "Kept the stored metadata."}


@pytest.mark.parametrize(
    "contract,data",
    [
        (CREATE_BLOB_RESPONSE, _CREATED),
        (UPDATE_BLOB_RESPONSE, _BLOB),
        (DELETE_BLOB_RESPONSE, _DELETED),
        (REPORT_COMPOSER_BUG_RESPONSE, _REPORT),
        (SET_SOURCE_FROM_BLOB_RESPONSE, {"source_blob": _BLOB}),
        (SET_SOURCE_FROM_BLOB_RESPONSE, {**_NOTE, "source_blob": _BLOB}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {"source_blobs": [_BLOB]}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {**_NOTE, "source_blobs": [_OTHER, _BLOB]}),
        (WIRE_BLOB_INLINE_REF_RESPONSE, _INLINE),
        (WIRE_BLOB_INLINE_REF_RESPONSE, {**_INLINE, "superseded_review_ids": ["z", "a"]}),
    ],
)
def test_blob_payload_preserves_wire_order_and_requires_success_data(contract: MutationResponseContract, data: dict[str, object]) -> None:
    admitted = contract.admit(success=True, data=deep_freeze(data))
    assert admitted is not None
    assert json.dumps(admitted.model_dump(mode="json", exclude_unset=True)) == json.dumps(data)
    assert contract.admit(success=False, data=None) is None
    with pytest.raises(FrameworkBugError):
        contract.admit(success=False, data=deep_freeze(data))
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data=None)
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data={**data, "unexpected": True})


@pytest.mark.parametrize("success", [True, False])
def test_secret_wiring_never_has_handler_data(success: bool) -> None:
    assert WIRE_SECRET_REF_RESPONSE.admit(success=success, data=None) is None
    for payload in ({}, {"name": "example"}, _INLINE):
        with pytest.raises(FrameworkBugError):
            WIRE_SECRET_REF_RESPONSE.admit(success=success, data=payload)


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_inline_marker_order_and_notes_without_reviews(blob_env: dict[str, Any], encoding: str) -> None:
    blob = inline._create_blob(blob_env, content="inline replacement")
    assert blob.success, blob.to_dict()
    path = "source.options.schema.description"
    result = inline.execute_tool(
        "wire_blob_inline_ref",
        {"field_path": path, "blob_id": blob.data["blob_id"], "encoding": encoding},
        inline._inline_ref_state(),
        inline._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
    )
    assert result.success, result.to_dict()
    marker = result.updated_state.sources["source"].options["schema"]["description"]
    expected = [("blob_ref", blob.data["blob_id"]), ("mode", "inline_content"), ("sha256", blob.data["content_hash"])]
    if encoding == "latin-1":
        expected.append(("encoding", "latin-1"))
    assert list(marker.items()) == expected
    assert result.data == {"field_path": path, "filename": "prompt.txt"}


def test_plural_binding_detaches_its_ordered_receipts_from_both_wire_copies() -> None:
    source_blobs = [dict(_OTHER), dict(_BLOB)]
    admitted = SET_SOURCE_FROM_BLOBS_RESPONSE.admit(success=True, data={"source_blobs": source_blobs})
    assert admitted is not None
    source_blobs[0].clear()
    source_blobs.reverse()
    projected = admitted.model_dump(mode="json", exclude_unset=True)
    assert projected == {"source_blobs": [_OTHER, _BLOB]}
    projected["source_blobs"][0].clear()
    assert admitted.model_dump(mode="json", exclude_unset=True) == {"source_blobs": [_OTHER, _BLOB]}


def test_ready_blob_requires_a_hash_field() -> None:
    assert CREATE_BLOB_RESPONSE.admit(success=True, data=_CREATED) == CreatedBlob.model_validate(_CREATED)
    assert UPDATE_BLOB_RESPONSE.admit(success=True, data=_BLOB) == ReadyBlob.model_validate(_BLOB)
    missing = dict(_BLOB)
    del missing["content_hash"]
    with pytest.raises(FrameworkBugError):
        SET_SOURCE_FROM_BLOB_RESPONSE.admit(success=True, data={"source_blob": missing})


@pytest.mark.parametrize("digest", [None, "b" * 63, "b" * 65, "b" * 63 + "g", "b" * 63 + "A"])
def test_ready_blob_handlers_require_lowercase_sha256(digest: str | None) -> None:
    blob = {**_BLOB, "content_hash": digest}
    with pytest.raises(FrameworkBugError):
        CREATE_BLOB_RESPONSE.admit(success=True, data={**blob, "originated_in": "this_tool_call"})
    with pytest.raises(FrameworkBugError):
        UPDATE_BLOB_RESPONSE.admit(success=True, data=blob)
    with pytest.raises(FrameworkBugError):
        SET_SOURCE_FROM_BLOB_RESPONSE.admit(success=True, data={"source_blob": blob})
    with pytest.raises(FrameworkBugError):
        SET_SOURCE_FROM_BLOBS_RESPONSE.admit(success=True, data={"source_blobs": [blob]})


@pytest.mark.parametrize(
    "contract,data",
    [
        (CREATE_BLOB_RESPONSE, _BLOB),
        (CREATE_BLOB_RESPONSE, {**_CREATED, "originated_in": "prior_call"}),
        (UPDATE_BLOB_RESPONSE, _CREATED),
        (UPDATE_BLOB_RESPONSE, {**_BLOB, "size_bytes": True}),
        (UPDATE_BLOB_RESPONSE, {**_BLOB, "size_bytes": -1}),
        (UPDATE_BLOB_RESPONSE, {**_BLOB, "size_bytes": "9"}),
        (DELETE_BLOB_RESPONSE, {**_DELETED, "deleted": False}),
        (DELETE_BLOB_RESPONSE, {**_DELETED, "deleted": 1}),
        (REPORT_COMPOSER_BUG_RESPONSE, {**_REPORT, "status": "confirmed"}),
        (REPORT_COMPOSER_BUG_RESPONSE, {**_REPORT, "summary": "not echoed"}),
        (SET_SOURCE_FROM_BLOB_RESPONSE, {"source_blob": _CREATED}),
        (SET_SOURCE_FROM_BLOB_RESPONSE, {"source_blob": _BLOB, "server_owned_metadata_note": None}),
        (SET_SOURCE_FROM_BLOB_RESPONSE, {"source_blob": {**_BLOB, "storage_path": "not echoed"}}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {"source_blob": _BLOB}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {"source_blobs": []}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {"source_blobs": [_BLOB, {**_OTHER, "blob_id": _BLOB["blob_id"]}]}),
        (SET_SOURCE_FROM_BLOBS_RESPONSE, {"source_blobs": [_BLOB, {**_OTHER, "content_hash": _BLOB["content_hash"]}]}),
        (WIRE_BLOB_INLINE_REF_RESPONSE, {**_INLINE, "superseded_review_ids": []}),
        (WIRE_BLOB_INLINE_REF_RESPONSE, {**_INLINE, "superseded_review_ids": None}),
        (WIRE_BLOB_INLINE_REF_RESPONSE, {**_INLINE, "superseded_review_ids": ["ok", 1]}),
    ],
)
def test_reject_malformed_blob_receipt(contract: MutationResponseContract, data: dict[str, object]) -> None:
    with pytest.raises(FrameworkBugError):
        contract.admit(success=True, data=deep_freeze(data))
