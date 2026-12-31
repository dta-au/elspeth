"""Plain-language summaries for pending composer tool proposals."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.call_arguments import RedactedToolArguments
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import SetPipelineArgumentsModel
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, SourceSpec
from elspeth.web.composer.tools._common import _validate_mutation_arguments
from elspeth.web.composer.tools._registry import resolve_tool_effects
from elspeth.web.interpretation_state import strip_authoring_options

# The sentence of these tools already says that options change.
_OPTION_TOOLS: Final = frozenset({"patch_source_options", "patch_node_options", "patch_output_options", "change_substring"})


@dataclass(frozen=True, slots=True)
class ToolProposalSummary:
    summary: str
    rationale: str
    affects: tuple[str, ...]
    redacted_arguments: RedactedToolArguments
    # One line per setting that the draft would get or lose. For the reader of
    # the proposal only: the model gets ``summary``, which has a fixed length.
    changes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        freeze_fields(self, "affects", "changes")

    @property
    def shown_text(self) -> str:
        """The stored text of the proposal: the sentence, then one change per line."""
        return "\n".join((self.summary, *self.changes))

    def with_notes(self, notes: tuple[str, ...]) -> ToolProposalSummary:
        """State what the preview left unchecked, for the planner and whoever approves the call."""
        return replace(self, summary=" ".join((self.summary, *notes))) if notes else self

    def with_changes(self, tool_name: str, before: CompositionState, after: CompositionState) -> ToolProposalSummary:
        """Name what differs between the draft and the draft that accepting would save."""
        changes = _draft_changes(before, after, name_options=tool_name not in _OPTION_TOOLS)
        return replace(self, changes=tuple(line for line, _ in changes))


type _Setting = str | int | float | Sequence[str] | Mapping[str, str] | None


@dataclass(frozen=True, slots=True)
class _Component:
    """One part of a draft as a proposal shows it: its settings as text, its options only as a hash to compare."""

    title: str
    settings: Mapping[str, str]
    options_hash: str
    has_options: bool

    def __post_init__(self) -> None:
        freeze_fields(self, "settings")


def _component(title: str, part: SourceSpec | NodeSpec | OutputSpec, settings: Iterable[tuple[str, _Setting]]) -> _Component:
    options = strip_authoring_options(part.options)
    return _Component(
        title=title,
        settings={name: _shown(value) for name, value in settings if value is not None},
        options_hash=stable_hash(options),
        has_options=bool(options),
    )


def _source_component(name: str, source: SourceSpec) -> _Component:
    return _component(
        f"Source {_shown(name)}",
        source,
        (
            ("plugin", source.plugin),
            ("on_success", source.on_success),
            ("on_validation_failure", source.on_validation_failure),
            ("description", source.description),
        ),
    )


def _node_component(node: NodeSpec) -> _Component:
    return _component(
        f"Node {_shown(node.id)}",
        node,
        (
            ("node_type", node.node_type),
            ("plugin", node.plugin),
            ("input", None if node.node_type == "coalesce" else node.input),
            ("condition", node.condition),
            *((f"route {_shown(label)}", target) for label, target in (node.routes or {}).items()),
            ("fork_to", node.fork_to),
            ("on_success", node.on_success),
            ("on_error", None if node.node_type == "coalesce" else node.on_error),
            *((f"trigger {name}", value) for name, value in (node.trigger or {}).items()),
            ("branches", node.branches),
            ("policy", node.policy),
            ("merge", node.merge),
            ("output_mode", node.output_mode),
            ("expected_output_count", node.expected_output_count),
            ("timeout_seconds", node.timeout_seconds),
            ("scope_name", node.scope_name),
            ("scope_opener", node.scope_opener),
            ("scope_policy", node.scope_policy),
            ("description", node.description),
        ),
    )


def _output_component(output: OutputSpec) -> _Component:
    return _component(
        f"Output {_shown(output.name)}",
        output,
        (("plugin", output.plugin), ("on_write_failure", output.on_write_failure), ("description", output.description)),
    )


def _components(state: CompositionState) -> dict[tuple[str, str], _Component]:
    return {
        **{("source", name): _source_component(name, source) for name, source in state.sources.items()},
        **{("node", node.id): _node_component(node) for node in state.nodes},
        **{("output", output.name): _output_component(output) for output in state.outputs},
    }


def _shown(value: _Setting) -> str:
    """A setting on one line. JSON quoting keeps a line break or a quote inside the value it belongs to."""
    if type(value) is float and value.is_integer():
        value = int(value)  # 5 and 5.0 are one setting
    return json.dumps(deep_thaw(value), ensure_ascii=False)


def _all_settings(component: _Component) -> str:
    settings = [f"{name} {value}" for name, value in component.settings.items()]
    if component.has_options:
        settings.append("other settings hidden")
    return ", ".join(settings)


def answer_changes(before: CompositionState, after: CompositionState) -> tuple[str, ...]:
    """Keep the card's lines while they fit, then use only part and field names."""
    if before is after:
        return ()
    full: list[str] = []
    brief: list[str] = []
    remaining = compact = 2000 - len(', "draft_changes": []')  # Include JSON framing and charge escaped lines below.
    total = 0
    for line, fields in _draft_changes(before, after, name_options=True):
        total += 1
        if remaining >= 0:
            remaining -= len(json.dumps(line)) + 2
            if remaining >= 0:
                full.append(line)
        if compact >= 0:
            compact -= len(json.dumps(fields)) + 2
            if compact >= 40:  # leave room for the count
                brief.append(fields)
    if remaining >= 0:
        return tuple(full)
    if total > len(brief):
        brief.append(f"{total - len(brief)} more changes.")
    return tuple(brief)


