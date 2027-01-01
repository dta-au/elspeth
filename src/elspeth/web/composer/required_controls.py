"""Reject newly uncovered required-control sites without rewriting the graph."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from elspeth.contracts.plugin_capabilities import ControlMode, ControlRole, PluginCapability
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.error_codes import REQUIRED_CONTROL_COVERAGE_CODE
from elspeth.web.composer.planner_authoring_aids import (
    required_control_authoring_instruction,
)
from elspeth.web.composer.state import CompositionState, MissingRequiredControl
from elspeth.web.composer.tools._common import ToolResult, _candidate_rejection_result
from elspeth.web.plugin_policy.coverage import ControlCoverageFinding, control_coverage_findings, control_coverage_repair
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

# Severity of each coverage diagnosis, compared only within one site (one
# capability on one component). A higher rank is a wider gap:
# - an output gap confined to the step's own on_error or on_validation_failure
#   route (which no control can be placed on) is narrower than a general one;
# - "input_fields_unprovable" is wider than "input_not_dominated": only a
#   control covering every field can close it, so it needs a stronger control.
# A reason missing from this table is treated as wider than any (fail closed).
GAP_REASON_RANK: Final[Mapping[str, int]] = MappingProxyType(
    {
        "output_error_route_not_post_dominated": 1,
        "output_validation_failure_route_not_post_dominated": 1,
        "output_not_post_dominated": 2,
        "input_not_dominated": 1,
        "input_fields_unprovable": 2,
        "input_media_unsupported": 3,
        "partial_group_required_control": 3,
        "inter_query_control_required": 3,
    }
)


def gap_reason_worsened(before: str, after: str) -> bool:
    """Whether a site's gap moved from ``before`` to a wider ``after``; an unranked reason always counts as wider."""
    if before not in GAP_REASON_RANK or after not in GAP_REASON_RANK:
        return True
    return GAP_REASON_RANK[after] > GAP_REASON_RANK[before]


def site_gap_worsened(before: Sequence[str], after: Sequence[str]) -> bool:
    """Whether one site's gaps got worse: more uncovered entries, or a worse reason in rank order.

    A site normally holds one finding; a duplicated step id gives it several.
    Both sides are compared widest first, position by position, so an entry
    that stays or narrows never counts against another entry at the same site.
    An unranked reason on either side counts as worse (fail closed).
    """
    if len(after) > len(before):
        return True
    if any(reason not in GAP_REASON_RANK for reason in (*before, *after)):
        return True
    widest_first_before = sorted(before, key=GAP_REASON_RANK.__getitem__, reverse=True)
    widest_first_after = sorted(after, key=GAP_REASON_RANK.__getitem__, reverse=True)
    return any(gap_reason_worsened(prior, now) for prior, now in zip(widest_first_before, widest_first_after, strict=False))


@dataclass(frozen=True, slots=True)
class RequiredControlGap:
    finding: ControlCoverageFinding

    @property
    def site(self) -> tuple[PluginCapability, str, str]:
        # Source ids and node ids belong to separate namespaces.
        row = self.finding
        return row.capability, row.component_type, row.component_id


def added_required_control_findings(
    before: CompositionState | None,
    after: CompositionState,
    snapshot: PluginAvailabilitySnapshot,
    catalog: PolicyCatalogView,
) -> tuple[RequiredControlGap, ...]:
    """Compare the same coverage authority under one policy on both sides.

    A site's gaps are added when the site had no gap before, gained an
    uncovered entry, or got a worse reason (``site_gap_worsened``). A narrower
    or equal gap on a site that already had one is the graph's own, not the
    edit's.
    """
    if before is after:
        return ()
    if snapshot is not catalog.snapshot:
        raise ValueError("Required-control admission needs a single policy snapshot")
    selected = dict(snapshot.selected)
    added: list[RequiredControlGap] = []
    for capability, mode in snapshot.control_modes:
        # Unavailability is an operator problem and remains an execution finding.
        if mode is not ControlMode.REQUIRED or capability not in selected or selected[capability] is None:
            continue
        existing: dict[tuple[PluginCapability, str, str], list[str]] = {}
        if before is not None:
            for finding in control_coverage_findings(before, capability):
                existing.setdefault(RequiredControlGap(finding).site, []).append(finding.reason)
        after_sites: dict[tuple[PluginCapability, str, str], list[RequiredControlGap]] = {}
        for finding in control_coverage_findings(after, capability):
            gap = RequiredControlGap(finding)
            after_sites.setdefault(gap.site, []).append(gap)
        for site, gaps in after_sites.items():
            prior = existing[site] if site in existing else []
            if site_gap_worsened(prior, [gap.finding.reason for gap in gaps]):
                added.extend(gaps)
    return tuple(added)


