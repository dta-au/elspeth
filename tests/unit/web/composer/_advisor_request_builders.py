"""Owned advisor request fixtures shared by rendering and checkpoint tests."""

from __future__ import annotations

from collections.abc import Sequence

from elspeth.web.composer.advisor_abandonment import AdvisorAbandonmentReview
from elspeth.web.composer.advisor_context import AdvisorContextRequest, AdvisorSummaryParts, AdvisorTrigger
from elspeth.web.composer.advisor_transcript import AdvisorVisibleTranscript
from elspeth.web.composer.turn_effects import AdvisorPublicationReview


def advisor_request(
    *,
    trigger: AdvisorTrigger = "proactive_security_safety",
    problem_summary: str = "Review the supplied evidence.",
    recent_errors: Sequence[str] = (),
    attempted_actions: Sequence[str] = (),
    schema_excerpt: str | None = None,
    advisor_transcript: AdvisorVisibleTranscript | None = None,
    abandonment_context: AdvisorAbandonmentReview | None = None,
    publication_review: AdvisorPublicationReview | None = None,
    summary_parts: AdvisorSummaryParts | None = None,
) -> AdvisorContextRequest:
    return AdvisorContextRequest(
        trigger=trigger,
        problem_summary=problem_summary,
        recent_errors=tuple(recent_errors),
        attempted_actions=tuple(attempted_actions),
        schema_excerpt=schema_excerpt,
        advisor_transcript=advisor_transcript,
        abandonment_context=abandonment_context,
        publication_review=publication_review,
        _elspeth_advisor_summary_parts=summary_parts,
    )
