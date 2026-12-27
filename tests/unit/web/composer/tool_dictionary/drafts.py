"""The two drafts that the recorded calls meet: a complete one and an unfinished one, each with a step.

A refusal looks different on each. On an unfinished draft the draft's own errors stand behind it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from elspeth.web.composer.state import CompositionState, PipelineMetadata
from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state

STEP = "code_themes"
REVIEWED_TERM = "audience"
_NAMED = PipelineMetadata(name="Orders", description="Saved description")
# Every path meets both drafts, with a call that is admitted and with one that is refused. A Python call has one variant
# for each way to pass its arguments, the other paths have cases enough of their own.
_UNFINISHED_VARIANTS = frozenset({"direct.schema-raising", "direct.audited"})
_UNFINISHED_CASES = frozenset({"array", "describe", "left-out", "repeat", "root-repair"})


type Finding = tuple[str, str, str, str | None]


@dataclass(frozen=True)
class Findings:
    """What the validation says of a draft, in its order: the part, the text, the severity and the code."""

    errors: tuple[Finding, ...]
    warnings: tuple[Finding, ...]
    suggestions: tuple[Finding, ...]


_NO_SINK: Finding = ("pipeline", "No sinks configured.", "high", "no_sinks_configured")
_LEADS_NOWHERE: Finding = (
    f"node:{STEP}",
    f"Transform '{STEP}' on_success 'main' is neither a sink nor a known connection.",
    "high",
    "transform_on_success_dangling",
)
_NO_SHIELD: Finding = (
    f"node:{STEP}",
    f"LLM node '{STEP}' has no authorized prompt-injection shield in front of it. This pipeline has no declared "
    "untrusted-content producer upstream. Operator-supplied or uploaded data is not necessarily trusted. If this LLM "
    "consumes untrusted or externally controlled text, stage the required prompt-injection-shield recommendation decision "
    "card. Shield installation is optional and may be declined by the user. Trusted internal-only values do not require this "
    "recommendation. Continue authoring while review is pending; pending review does not approve or execute the pipeline. ",
    "medium",
    None,
)
_NO_RETENTION: Finding = (
    "pipeline",
    "Consider adding error routing to a retention output \u2014 failed rows are currently discarded rather than kept for review.",
    "low",
    None,
)


def complete() -> CompositionState:
    """One source, one step and one output. Every review of the step is answered."""
    return replace(_amended_approved_state(literal_prefix="Ω "), metadata=_NAMED)


def unfinished() -> CompositionState:
    """The output is missing, and one review of the step is open."""
    return replace(_amended_approved_state(literal_prefix="Ω ", pending_audience=True), outputs=(), metadata=_NAMED)


def is_unfinished(case_id: str, variant: str) -> bool:
    return variant in _UNFINISHED_VARIANTS if variant.startswith("direct.") else case_id in _UNFINISHED_CASES


def draft_of(case_id: str, variant: str) -> CompositionState:
    return unfinished() if is_unfinished(case_id, variant) else complete()


def findings(draft: Mapping[str, Any]) -> Findings:
    """What the validation has to say of the two drafts, written out and not taken from a run."""
    parts = tuple(len(draft[name]) for name in ("sources", "nodes", "outputs"))
    assert parts in ((1, 1, 1), (1, 1, 0)), f"nobody has written out the validation of such a draft: {parts}"
    return Findings(() if draft["outputs"] else (_NO_SINK, _LEADS_NOWHERE), (_NO_SHIELD,), (_NO_RETENTION,))
