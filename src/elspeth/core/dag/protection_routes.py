"""Shared route check for content-protection steps.

The builder and the Web authoring boundary adapt their own graph shapes to
this one finite success-edge walk. Error routes are supplied only as direct
sink identities; they are never traversed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from elspeth.contracts.protection_routes import BlockingControlRoute, BlockingControlSharedOutput


def find_blocking_control_shared_outputs(
    controls: Iterable[BlockingControlRoute],
    *,
    success_targets: Callable[[str], Iterable[str]],
    sink_names: Mapping[str, str],
) -> tuple[BlockingControlSharedOutput, ...]:
    """Return controls whose direct error sink is success-reachable.

    Only ``success_targets`` are walked. A caller therefore excludes the
    control's own error route and every later step's error route by shape.
    The remembered node ids make the walk finite even for an invalid draft
    containing a loop.
    """

    findings: list[BlockingControlSharedOutput] = []
    for control in sorted(controls, key=lambda item: item.node_name):
        error_sink_id = control.error_sink_id
        if error_sink_id is None or error_sink_id not in sink_names:
            continue
        visited: set[str] = set()
        pending = [control.node_id]
        while pending:
            node_id = pending.pop()
            if node_id in visited:
                continue
            visited.add(node_id)
            targets = tuple(dict.fromkeys(success_targets(node_id)))
            if error_sink_id in targets:
                findings.append(
                    BlockingControlSharedOutput(
                        node_name=control.node_name,
                        output_name=sink_names[error_sink_id],
                        capabilities=control.capabilities,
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

    first = (
        f'The step "{finding.node_name}" checks content, but the rows it rejects go to the same output as the rows '
        f'that pass ("{finding.output_name}"), so it protects nothing.'
    )
    if not allow_remove:
        return f"{first} Send rejected rows to a separate output or discard them."
    return f"{first} Remove the step if you don't need it, or send rejected rows to a separate output or discard them."