@dataclass(frozen=True, slots=True)
class RequiredControlRefusal:
    message: str
    missing_controls: tuple[MissingRequiredControl, ...]

    def __post_init__(self) -> None:
        if not self.missing_controls:
            raise ValueError("A required-control refusal names at least one missing control")
        capabilities = [control.capability.value for control in self.missing_controls]
        if capabilities != sorted(set(capabilities)):
            raise ValueError("A required-control refusal names each capability once, in capability order")

    def tool_result(self, before: CompositionState) -> ToolResult:
        return _candidate_rejection_result(
            before,
            self.message,
            error_code=REQUIRED_CONTROL_COVERAGE_CODE,
            rejected_component=None,
            missing_controls=self.missing_controls,
        )


def required_control_refusal(
    before: CompositionState | None,
    after: CompositionState,
    snapshot: PluginAvailabilitySnapshot,
    catalog: PolicyCatalogView,
) -> RequiredControlRefusal | None:
    """One admission decision and one bounded repair message for all mutations."""
    gaps = added_required_control_findings(before, after, snapshot, catalog)
    if not gaps:
        return None
    # One model step can have several independently repairable reasons. The
    # public count is of distinct steps, never findings or edges.
    roles: dict[PluginCapability, ControlRole] = {}
    sites: dict[PluginCapability, set[tuple[str, str]]] = {}
    for gap in gaps:
        capability = gap.finding.capability
        roles[capability] = gap.finding.role
        if gap.finding.affected_model_steps:
            sites.setdefault(capability, set()).update(("transform", step_id) for step_id in gap.finding.affected_model_steps)
        else:
            sites.setdefault(capability, set()).add((gap.finding.component_type, gap.finding.component_id))
    selected = dict(snapshot.selected)
    missing: list[MissingRequiredControl] = []
    # Capability order, so every surface carries the same list for the same gaps.
    for capability, covered_sites in sorted(sites.items(), key=lambda item: item[0].value):
        # The message sends the planner to authoring_aids.<capability>, which
        # carries this same instruction; no instruction means no aid to name.
        if required_control_authoring_instruction(catalog, capability) is None:
            raise ValueError("Required-control coverage finding lacks an authoring selection")
        plugin = selected[capability]
        if plugin is None:
            raise ValueError("Required-control coverage finding lacks a selected plugin")
        missing.append(
            MissingRequiredControl(
                capability=capability, role=roles[capability], plugin=plugin.name, uncovered_llm_steps=len(covered_sites)
            )
        )
    gaps_by_reason: dict[tuple[PluginCapability, str], list[RequiredControlGap]] = {}
    for gap in gaps:
        key = gap.finding.capability, gap.finding.reason
        gaps_by_reason.setdefault(key, []).append(gap)
    instructions = []
    for (capability, reason), reason_gaps in sorted(gaps_by_reason.items(), key=lambda item: (item[0][0].value, item[0][1])):
        first = reason_gaps[0].finding
        affected_models = sorted({step for gap in reason_gaps for step in gap.finding.affected_model_steps})
        count = len(affected_models) if affected_models else len(reason_gaps)
        if reason == "partial_group_required_control" and not affected_models:
            subject = "required check is" if count == 1 else "required checks are"
        else:
            subject = "model step has" if count == 1 else "model steps have"
        first_site = affected_models[0] if affected_models else first.component_id
        repair = control_coverage_repair(first)
        repeated = f" Apply this repair to all {count} steps with this reason." if count > 1 else ""
        instructions.append(
            f"Follow authoring_aids.{capability.value}. {count} {subject} {reason}; first {first_site!r}: {repair}{repeated}"
        )
    message = "Nothing changed; missing_controls counts every new or widened model step. " + " ".join(instructions)
    return RequiredControlRefusal(message, tuple(missing))
