"""Closed vocabulary for tool entry and eligibility surfaces."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary import owners
from elspeth.web.composer.tool_dictionary.owners import OwnerRef, YamlOwnerRef

if TYPE_CHECKING:
    from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot


class EntryPath(StrEnum):
    DIRECT = "direct"
    DISCOVERY = "discovery"
    WEB = "web"
    PLANNER = "planner"
    MCP = "mcp"
    APPROVAL_REPLAY = "approval-replay"
    CANONICAL_COMMIT = "canonical-commit"
    FROZEN_RETRY = "frozen-retry"


class AdmissionMode(StrEnum):
    DEFAULT = "default"
    SCHEMA_RAISING = "schema-raising"
    SCHEMA_RETURNING = "schema-returning"
    ADAPTER = "adapter"


class Lifecycle(StrEnum):
    CALL = "call"
    PREVIEW = "preview"
    STAGE = "stage"
    WAIT = "wait"
    ACCEPT = "accept"
    REJECT = "reject"
    RETRY = "retry"
    ALREADY_COMMITTED = "already-committed"


class OfferProfile(StrEnum):
    DIRECT = "direct"
    FULL = "full"
    NARROWED = "narrowed"
    LAST_CHANCE = "last-chance"
    SENIOR = "senior"


class Carrier(StrEnum):
    DIRECT = "direct"
    AUDITED = "audited"
    WEB_TURN = "web-turn"
    PLANNER_TURN = "planner-turn"
    MCP_CALL = "mcp-call"
    LAST_CHANCE = "last-chance"
    REPLY_ONLY = "reply-only"
    SENIOR_HATCH = "senior-hatch"


class Reach(StrEnum):
    ELIGIBLE = "eligible"
    EXCLUDED = "excluded"


class SurfaceCapability(StrEnum):
    LISTED = "listed"
    OFFERED = "offered"
    CALLABLE = "callable"
    STAGEABLE = "stageable"
    REPLAYABLE = "replayable"


@dataclass(frozen=True, slots=True)
class EntryMember:
    path: EntryPath
    dialect: ToolContractDialect | None

    def __post_init__(self) -> None:
        if not isinstance(self.path, EntryPath) or (self.dialect is not None and not isinstance(self.dialect, ToolContractDialect)):
            raise ValueError("entry member requires closed path and dialect values")
        if (self.path in (EntryPath.WEB, EntryPath.PLANNER)) != (self.dialect is not None):
            raise ValueError("only Web and planner entries have a provider dialect layer")


@dataclass(frozen=True, slots=True)
class SurfaceKey:
    member: EntryMember
    admission: AdmissionMode
    lifecycle: Lifecycle
    offer_profile: OfferProfile
    carrier: Carrier


@dataclass(frozen=True, slots=True)
class EligibilityRow:
    surface: SurfaceKey
    capability: SurfaceCapability
    reach: Reach
    authority: OwnerRef
    condition: YamlOwnerRef | None = None
    exclusion_reason: YamlOwnerRef | None = None


@dataclass(frozen=True, slots=True)
class ToolEligibility:
    rows: tuple[EligibilityRow, ...]

    @property
    def members(self) -> tuple[EntryMember, ...]:
        """Count eligible paths once across modes and carriers, never by listing alone."""
        return tuple(
            dict.fromkeys(
                row.surface.member
                for row in self.rows
                if row.reach is Reach.ELIGIBLE
                and row.capability in (SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE)
            )
        )


def eligibility_for(snapshot: RegistrarSnapshot, name: str) -> ToolEligibility:
    """Default policy obligations. A row describes reach, never a witnessed call."""
    if type(name) is not str or name not in snapshot.universe:
        raise ValueError("unknown tool origin")
    rows: list[EligibilityRow] = []

    def add(surface: SurfaceKey, capability: SurfaceCapability, eligible: bool, authority: owners.PythonOwnerRef) -> None:
        rows.append(EligibilityRow(surface, capability, Reach.ELIGIBLE if eligible else Reach.EXCLUDED, authority))

    direct = SurfaceKey(EntryMember(EntryPath.DIRECT, None), AdmissionMode.DEFAULT, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.DIRECT)
    declared = name in snapshot.declared
    add(direct, SurfaceCapability.CALLABLE, declared, owners.DIRECT)
    if declared:
        for mode in (AdmissionMode.SCHEMA_RAISING, AdmissionMode.SCHEMA_RETURNING):
            add(replace(direct, admission=mode), SurfaceCapability.CALLABLE, True, owners.DIRECT)
        add(replace(direct, admission=AdmissionMode.ADAPTER, carrier=Carrier.AUDITED), SurfaceCapability.CALLABLE, True, owners.DIRECT)
    adapter = replace(direct, admission=AdmissionMode.ADAPTER)
    add(
        replace(adapter, member=EntryMember(EntryPath.DISCOVERY, None)),
        SurfaceCapability.CALLABLE,
        name in snapshot.discovery,
        owners.DISCOVERY,
    )
    for path, carrier, listing, dispatch, none, strict in (
        (EntryPath.WEB, Carrier.WEB_TURN, owners.WEB_LIST, owners.WEB_CALL, snapshot.web_none, snapshot.web_strict),
        (EntryPath.PLANNER, Carrier.PLANNER_TURN, owners.PLANNER_LIST, owners.PLANNER_CALL, snapshot.planner_none, snapshot.planner_strict),
    ):
        for dialect, palette in ((ToolContractDialect.NONE, none), (ToolContractDialect.OPENAI_STRICT, strict)):
            surface = SurfaceKey(EntryMember(path, dialect), AdmissionMode.ADAPTER, Lifecycle.CALL, OfferProfile.FULL, carrier)
            callable_here = (
                name in snapshot.flat or name in snapshot.planner[1:]
                if path is EntryPath.WEB
                else name in snapshot.planner_discovery or name in snapshot.planner
            )
            # When the planner gives up, a senior model gets the same tools once more. It ends where the planner asks again.
            senior = replace(surface, offer_profile=OfferProfile.SENIOR, carrier=Carrier.SENIOR_HATCH)
            for stage in (surface, senior) if path is EntryPath.PLANNER else (surface,):
                add(stage, SurfaceCapability.LISTED, name in palette, listing)
                add(stage, SurfaceCapability.OFFERED, name in palette, listing)
                add(stage, SurfaceCapability.CALLABLE, callable_here, dispatch)
            if path is EntryPath.WEB and declared:
                add(replace(surface, lifecycle=Lifecycle.STAGE), SurfaceCapability.STAGEABLE, name in snapshot.proposal, owners.PROPOSAL)
    mcp = replace(adapter, member=EntryMember(EntryPath.MCP, None), carrier=Carrier.MCP_CALL)
    add(mcp, SurfaceCapability.LISTED, name in snapshot.mcp, snapshot.owner_refs[2])
    add(mcp, SurfaceCapability.CALLABLE, name in snapshot.mcp, owners.MCP_CALL)
    if declared:
        replay = replace(adapter, member=EntryMember(EntryPath.APPROVAL_REPLAY, None), carrier=Carrier.AUDITED, lifecycle=Lifecycle.ACCEPT)
        add(replay, SurfaceCapability.REPLAYABLE, name in snapshot.proposal, owners.PROPOSAL)
        if name == "set_pipeline":
            add(replace(replay, member=EntryMember(EntryPath.CANONICAL_COMMIT, None)), SurfaceCapability.REPLAYABLE, True, owners.COMMIT)
            add(
                replace(replay, member=EntryMember(EntryPath.FROZEN_RETRY, None), lifecycle=Lifecycle.RETRY),
                SurfaceCapability.REPLAYABLE,
                True,
                owners.RETRY,
            )
    return ToolEligibility(tuple(rows))
