"""Check source findings after the proof has attributed them to their sources."""

from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools._generation_responses import ProofDiagnostic
from elspeth.web.composer.tools.generation import (
    ComposerProofContext,
    ProofEvaluated,
    ProofNotApplicable,
    ProofUnavailable,
    _AuthoritativeProofContext,
    compute_proof_diagnostics,
)


def checked_source_proof(
    state: CompositionState,
    *,
    context: ComposerProofContext | _AuthoritativeProofContext | None,
) -> ProofNotApplicable | ProofEvaluated | ProofUnavailable:
    """Admit every finding before callers select the ones they care about."""
    outcome = compute_proof_diagnostics(state, context=context)
    if not isinstance(outcome, ProofNotApplicable):
        for finding in outcome.diagnostics:
            ProofDiagnostic.model_validate(finding)
    return outcome


def checked_preview(tool_name: str, result: ToolResult) -> ToolResult:
    """Admit a successful preview as the web Composer does before the model reads it."""
    if tool_name == "preview_pipeline" and result.success:
        admit_discovery_result(tool_name, result)
    return result
