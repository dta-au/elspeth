"""Plain-language summaries for pending composer tool proposals."""

from __future__ import annotations

from dataclasses import dataclass, replace

from elspeth.contracts.freeze import freeze_fields
from elspeth.web.composer.call_arguments import RedactedToolArguments
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import SetPipelineArgumentsModel
from elspeth.web.composer.tools._common import _validate_mutation_arguments
from elspeth.web.composer.tools._registry import resolve_tool_effects


@dataclass(frozen=True, slots=True)
class ToolProposalSummary:
    summary: str
    rationale: str
    affects: tuple[str, ...]
    redacted_arguments: RedactedToolArguments

    def __post_init__(self) -> None:
        freeze_fields(self, "affects")

    def with_notes(self, notes: tuple[str, ...]) -> ToolProposalSummary:
        """State what the preview left unchecked, for the planner and whoever approves the call."""
        return replace(self, summary=" ".join((self.summary, *notes))) if notes else self


def _plural(count: int, singular: str) -> str:
    return f"{count} {singular}" if count == 1 else f"{count} {singular}s"


def build_tool_proposal_summary(
    *,
    tool_name: str,
    arguments: ReceivedToolArguments,
    redacted_arguments: RedactedToolArguments,
) -> ToolProposalSummary:
    rationale = "Requested by the current composer turn."
    affects = tuple(domain.value for domain in resolve_tool_effects(tool_name, arguments).domains)

    if tool_name == "set_pipeline":
        validated = _validate_mutation_arguments(SetPipelineArgumentsModel, arguments.to_wire(), "set_pipeline arguments")
        source_count = len(validated.sources) if validated.sources is not None else 1
        node_count = len(validated.nodes)
        output_count = len(validated.outputs)
        return ToolProposalSummary(
            summary=(
                f"Replace the pipeline with {_plural(source_count, 'input')}, "
                f"{_plural(node_count, 'processing node')}, and {_plural(output_count, 'output')}."
            ),
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "set_source":
        label = redacted_arguments.text("plugin") or "source"
        return ToolProposalSummary(
            summary=f"Set the pipeline source to {label}.",
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "upsert_node" and "routing_only" in redacted_arguments.value and redacted_arguments.value["routing_only"] is True:
        # A routing-only edit names exactly what it rewires; the generic card
        # would read as a whole-node replacement that drops the options.
        label = redacted_arguments.text("id") or "selected node"
        routes = [f'{key} "{value}"' for key in ("input", "on_success", "on_error") if (value := redacted_arguments.text(key)) is not None]
        return ToolProposalSummary(
            summary=f'Rewire node "{label}": {", ".join(routes)}.',
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "patch_node_options":
        label = redacted_arguments.text("node_id") or "selected node"
        return ToolProposalSummary(
            summary=f'Update options for node "{label}".',
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "change_substring":
        label = "selected prompt"
        if redacted_arguments.text("target", "kind") in ("node_option", "prompt_part"):
            node_id = redacted_arguments.text("target", "node_id")
            if node_id is not None:
                label = f'node "{node_id}"'
        edits = redacted_arguments.value.get("edits")
        count = len(edits) if isinstance(edits, list | tuple) else 0
        return ToolProposalSummary(
            summary=f"Edit prompt text on {label} — {_plural(count, 'exact edit')}.",
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "patch_source_options":
        return ToolProposalSummary(
            summary="Update source options.",
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "patch_output_options":
        label = redacted_arguments.text("sink_name") or "selected output"
        return ToolProposalSummary(
            summary=f'Update options for output "{label}".',
            rationale=rationale,
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name == "request_interpretation_review":
        # Phase 5b Task 5 — surface-for-user-review proposals. The action
        # is structurally different from graph/validation/yaml-affecting
        # tools: composition state version does NOT advance until the
        # user resolves the event at /resolve time. The ``affects`` slot
        # carries a new value, ``"interpretation"``, so any frontend
        # surface listing affected subsystems can disambiguate this row.
        # The frontend type ``affects: string[]`` (web/frontend/src/types/index.ts)
        # is intentionally open — no closed literal to extend.
        return ToolProposalSummary(
            summary="Surface an interpretation draft for user review.",
            rationale="Review the planner's proposed interpretation or assumption before it is accepted into the pipeline.",
            affects=affects,
            redacted_arguments=redacted_arguments,
        )

    if tool_name in {"create_blob", "update_blob", "delete_blob"}:
        verb = {"create_blob": "Create", "update_blob": "Overwrite", "delete_blob": "Delete"}[tool_name]
        blob_id = redacted_arguments.text("blob_id")
        target = f'session file "{blob_id}"' if blob_id else "a session file"
        summary = f"{verb} {target}."
    elif tool_name == "request_advisor_hint":
        summary = "Request advisor guidance."
    elif not affects:
        summary = "Inspect composer information."
    else:
        summary = f"Apply composer tool {tool_name}."
    return ToolProposalSummary(
        summary=summary,
        rationale=rationale,
        affects=affects,
        redacted_arguments=redacted_arguments,
    )
