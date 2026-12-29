"""Shared route check for content-protection steps.

The builder and the Web authoring boundary adapt their own graph shapes to
this one finite decision. Success edges and output write-failure edges stay
separate: only the former describe rows that pass the control, while every
output on the latter can receive a rejected row.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from elspeth.contracts.protection_routes import BlockingControlRoute, BlockingControlSharedOutput
from elspeth.core.dag.models import GraphErrorCode, GraphValidationError


def find_blocking_control_shared_outputs(
    controls: Iterable[BlockingControlRoute],
    *,
    success_targets: Callable[[str], Iterable[str]],
    sink_names: Mapping[str, str],
    failure_targets: Callable[[str], Iterable[str]] | None = None,
    sink_locations: Mapping[str, str] | None = None,
    sink_positions: Mapping[str, int] | None = None,
) -> tuple[BlockingControlSharedOutput, ...]:
    """Return controls whose rejected and passing rows can reach one place.

    ``success_targets`` walks only the control's success topology. Starting at
    its direct error output, ``failure_targets`` walks only output
    ``on_write_failure`` routes. A sink location supplied by an instantiated
    output collapses two names that write one physical place. The two visited
    sets keep both walks finite for an invalid draft containing a loop.
    """

    failure_targets = failure_targets or (lambda _sink_id: ())
    sink_locations = sink_locations or {}
    sink_positions = sink_positions or {}

    def sink_identity(sink_id: str) -> str:
        return sink_locations[sink_id] if sink_id in sink_locations else sink_id

    def rejection_paths(start: str) -> Mapping[str, tuple[str, ...]]:
        paths: dict[str, tuple[str, ...]] = {}
        pending: list[tuple[str, tuple[str, ...]]] = [(start, (start,))]
        while pending:
            sink_id, path = pending.pop()
            if sink_id in paths:
                continue
            paths[sink_id] = path
            pending.extend(
                (target, (*path, target))
                for target in reversed(tuple(dict.fromkeys(failure_targets(sink_id))))
                if target in sink_names and target not in paths
            )
        return paths

    findings: list[BlockingControlSharedOutput] = []
    for control in sorted(controls, key=lambda item: item.node_name):
        error_sink_id = control.error_sink_id
        if error_sink_id is None or error_sink_id not in sink_names:
            continue
        rejected = rejection_paths(error_sink_id)
        rejected_by_identity: dict[str, tuple[str, ...]] = {}
        for rejected_sink_id, path in sorted(rejected.items(), key=lambda item: (len(item[1]), item[1])):
            rejected_by_identity.setdefault(sink_identity(rejected_sink_id), path)
        visited: set[str] = set()
        pending = [control.node_id]
        while pending:
            node_id = pending.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            targets = tuple(dict.fromkeys(success_targets(node_id)))
            matched = next(
                (
                    (target, rejected_by_identity[sink_identity(target)])
                    for target in targets
                    if target in sink_names and sink_identity(target) in rejected_by_identity
                ),
                None,
            )
            if matched is not None:
                output_id, rejected_path = matched
                findings.append(
                    BlockingControlSharedOutput(
                        node_name=control.node_name,
                        output_name=sink_names[output_id],
                        capabilities=control.capabilities,
                        rejection_path=tuple(sink_names[sink_id] for sink_id in rejected_path),
                        node_position=control.node_position,
                        output_position=sink_positions[output_id] if output_id in sink_positions else None,
                        rejection_positions=tuple(sink_positions[sink_id] for sink_id in rejected_path if sink_id in sink_positions),
                    )
                )
                break
            pending.extend(target for target in reversed(targets) if target not in sink_names and target not in visited)
    return tuple(findings)


def blocking_control_shared_output_message(
    finding: BlockingControlSharedOutput,
    *,
    allow_remove: bool,
) -> str:
    """Return the maintainer-approved refusal sentence for one finding."""

    if finding.rejection_path and finding.rejection_path[0] != finding.output_name:
        first_output = finding.rejection_path[0]
        if len(finding.rejection_path) == 1:
            return (
                f'The step "{finding.node_name}" sends rejected rows to "{first_output}", but "{first_output}" writes '
                f'to the same place as "{finding.output_name}", where the rows that pass go. Send them to a separate '
                "output or discard them."
            )

    if len(finding.rejection_path) > 1:
        first_output = finding.rejection_path[0]
        final_output = finding.rejection_path[-1]
        if len(finding.rejection_path) == 2 and final_output == finding.output_name:
            return (
                f'The step "{finding.node_name}" sends rejected rows to "{first_output}", but "{first_output}" passes rows '
                f'it cannot write on to "{final_output}", where the rows that pass go. Send them to a separate output or '
                "discard them."
            )
        route = " then ".join(f'"{name}"' for name in finding.rejection_path)
        same_place = "" if final_output == finding.output_name else f', which writes to the same place as "{finding.output_name}"'
        return (
            f'The step "{finding.node_name}" sends rejected rows through {route}{same_place}, where the rows that pass go. '
            "Send them to a separate output or discard them."
        )

    first = (
        f'The step "{finding.node_name}" checks content, but the rows it rejects go to the same output as the rows '
        f'that pass ("{finding.output_name}"), so it protects nothing.'
    )
    if not allow_remove:
        return f"{first} Send rejected rows to a separate output or discard them."
    return f"{first} Remove the step if you don't need it, or send rejected rows to a separate output or discard them."


class BlockingControlSharedOutputError(GraphValidationError):
    """Structured graph refusal retained for policy-aware presentation."""

    def __init__(self, finding: BlockingControlSharedOutput, *, component_type: str) -> None:
        super().__init__(
            blocking_control_shared_output_message(finding, allow_remove=True),
            component_id=finding.node_name,
            component_type=component_type,
            code=GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT,
        )
        self.finding = finding
