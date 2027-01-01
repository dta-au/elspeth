"""Pin the rendered bytes of selected representative internal advisor request shapes.

Each shape is built by hand to mirror what the tool and checkpoint producers
build. The pins are the provider message and the prompt-guard parts of each
shape, recorded with the owned request record; they catch later drift in the
renderers. They do not by themselves show equivalence with an earlier form.
"""

from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.web.composer.advisor_abandonment import AdvisorAbandonmentReview
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner
from elspeth.web.composer.advisor_context import (
    AdvisorContextRequest,
    AdvisorSummaryParts,
    _render_schema_for_advisor,
    advisor_user_content_parts,
    build_advisor_user_message,
)
from elspeth.web.composer.advisor_policy import _ADVISOR_VERDICT_FORMAT_REPROMPT, advisor_request_with_format_reprompt
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.turn_effects import AdvisorPublicationReview

_SUMMARY = "Node A -> B"
_PARTS = AdvisorSummaryParts((PromptGuardContentPart(_SUMMARY),))
_SHAPES = (
    "tool_plain",
    "tool_transcript",
    "tool_abandonment",
    "early_plain",
    "early_transcript",
    "end_review",
    "end_transcript",
    "end_plain",
    "retry_format",
)


def _shape(name: str) -> AdvisorContextRequest:
    """Mirror the requests ``_call_advisor_for_tool`` and ``_build_checkpoint_arguments`` build."""
    transcript = AdvisorTranscriptOwner(request="Build the requested graph").snapshot()
    if name.startswith("tool_"):
        arguments = AdvisorContextRequest(
            trigger="cannot_complete" if name == "tool_abandonment" else "proactive_security_safety",
            problem_summary="Check the draft",
            recent_errors=("Missing input",),
            attempted_actions=("Inspected schema",),
            schema_excerpt=_SUMMARY,
        )
        if name != "tool_plain":
            arguments = replace(arguments, advisor_transcript=transcript)
        if name == "tool_abandonment":
            arguments = replace(
                arguments,
                abandonment_context=AdvisorAbandonmentReview(
                    binding="binding",
                    request_scope=(None, None, "Build the requested graph"),
                    request_hash="request",
                    graph_hash="graph",
                    policy_hash="policy",
                    registration_revision=0,
                    records=(),
                ),
            )
        return arguments

    arguments = AdvisorContextRequest(
        trigger="deterministic_early_checkpoint" if name.startswith("early_") else "deterministic_end_checkpoint",
        problem_summary="Review the supplied graph evidence",
        recent_errors=("Prior finding",) if name == "retry_format" else (),
        attempted_actions=("Updated graph",) if name == "retry_format" else (),
        schema_excerpt=_SUMMARY,
    )
    if name in {"early_transcript", "end_transcript"}:
        arguments = replace(arguments, advisor_transcript=transcript)
    if name == "end_review":
        payload = json.dumps({"current_request": "Build the requested graph", "candidate_reply": "Done"})
        arguments = replace(arguments, publication_review=AdvisorPublicationReview("binding", "repair", payload, payload))
    arguments = replace(arguments, summary_parts=_PARTS)
    if name == "retry_format":
        arguments = replace(
            arguments,
            problem_summary=(
                f"{arguments.problem_summary} {_ADVISOR_VERDICT_FORMAT_REPROMPT}"
                " END requires all six fields, including publication_verdict=ADMIT|WITHHOLD. "
                "WITHHOLD requires nonempty findings even when graph verdict is CLEAN."
            ),
        )
    return arguments


@pytest.mark.parametrize("shape", _SHAPES)
def test_advisor_request_shape_bytes(shape: str) -> None:
    arguments = _shape(shape)
    message = build_advisor_user_message(arguments)
    parts = advisor_user_content_parts(arguments)
    part_pairs = [(part.text, part.inspection_text) for part in parts]
    part_bytes = json.dumps(part_pairs, ensure_ascii=False, separators=(",", ":")).encode()
    assert "".join(part.text for part in parts) == message
    assert hashlib.sha256(message.encode()).hexdigest() == _PINNED[shape][0]
    assert hashlib.sha256(part_bytes).hexdigest() == _PINNED[shape][1]


