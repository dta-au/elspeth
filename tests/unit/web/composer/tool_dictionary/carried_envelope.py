"""One result that fills every nested position of the shared envelope, for all tools at once.

Whether a path shows the envelope unchanged is the same question for every tool, so that it is asked once. The
positions to fill come from the declared response types. The values here are only a sample: a type that gains a
position leaves the sample incomplete, and then no tool counts as proven until the sample shows the new position.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from functools import cache
from typing import Any

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.plugin_semantics import (
    ContentKind,
    FieldSemanticFacts,
    FieldSemanticRequirement,
    SemanticEdgeContract,
    SemanticOutcome,
    TextFraming,
)
from elspeth.web.composer.state import (
    CoalesceUnionTypeDetail,
    CompositionState,
    EdgeSpec,
    MissingRequiredControl,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    RowUnionBranchSchemaDetail,
    RowUnionFieldSchemaDetail,
    RowUnionSchemaDetail,
    SchemaContractDetail,
    SourceSpec,
    ValidationEntry,
    ValidationSummary,
)
from elspeth.web.composer.tool_result_envelope import ValidationGuidance
from elspeth.web.composer.tools._common import AppliedComponentEcho, ToolResult, _serialize_output
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM

type _Path = tuple[str, ...]


def filled_state() -> CompositionState:
    """A draft whose stored records use every field. It is a carrier of values and not a runnable pipeline."""
    node = NodeSpec(
        id="step",
        node_type="coalesce",
        plugin="sample",
        input="rows",
        on_success="done",
        on_error="failed",
        options={"mode": "sample"},
        condition="row['n'] > 0",
        routes={"true": "done", "false": "failed"},
        fork_to=("left", "right"),
        branches={"left": "left", "right": "right"},
        policy="require_all",
        merge="union",
        trigger={"count": 2},
        output_mode="transform",
        expected_output_count=1,
        timeout_seconds=5,
        description="Join both branches.",
        scope_name="scope",
        scope_opener="opener",
        scope_policy="require_all",
    )
    return CompositionState(
        sources={"main": SourceSpec("csv", "rows", {"path": "sample.csv"}, "failed", "Sample rows.")},
        nodes=(node,),
        edges=(EdgeSpec("edge", "main", "step", "on_success", "rows"),),
        outputs=(OutputSpec("done", "csv", {"path": "done.csv"}, "failed", "Finished rows."),),
        metadata=PipelineMetadata("Sample", "A filled sample.", owed_decisions={GATE_CONDITION_AUTHORED_USER_TERM: ("step",)}),
        version=3,
    )


def _entry(message: str) -> ValidationEntry:
    """One finding with every detail that a finding can carry."""
    return ValidationEntry(
        "connection:rows",
        message,
        "high",
        "duplicate_connection_consumer",
        contract=SchemaContractDetail("main", "step", ("name",), ("extra",)),
        row_union_schema=RowUnionSchemaDetail(
            (RowUnionBranchSchemaDetail("left", "fixed", (RowUnionFieldSchemaDetail("amount", "int", True, True),)),), ("amount",)
        ),
        coalesce_union_type=CoalesceUnionTypeDetail("amount", "left", "int", "right", "str"),
        rejected_component="node:step",
        missing_controls=(MissingRequiredControl(PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, "sample_shield", 1),),
    )


def _summary(label: str) -> ValidationSummary:
    facts = FieldSemanticFacts("text", ContentKind.PLAIN_TEXT)
    requirement = FieldSemanticRequirement(
        "text", frozenset({ContentKind.PLAIN_TEXT}), frozenset({TextFraming.NOT_TEXT}), "sample_requirement"
    )
    contract = SemanticEdgeContract("main", "step", "sample", "csv", "text", "text", facts, requirement, SemanticOutcome.CONFLICT)
    return ValidationSummary(
        False,
        (_entry(f"{label} error"),),
        (_entry(f"{label} warning"),),
        (_entry(f"{label} suggestion"),),
        semantic_contracts=(contract,),
    )


@cache
def filled_result() -> ToolResult:
    """The delta compares two different summaries, so that all four of its lists hold a finding."""
    state = filled_state()
    draft = state.to_dict()
    # An echo speaks in the arguments of set_pipeline: a source may name its blob, and an output is a sink.
    source = {**deep_thaw(draft["sources"]["main"]), "blob_id": "sample-blob"}
    echo: AppliedComponentEcho = {
        "source": source,
        "sources": {"main": source},
        "nodes": deep_thaw(draft["nodes"]),
        "outputs": [_serialize_output(output) for output in state.outputs],
        "edges": deep_thaw(draft["edges"]),
    }
    guidance: ValidationGuidance = {
        "explain_tool": "explain_validation_error",
        "codes": {"duplicate_connection_consumer": {"explanation": "Two readers.", "suggested_fix": "Use a gate."}},
    }
    return replace(
        ToolResult(True, state, _summary("new"), ("step",), {"sample": True}),
        prior_validation=_summary("old"),
        post_call_hints=(ComposerHint("A sample hint.", requires_tools=frozenset({"get_pipeline_state"})),),
        plugin_schemas={"transform/sample": {"type": "object"}},
        validation_guidance=guidance,
        applied_component=echo,
        draft_changes=("Edge removed.",),
    )


def _filled(value: Any, path: _Path = ()) -> Iterator[_Path]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from _under(item, (*path, str(key)))
            # A map with free keys counts as one position, as its declared type does.
            yield from _under(item, (*path, "*"))
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _under(item, (*path, "*"))


def _under(item: Any, path: _Path) -> Iterator[_Path]:
    if item is not None and item not in ("", [], {}, ()):
        yield path
        yield from _filled(item, path)


def shown_envelope(projection: str) -> dict[str, Any]:
    """The filled envelope as the caller of one path should receive it.

    A provider or MCP client gets each hint as a sentence. The MCP answer adds the draft.
    """
    result = filled_result()
    product: dict[str, Any] = dict(result.to_dict())
    if projection != "result":
        product["post_call_hints"] = [hint.text for hint in result.post_call_hints]
    if projection == "mcp":
        product["state"] = result.updated_state.to_dict()
    return product


@cache
def filled_paths(projection: str) -> frozenset[_Path]:
    """The positions of the sample that hold a real value."""
    return frozenset(_filled(shown_envelope(projection)))
