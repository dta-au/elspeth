"""Stored review shapes an earlier release wrote and this release refuses.

An earlier release inserted a deployment-required control into the graph and
stored, on the inserted node, a pending ``pipeline_decision`` review whose
user term this release does not register. No current writer stores that
shape. Every reader that meets it in stored data refuses the session as
recorded by an earlier release (``UnregisteredStoredDecisionReviewError``).

The literals below are copied verbatim from what that release wrote; tests
build stored states and event rows from them and must not reshape them.
"""

from __future__ import annotations

import copy
from typing import Any

EARLIER_RELEASE_USER_TERM = "required_control_auto_wired"
EARLIER_RELEASE_NODE_ID = "prompt_shield_auto_1"
EARLIER_RELEASE_PUBLIC_DETAIL = {
    "code": "session_conversation_earlier_release",
    "message": "This session was recorded by an earlier release. Start a new session to continue in this release.",
}

# The stored row, exactly as the earlier release wrote it on an inserted
# prompt_shield control.
_EARLIER_RELEASE_PROMPT_SHIELD_ROW: dict[str, Any] = {
    "accepted_artifact_hash": None,
    "accepted_value": None,
    "draft": (
        "ELSPETH automatically inserted the deployment-required prompt_shield control 'aws_bedrock_prompt_shield' "
        "on the input path of llm node 'assess'. Deployment policy makes this control mandatory on every such path; "
        "acknowledging records that you reviewed the inserted node. Removing it will block the pipeline at the "
        "required-control gate unless an operator relaxes the prompt_shield control mode."
    ),
    "event_id": None,
    "id": "required_control_auto_wired:prompt_shield_auto_1",
    "kind": "pipeline_decision",
    "resolved_prompt_template_hash": None,
    "status": "pending",
    "user_term": "required_control_auto_wired",
}

# The whole stored state the earlier release wrote around that row: an LLM
# step whose input and output paths carry the two inserted controls.
_EARLIER_RELEASE_STATE: dict[str, Any] = {
    "edges": [],
    "metadata": {"description": "", "name": "review"},
    "nodes": [
        {
            "id": "prompt_shield_auto_1",
            "input": "rows",
            "node_type": "transform",
            "on_error": "discard",
            "on_success": "prompt_shield_auto_1_out",
            "options": {
                "fields": ["body", "ticket_id"],
                "interpretation_requirements": [_EARLIER_RELEASE_PROMPT_SHIELD_ROW],
                "profile": "prompt-approved",
                "schema": {"mode": "observed"},
            },
            "plugin": "aws_bedrock_prompt_shield",
        },
        {
            "id": "assess",
            "input": "prompt_shield_auto_1_out",
            "node_type": "transform",
            "on_error": "discard",
            "on_success": "content_safety_auto_1_in",
            "options": {
                "interpretation_requirements": [
                    {
                        "accepted_artifact_hash": None,
                        "accepted_value": "System prompt:\nAssess tickets.\n\nPrompt template:\nAssess {{ row.ticket_id }}: {{ row.body }}.",
                        "draft": "System prompt:\nAssess tickets.\n\nPrompt template:\nAssess {{ row.ticket_id }}: {{ row.body }}.",
                        "event_id": "prompt-accept",
                        "id": "prompt_template_review:assess",
                        "kind": "llm_prompt_template",
                        "resolved_prompt_template_hash": "c02497c9546ffc43d5f5fd3a81c503e8dc71b05392d0ba05d24331944af321d9",
                        "status": "resolved",
                        "user_term": "llm_prompt_template:assess",
                    }
                ],
                "profile": "sonnet",
                "prompt_template": "Assess {{ row.ticket_id }}: {{ row.body }}.",
                "required_input_fields": ["ticket_id", "body"],
                "response_field": "assessment",
                "schema": {"mode": "observed"},
                "system_prompt": "Assess tickets.",
            },
            "plugin": "llm",
        },
        {
            "id": "content_safety_auto_1",
            "input": "content_safety_auto_1_in",
            "node_type": "transform",
            "on_error": "discard",
            "on_success": "assessed",
            "options": {
                "fields": ["assessment"],
                "interpretation_requirements": [
                    {
                        "accepted_artifact_hash": None,
                        "accepted_value": None,
                        "draft": (
                            "ELSPETH automatically inserted the deployment-required content_safety control "
                            "'aws_bedrock_content_safety' on the output path of llm node 'assess'. Deployment policy makes "
                            "this control mandatory on every such path; acknowledging records that you reviewed the inserted "
                            "node. Removing it will block the pipeline at the required-control gate unless an operator "
                            "relaxes the content_safety control mode."
                        ),
                        "event_id": None,
                        "id": "required_control_auto_wired:content_safety_auto_1",
                        "kind": "pipeline_decision",
                        "resolved_prompt_template_hash": None,
                        "status": "pending",
                        "user_term": "required_control_auto_wired",
                    }
                ],
                "profile": "content-approved",
                "schema": {"mode": "observed"},
                "source": "OUTPUT",
            },
            "plugin": "aws_bedrock_content_safety",
        },
    ],
    "outputs": [
        {
            "name": "assessed",
            "on_write_failure": "discard",
            "options": {
                "collision_policy": "auto_increment",
                "format": "json",
                "mode": "write",
                "path": "outputs/a.json",
                "schema": {"mode": "observed"},
            },
            "plugin": "json",
        }
    ],
    "sources": {
        "source": {
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "path": "/data/in.csv",
                "schema": {"fields": ["ticket_id: str", "body: str"], "guaranteed_fields": ["ticket_id", "body"], "mode": "flexible"},
            },
            "plugin": "csv",
        }
    },
    "version": 5,
}


def earlier_release_row() -> dict[str, Any]:
    """A fresh copy of the stored prompt_shield review row."""
    return copy.deepcopy(_EARLIER_RELEASE_PROMPT_SHIELD_ROW)


def earlier_release_state_dict() -> dict[str, Any]:
    """A fresh copy of the whole stored state (``CompositionState.to_dict`` shape)."""
    return copy.deepcopy(_EARLIER_RELEASE_STATE)


def earlier_release_node() -> dict[str, Any]:
    """A fresh copy of the stored prompt_shield node that carries the row."""
    return copy.deepcopy(_EARLIER_RELEASE_STATE["nodes"][0])


def assert_checkpoint_integrity_body(body: dict[str, Any], *, graph: bool = False) -> None:
    """Only the public verification failure and correlation ID can leave the reader."""
    assert type(body["request_id"]) is str and body["request_id"]
    assert body == {
        "error_type": "audit_integrity_error",
        "detail": (
            "This saved graph cannot be opened. Revert to a usable checkpoint or start an empty draft. Your session history will be kept."
            if graph
            else "ELSPETH stopped before replying because it could not verify this session's audit trail."
        ),
        "diagnostic": "no_failed_turn_metadata",
        "reason": "stored_graph_unavailable" if graph else "originated outside compose-loop annotation scope",
        "request_id": body["request_id"],
    }
