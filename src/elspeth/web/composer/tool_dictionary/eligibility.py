"""Closed vocabulary for tool entry and eligibility surfaces."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.owners import OwnerRef, YamlOwnerRef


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
