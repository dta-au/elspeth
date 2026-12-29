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
from elspeth.web.plugin_policy.coverage import (
    ControlCoverageFinding,
    control_coverage_findings,
    direct_queue_sources_text,
    image_input_refusal_message,
)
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
    # The authority reports at most one finding per capability and protected
    # LLM step (several uncovered output routes of one step are one finding),
    # so the count is of steps, never of edges.
    counts: dict[PluginCapability, tuple[ControlRole, int]] = {}
    for gap in gaps:
        capability = gap.finding.capability
        prior = counts[capability][1] if capability in counts else 0
        counts[capability] = (gap.finding.role, prior + 1)
    selected = dict(snapshot.selected)
    missing: list[MissingRequiredControl] = []
    # Capability order, so every surface carries the same list for the same gaps.
    for capability, (role, count) in sorted(counts.items(), key=lambda item: item[0].value):
        # The message sends the planner to authoring_aids.<capability>, which
        # carries this same instruction; no instruction means no aid to name.
        if required_control_authoring_instruction(catalog, capability) is None:
            raise ValueError("Required-control coverage finding lacks an authoring selection")
        plugin = selected[capability]
        if plugin is None:
            raise ValueError("Required-control coverage finding lacks a selected plugin")
        missing.append(MissingRequiredControl(capability=capability, role=role, plugin=plugin.name, uncovered_llm_steps=count))
    aids = ", ".join(f"authoring_aids.{control.capability.value}" for control in missing)
    repair = f"Add each control as {aids} describes, in this edit or before it, then try again."
    image_findings = [gap.finding for gap in gaps if gap.finding.reason == "input_media_unsupported"]
    other_findings = [gap.finding for gap in gaps if gap.finding.reason != "input_media_unsupported"]
    # An output finding names fields only when its path already meets a control.
    present = [gap.finding for gap in gaps if gap.finding.role is ControlRole.OUTPUT and gap.finding.protected_fields]
    if present:
        fields = ", ".join(sorted({field for finding in present for field in finding.protected_fields}))
        extend = f"An output control already in the draft does not scan [{fields}]. Use fields: 'all' there, or add the named fields if they still exist at the control"
        repair = f"{extend}, then try again." if len(present) == len(gaps) else f"{extend}. {repair}"
    if image_findings:
        parts = ["Nothing was changed.", *(image_input_refusal_message(finding.component_id) for finding in image_findings)]
        if other_findings:
            parts.append(repair)
        message = " ".join(parts)
    else:
        message = (
            "Nothing was changed. This edit would leave LLM steps without controls this deployment requires; "
            "missing_controls lists each control, its role, its plugin and how many LLM steps are uncovered where this edit opens or widens a gap. "
            f"{repair}"
        )
    message += direct_queue_sources_text([pair for gap in gaps for pair in gap.finding.direct_queue_sources])
    return RequiredControlRefusal(message, tuple(missing))
