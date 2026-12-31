"""The advisor request record refuses parts it does not own, on every construction path."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.web.composer.advisor_context import AdvisorContextRequest, AdvisorSummaryParts
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptOwner
from elspeth.web.composer.turn_effects import AdvisorPublicationReview
from tests.unit.web.composer._advisor_request_builders import advisor_request

_PAYLOAD = json.dumps({"current_request": "Build the requested graph", "candidate_reply": "Done"})


def _stand_in_transcript() -> SimpleNamespace:
    """Carries the attributes the renderers read, without being the owned snapshot."""
    owned = AdvisorTranscriptOwner(request="Build the requested graph").snapshot()
    return SimpleNamespace(
        request=owned.request,
        provider_json=owned.provider_json,
        history_by_age=None,
        untrusted_content_parts=owned.untrusted_content_parts,
    )


def test_publication_review_refuses_a_transcript_it_does_not_own() -> None:
    with pytest.raises(TypeError, match="Publication review transcript must be an owned visible snapshot"):
        AdvisorPublicationReview("binding", "repair", _PAYLOAD, _PAYLOAD, transcript=_stand_in_transcript())


def test_publication_review_copy_refuses_a_transcript_it_does_not_own() -> None:
    review = AdvisorPublicationReview(
        "binding", "repair", _PAYLOAD, _PAYLOAD, transcript=AdvisorTranscriptOwner(request="Build the requested graph").snapshot()
    )
    with pytest.raises(TypeError, match="Publication review transcript must be an owned visible snapshot"):
        replace(review, transcript=_stand_in_transcript())


def test_request_refuses_a_transcript_it_does_not_own() -> None:
    with pytest.raises(TypeError, match="Advisor transcript must be an owned visible snapshot"):
        advisor_request(advisor_transcript=_stand_in_transcript())


def test_request_refuses_an_abandonment_context_it_does_not_own() -> None:
    stand_in = SimpleNamespace(provider_messages=lambda: (), transcript_binding="binding")
    with pytest.raises(TypeError, match="Advisor abandonment context must be an owned review"):
        advisor_request(trigger="cannot_complete", abandonment_context=stand_in)


def test_request_refuses_a_publication_review_it_does_not_own() -> None:
    stand_in = SimpleNamespace(
        transcript=None,
        capability_record=None,
        current_request_text=lambda: "Build the requested graph",
        provider_review_context_json=lambda: "{}",
    )
    with pytest.raises(TypeError, match="Advisor publication review must be an owned snapshot"):
        advisor_request(trigger="deterministic_end_checkpoint", publication_review=stand_in)


def test_request_refuses_summary_parts_it_does_not_own() -> None:
    stand_in = SimpleNamespace(values=(PromptGuardContentPart("Node A -> B"),), configured_source_reference_spans=())
    with pytest.raises(TypeError, match="Advisor summary parts must be owned semantic units"):
        advisor_request(schema_excerpt="Node A -> B", summary_parts=stand_in)


def test_request_accepts_its_owned_parts() -> None:
    """Positive control for the refusals above: the owned parts construct."""
    transcript = AdvisorTranscriptOwner(request="Build the requested graph").snapshot()
    request = advisor_request(
        trigger="deterministic_end_checkpoint",
        schema_excerpt="Node A -> B",
        publication_review=AdvisorPublicationReview("binding", "repair", _PAYLOAD, _PAYLOAD, transcript=transcript),
        summary_parts=AdvisorSummaryParts((PromptGuardContentPart("Node A -> B"),)),
    )
    assert request.publication_review is not None and request.publication_review.transcript is transcript


def test_request_refuses_a_trigger_outside_its_vocabulary() -> None:
    unowned_trigger: str = "deterministic_end"
    with pytest.raises(TypeError, match="Advisor trigger must be an owned trigger value"):
        AdvisorContextRequest(trigger=unowned_trigger, problem_summary="Review", recent_errors=(), attempted_actions=())
