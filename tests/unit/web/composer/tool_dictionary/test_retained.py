import json
from dataclasses import fields

import pytest
from fastapi import APIRouter, Body, Cookie, Depends, Header
from sqlalchemy import create_engine

from elspeth.web.composer import pipeline_planner
from elspeth.web.composer.planner_authoring_aids import PlannerPluginContract
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.blobs import WireBlobInlineRefArgumentsModel, _execute_wire_blob_inline_ref
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.sessions.schemas import AcceptProposalRequest
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.tool_dictionary import facts
from tests.unit.web.composer.tool_dictionary.drafts import complete
from tests.unit.web.composer.tool_dictionary.observations import ReturnedObservation


def test_format_refusal_from_the_blob_handler() -> None:
    args = {"field_path": "source.options.text", "blob_id": "other"}
    engine = create_engine("sqlite://")
    try:
        state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
        result = _execute_wire_blob_inline_ref(
            WireBlobInlineRefArgumentsModel.model_validate(args), state, _context(session_engine=engine, session_id="sample")
        )
    finally:
        engine.dispose()
    members = json.loads(ReturnedObservation(result).members_json)
    assert members["validation"]["errors"][0]["error_code"] == "inline_blob_id_invalid"


@pytest.mark.parametrize("place", ["known", "path", "dependency", "alias", "scalar", "query", "cookie", "header"])
def test_accept_request_includes_dependency_and_public_names(monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    router = APIRouter()

    def query(arguments: str) -> None:
        pass

    def aliased(draft_hash: str = Header(alias="arguments")) -> None:
        pass

    def accept(session_id: str, proposal_id: str, body: AcceptProposalRequest | None = None) -> None:
        pass

    def extra(session_id: str, proposal_id: str, arguments: str, body: AcceptProposalRequest | None = None) -> None:
        pass

    def scalar(session_id: str, proposal_id: str, draft_hash: str | None = Body(None)) -> None:
        pass

    def cookie(session_id: str, proposal_id: str, arguments: str = Cookie(), body: AcceptProposalRequest | None = None) -> None:
        pass

    def header(session_id: str, proposal_id: str, arguments: str = Header(), body: AcceptProposalRequest | None = None) -> None:
        pass

    deps = {"dependency": [Depends(query)], "alias": [Depends(aliased)]}
    path = "/{session_id}" + ("/{arguments}" if place == "path" else "") + "/proposals/{proposal_id}/accept"
    router.post(path, dependencies=deps.get(place, []))(
        {"path": extra, "query": extra, "cookie": cookie, "header": header, "scalar": scalar}.get(place, accept)
    )
    monkeypatch.setattr(facts.proposals, "router", router)
    assert (facts.accept_request_fields() == (("body", "draft_hash"), ("path", "proposal_id"), ("path", "session_id"))) is (
        place == "known"
    )


def test_planner_schema_matches_the_projection_of_the_full_record() -> None:
    state = complete()
    result = ToolResult(
        success=True,
        updated_state=state,
        validation=state.validate(),
        affected_nodes=(),
        data=create_catalog_service().get_schema("source", "csv"),
    )
    call = pipeline_planner._ParsedToolCall("schema", "get_plugin_schema", "{}", ReceivedToolArguments({}))
    compact = json.loads(pipeline_planner._serialize_provider_discovery_result(call=call, result=result))
    admitted = pipeline_planner.admit_discovery_result("get_plugin_schema", result)
    full = json.loads(pipeline_planner.serialize_admitted_discovery_result(admitted))
    assert "plugin_id" in compact["data"] and "plugin_id" not in full["data"]
    assert set(compact["data"]) == {field.name for field in fields(PlannerPluginContract)}
    assert "schema_hash" not in full["data"]
    assert pipeline_planner._AuditedDiscoveryResult(result, admitted).to_dict()["data"] == full["data"]