_PINNED = {
    "tool_plain": (
        "510b62555a79c15dba69b4c383434c5bc6bc3292a8e5ea3ac540a9f9c2c684a3",
        "83c26043b69f5b9a93775497dba02492592f3a5463b97fcb9ed3fb7d5bf986bd",
    ),
    "tool_transcript": (
        "91277e3ebc7561d7cc5929b72572b78d6fd6dbf21e0611b2e9f87ae2c3c838b6",
        "aa26e06e08c35455c30c3a77b172fa1a8efd8c83cebccaff46399fbfccaa8757",
    ),
    "tool_abandonment": (
        "38e75cf040023d40586340f9a36cf9d6c3523e833d4100872329338d4ca3f7d2",
        "f235db8eb19a9f893defa3d711c4c1165a2dfd12637c487590f414bc3eb8a365",
    ),
    "early_plain": (
        "943a82f348b2bcc2d596ddf9b8e233956076b19a78839ff46902ddb413670fc8",
        "6c2500bd50c5d2849a5ff78e820ca836ce33fa0f7f68e6ab0c053dcc7e6e7803",
    ),
    "early_transcript": (
        "5f1f9aa39da16f9bcaebbf09fca5a66a9906deefe199d4e2f674fccb0ca415d9",
        "a294cda87fd484aa72afd223ed210a89b6546ac14c10a78d7b259b072c805ab9",
    ),
    "end_review": (
        "0d3736361061e9ea8a317be5db369ad511216a985d11538e72b8e1df3d05b0ab",
        "c6e088916b6f772815498785041756e348fb3eaaeef14ff6de292767636e2f16",
    ),
    "end_transcript": (
        "0e5effc266d5227db225fe62cd0e82b5861baa8339620e3815330d2d25ba0b64",
        "e48512dbe71d36e998f7229b70bc9a057fe396970db40585b70dfedd86ec1472",
    ),
    "end_plain": (
        "fce4a5ccd2db79583715567676b97f207d8d80b570bb55ab182afd0ec1f80625",
        "3b8c66f77a9e80a92724042a723fe151f3fceaab6287444de330162f7d237ce8",
    ),
    "retry_format": (
        "2ff076bd8ec10a744bbc44155a4bd53a12c76f26cdde2a709dd2749448e8fd6c",
        "555148231e4d5f3e7c15f71c6ce898f178c9f8a4e864431f2df096cf7da82ca3",
    ),
}


def test_internal_request_has_one_frozen_owned_shape() -> None:
    from elspeth.web.composer.advisor_context import AdvisorContextRequest

    request = AdvisorContextRequest(
        trigger="deterministic_early_checkpoint",
        problem_summary="Review",
        recent_errors=(),
        attempted_actions=(),
    )
    with pytest.raises(FrozenInstanceError):
        request.problem_summary = "Changed"


def test_retry_copy_matches_the_pinned_retry_shape() -> None:
    pinned = _shape("retry_format")
    original = replace(pinned, problem_summary="Review the supplied graph evidence")
    assert advisor_request_with_format_reprompt(original, schema_valid=False) == pinned


def test_end_retry_suffix_has_one_owner() -> None:
    composer = Path(__file__).resolve().parents[4] / "src" / "elspeth" / "web" / "composer"

    def suffix_literals(path: Path) -> list[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "all six fields" in node.value
        ]

    assert suffix_literals(composer / "advisor_policy.py") == [
        " END requires all six fields, including publication_verdict=ADMIT|WITHHOLD. "
        "WITHHOLD requires nonempty findings even when graph verdict is CLEAN."
    ]
    assert suffix_literals(composer / "advisor_checkpoint.py") == []


def test_end_producer_retains_publication_review() -> None:
    owner = object.__new__(AdvisorCheckpointOwner)
    owner._settings = SimpleNamespace(composer_advisor_max_prompt_tokens=5_000)
    state = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    payload = json.dumps({"current_request": "Build the requested graph"})
    review = AdvisorPublicationReview("binding", "repair", payload, payload)
    request = owner._build_checkpoint_arguments(phase="end", state=state, publication_review=review)
    assert request.publication_review is review


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (
            {"mode": "fixed", "fields": ["a: str", "b: int?"], "guaranteed_fields": ["a"], "required_fields": ["a"], "audit_fields": ["b"]},
            '{"mode":"fixed","fields":[{"name":"a","type":"str","required":true,"nullable":false},'
            '{"name":"b","type":"int","required":false,"nullable":true}],'
            '"guaranteed_fields":["a"],"required_fields":["a"],"audit_fields":["b"]}',
        ),
        (
            {"mode": "flexible", "fields": [{"name": "a", "type": "float", "required": True, "nullable": True}]},
            '{"mode":"flexible","fields":[{"name":"a","type":"float","required":true,"nullable":true}]}',
        ),
        ({"mode": "observed", "guaranteed_fields": []}, '{"mode":"observed","fields":null,"guaranteed_fields":[]}'),
        (
            {"mode": "observed", "required_fields": ["a"], "audit_fields": ["b"]},
            '{"mode":"observed","fields":null,"required_fields":["a"],"audit_fields":["b"]}',
        ),
    ],
)
def test_schema_text_for_the_advisor_does_not_follow_the_audit_form(monkeypatch, raw, text) -> None:
    """A key added to the audit form must not reach the advisor by itself."""
    for owner in (SchemaConfig, FieldDefinition):
        audit_form = owner.to_dict
        monkeypatch.setattr(owner, "to_dict", lambda self, audit_form=audit_form: {**audit_form(self), "added_for_audit": 1})
    assert _render_schema_for_advisor(raw) == text


@pytest.mark.parametrize("raw", [{"mode": "fixed"}, "mode: observed"], ids=["malformed", "not-a-mapping"])
def test_schema_the_parser_refuses_gives_the_advisor_a_fixed_marker(raw) -> None:
    assert _render_schema_for_advisor(raw) == "<invalid schema>"
