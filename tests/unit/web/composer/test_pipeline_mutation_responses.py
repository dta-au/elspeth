"""The set_pipeline receipt keeps candidate details separate from loop feedback."""

import json
from pathlib import Path

import pytest

from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.composer.tools._common import (
    _ECHOED_REVIEW_METADATA_NOTE,
    ToolResult,
    _candidate_credential_wiring_contract_failure,
    _merged_component_rejection_result,
)
from elspeth.web.composer.tools.mutation_responses import PROMPT_UNCHANGED_NOTE
from elspeth.web.composer.tools.pipeline_responses import SET_PIPELINE_RESPONSE
from tests.unit.web.composer._helpers import _empty_state
from tests.unit.web.composer.test_inline_prompt_limit import _mixed_prompt_call, _run_mixed_prompt
from tests.unit.web.composer.test_set_pipeline_candidate import _structured_llm_args

_SOURCE = {
    "blob_id": "1edeadf3-385f-4393-98d7-b1dbb56fa7ab",
    "filename": "rows.csv",
    "mime_type": "text/csv",
    "size_bytes": 10,
    "content_hash": "0123456789abcdef" * 4,
}
_KEPT = {"prompt_unchanged_node_ids": ["kept"], "prompt_unchanged_note": PROMPT_UNCHANGED_NOTE}


def _check_receipt(result: ToolResult) -> None:
    before = json.dumps(result.to_dict())
    admitted = SET_PIPELINE_RESPONSE.admit(success=result.success, data=result.data)
    assert admitted is not None
    assert json.dumps(admitted.model_dump(mode="json", exclude_unset=True)) == json.dumps(result.to_dict()["data"])
    assert json.dumps(result.to_dict()) == before


@pytest.mark.parametrize("success", [True, False])
def test_no_data_stays_absent(success: bool) -> None:
    assert SET_PIPELINE_RESPONSE.admit(success=success, data=None) is None


@pytest.mark.parametrize("inline_source", [False, True])
def test_prompt_custody_preserves_empty_and_inline_receipts(tmp_path: Path, inline_source: bool) -> None:
    engine, session_id, args, context = _mixed_prompt_call(tmp_path)
    try:
        if not inline_source:
            args["source"] = _structured_llm_args(tmp_path)["source"]
            args["source"]["options"]["path"] = str(tmp_path / "blobs" / session_id / "input.csv")
        result = _run_mixed_prompt(engine, session_id, args, context, quota=5_000)
        assert result.success, result.validation.errors
        assert list(result.to_dict()["data"]) == (["inline_blob"] if inline_source else [])
        _check_receipt(result)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "data",
    [
        {"source_blob": _SOURCE},
        _KEPT,
        {
            "source_blob": _SOURCE,
            "server_owned_metadata_note": _ECHOED_REVIEW_METADATA_NOTE,
            "superseded_review_ids": ["r1", "r2"],
            **_KEPT,
        },
    ],
)
def test_sparse_metadata_round_trips_in_producer_order(data: dict[str, object]) -> None:
    state = _empty_state()
    result = ToolResult(success=True, updated_state=state, validation=state.validate(), affected_nodes=(), data=data)
    _check_receipt(result)


@pytest.mark.parametrize("digest", [None, "a" * 63, "a" * 65, "a" * 63 + "g", "a" * 63 + "B"])
@pytest.mark.parametrize("key", ["source_blob", "inline_blob"])
def test_pipeline_blob_receipts_require_lowercase_sha256(key: str, digest: str | None) -> None:
    payload = {**_SOURCE, "content_hash": digest}
    if key == "inline_blob":
        payload["originated_in"] = "this_tool_call"
    with pytest.raises(FrameworkBugError):
        SET_PIPELINE_RESPONSE.admit(success=True, data={key: payload})


@pytest.mark.parametrize("withheld", [0, 2])
def test_credential_repair_can_accompany_truncation(withheld: int) -> None:
    rejection = _candidate_credential_wiring_contract_failure(
        _empty_state(), component_id="source:orders", component_type="source", options={"api_key": "literal-for-test"}
    )
    assert rejection is not None and not rejection.success
    result = _merged_component_rejection_result((rejection,), components_withheld=withheld)
    _check_receipt(result)
    with pytest.raises(FrameworkBugError):
        SET_PIPELINE_RESPONSE.admit(success=True, data=result.data)


def test_truncation_without_credential_repair() -> None:
    data = {"components_withheld": 2}
    admitted = SET_PIPELINE_RESPONSE.admit(success=False, data=data)
    assert admitted is not None and admitted.model_dump(exclude_unset=True) == data


@pytest.mark.parametrize(
    "data",
    [
        {"server_owned_metadata_note": None},
        {"prompt_unchanged_node_ids": ["kept"]},
        {"prompt_unchanged_note": PROMPT_UNCHANGED_NOTE},
        {**_KEPT, "prompt_unchanged_note": "different"},
        {**_KEPT, "prompt_unchanged_node_ids": []},
        {"superseded_review_ids": []},
        {"superseded_review_ids": [False]},
        {"components_withheld": 1},
        {"source_blob": {**_SOURCE, "storage_path": "extra"}},
        {"inline_blob": _SOURCE},
        {"source_blob": _SOURCE, "inline_blob": {**_SOURCE, "content_hash": "a" * 64, "originated_in": "this_tool_call"}},
        {"status": "APPROVAL_REQUIRED"},
    ],
)
def test_unowned_receipt_is_refused(data: dict[str, object]) -> None:
    with pytest.raises(FrameworkBugError):
        SET_PIPELINE_RESPONSE.admit(success=True, data=data)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"components_withheld": True},
        {"components_withheld": 0},
        {"components_withheld": -1},
        {"components_withheld": 1, "credential_fields": ["api_key"]},
        {"repair": {}},
        _KEPT,
        {"status": "PREVALIDATION_REJECTED"},
    ],
)
def test_unowned_rejection_is_refused(data: dict[str, object]) -> None:
    with pytest.raises(FrameworkBugError):
        SET_PIPELINE_RESPONSE.admit(success=False, data=data)