def _draft_changes(before: CompositionState, after: CompositionState, *, name_options: bool) -> Iterator[tuple[str, str]]:
    old, new = _components(before), _components(after)
    for key, component in old.items():
        if key not in new:
            yield f"{component.title} is removed. It had: {_all_settings(component)}.", f"{component.title} removed"
    for key, component in new.items():
        if key not in old:
            fields = ", ".join(component.settings)
            yield f"{component.title} is added: {_all_settings(component)}.", f"{component.title} added ({fields})"
            continue
        earlier = old[key]
        for name in dict.fromkeys((*earlier.settings, *component.settings)):
            was = earlier.settings[name] if name in earlier.settings else "not set"
            now = component.settings[name] if name in component.settings else "not set"
            if was != now:
                field = f"{component.title}, {name}"
                yield f"{field}: {was} becomes {now}.", field
        if name_options and earlier.options_hash != component.options_hash:
            yield f"{component.title}: other settings change. Their values are hidden.", f"{component.title}, options"
    unchanged = set(before.edges).intersection(after.edges)
    descriptions: dict[EdgeSpec, str] = {}
    for left, right in ((before, after), (after, before)):
        matches = Counter(replace(e, id="") for e in right.edges if e not in unchanged)
        for edge in (e for e in left.edges if e not in unchanged):
            drawing = replace(edge, id="")
            matches[drawing] -= 1
            if matches[drawing] < 0:
                kind = "" if edge.edge_type == "on_success" else f" ({edge.edge_type})"
                title = "" if edge.label is None else f" labelled {_shown(edge.label)}"
                descriptions[edge] = f"Edge {_shown(edge.id)}{kind}{title} from {_shown(edge.from_node)} to {_shown(edge.to_node)}"
    edges = {edge.id: edge for edge in after.edges if edge in descriptions}
    for edge in (e for e in before.edges if e in descriptions):
        if edge.id not in edges or replace(edges[edge.id], label=edge.label) != edge:
            yield f"{descriptions[edge]} is removed.", f"Edge {_shown(edge.id)} removed"
        elif edge.label != edges[edge.id].label:
            label = edges.pop(edge.id).label
            was = _shown(edge.label) if edge.label is not None else "not set"
            now = _shown(label) if label is not None else "not set"
            yield f"Edge {_shown(edge.id)}, label: {was} becomes {now}.", f"Edge {_shown(edge.id)}, label"
    for edge in edges.values():
        yield f"{descriptions[edge]} is added.", f"Edge {_shown(edge.id)} added"
    # The order of the sources is the order in which a run reads them.
    kept_before = tuple(name for name in before.sources if name in after.sources)
    kept_after = tuple(name for name in after.sources if name in before.sources)
    if kept_before != kept_after:
        yield f"Order of the sources: {_shown(kept_before)} becomes {_shown(kept_after)}.", "Order of the sources"
    if before.metadata.name != after.metadata.name or before.metadata.description != after.metadata.description:
        yield "The name or description of the pipeline changes (values not shown).", "Pipeline name or description"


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
        source_name = redacted_arguments.text("source_name") or "source"
        return ToolProposalSummary(
            summary=f"Update options for source {_shown(source_name)}.",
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
