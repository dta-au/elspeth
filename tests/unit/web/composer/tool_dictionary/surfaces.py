"""Live tool registrations and the ways a test can call each tool."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from pydantic import JsonValue

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tools.declarations import ToolKind


class Registrar(StrEnum):
    DECLARED = "declared"
    ASYNC = "async"
    MCP_MANAGEMENT = "mcp-management"
    PLANNER_CONTROL = "planner-control"


@dataclass(frozen=True, slots=True)
class ToolId:
    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.isidentifier():
            raise ValueError("tool identity must be a nonempty Python identifier")


@dataclass(frozen=True, slots=True)
class ObservationRef:
    tool: ToolId
    case_id: str
    variant_id: str


def _unique_json_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate JSON object key")
    return dict(pairs)


def _refuse_json_constant(token: str) -> JsonValue:
    raise ValueError(f"non-JSON constant {token}")


@dataclass(frozen=True, slots=True)
class RegistrarSnapshot:
    declared: tuple[str, ...]
    async_names: tuple[str, ...]
    mcp: tuple[str, ...]
    planner: tuple[str, ...]
    declared_kinds: tuple[tuple[str, ToolKind], ...]
    discovery: tuple[str, ...]
    web_none: tuple[str, ...]
    web_strict: tuple[str, ...]
    planner_none: tuple[str, ...]
    planner_strict: tuple[str, ...]
    flat: tuple[str, ...]
    dispatch_kinds: tuple[tuple[str, ToolKind], ...]
    mcp_management: tuple[str, ...]
    planner_discovery: tuple[str, ...]
    proposal: tuple[str, ...]

    @property
    def universe(self) -> frozenset[str]:
        return frozenset((*self.declared, *self.async_names, *self.mcp, *self.planner))

    def origins(self) -> dict[str, Registrar]:
        """Validate primary ownership separately from re-export and offer order."""
        origins: dict[str, Registrar] = {}
        for source, names in (
            (Registrar.DECLARED, self.declared),
            (Registrar.ASYNC, self.async_names),
            (Registrar.MCP_MANAGEMENT, self.mcp_management),
            (Registrar.PLANNER_CONTROL, self.planner),
        ):
            for name in names:
                if type(name) is not str or not name.isidentifier() or name in origins:
                    raise ValueError(f"invalid or conflicting registrar origin: {name}")
                origins[name] = source
        kinds = dict(self.declared_kinds)
        if kinds.keys() != set(self.declared) or len(kinds) != len(self.declared_kinds):
            raise ValueError("declared kinds do not pair one-to-one with declared names")
        for pairs in (self.declared_kinds, self.dispatch_kinds):
            if any(type(name) is not str or type(kind) is not ToolKind for name, kind in pairs):
                raise ValueError("invalid declared name or kind")
        if any(type(name) is not str for name in (*self.flat, *self.planner_discovery)):
            raise ValueError("invalid flat or planner discovery name")
        if set(self.flat) != kinds.keys() | set(self.async_names) or len(self.flat) != len(kinds) + len(self.async_names):
            raise ValueError("flat definitions disagree with declared and async registrars")
        if self.dispatch_kinds != tuple((name, kinds[name]) for name in self.flat if name in kinds):
            raise ValueError("declared kinds disagree with dispatch")
        reads = (ToolKind.DISCOVERY, ToolKind.BLOB_DISCOVERY, ToolKind.SECRET_DISCOVERY)
        discovery = tuple(name for name, kind in self.dispatch_kinds if kind in reads)
        if not set(self.planner_discovery) <= set(discovery):
            raise ValueError("planner_discovery includes a non-discovery tool")
        core = tuple(name for name, kind in self.dispatch_kinds if kind in (ToolKind.DISCOVERY, ToolKind.MUTATION))
        proposal = tuple(
            name for name, kind in self.dispatch_kinds if kind not in reads and name not in ("create_blob", "report_composer_bug")
        )
        # The Web cache anchor stays last. Planner puts its terminal after recovery.
        web = (*self.flat[:-1], *self.planner[1:], *self.flat[-1:])
        planner = (*self.planner_discovery, *self.planner[1:], *self.planner[:1])
        for field, actual, expected in (
            ("async_names", self.async_names, tuple(name for name in self.flat if name not in kinds)),
            ("discovery", self.discovery, discovery),
            ("proposal", self.proposal, proposal),
            ("mcp", self.mcp, (*core, *self.mcp_management)),
            ("web_none", self.web_none, web),
            ("web_strict", self.web_strict, web),
            ("planner_none", self.planner_none, planner),
            ("planner_strict", self.planner_strict, planner),
        ):
            if actual != expected or len(set(actual)) != len(actual) or any(type(name) is not str for name in actual):
                raise ValueError(f"{field} differs from ordered registrar projection")
        return origins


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
    STAGE = "stage"
    ACCEPT = "accept"
    RETRY = "retry"


class OfferProfile(StrEnum):
    DIRECT = "direct"
    FULL = "full"
    NARROWED = "narrowed"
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

    def add(surface: SurfaceKey, capability: SurfaceCapability, eligible: bool) -> None:
        rows.append(EligibilityRow(surface, capability, Reach.ELIGIBLE if eligible else Reach.EXCLUDED))

    direct = SurfaceKey(EntryMember(EntryPath.DIRECT, None), AdmissionMode.DEFAULT, Lifecycle.CALL, OfferProfile.DIRECT, Carrier.DIRECT)
    declared = name in snapshot.declared
    add(direct, SurfaceCapability.CALLABLE, declared)
    if declared:
        for mode in (AdmissionMode.SCHEMA_RAISING, AdmissionMode.SCHEMA_RETURNING):
            add(replace(direct, admission=mode), SurfaceCapability.CALLABLE, True)
        add(replace(direct, admission=AdmissionMode.ADAPTER, carrier=Carrier.AUDITED), SurfaceCapability.CALLABLE, True)
    adapter = replace(direct, admission=AdmissionMode.ADAPTER)
    add(
        replace(adapter, member=EntryMember(EntryPath.DISCOVERY, None)),
        SurfaceCapability.CALLABLE,
        name in snapshot.discovery,
    )
    for path, carrier, none, strict in (
        (EntryPath.WEB, Carrier.WEB_TURN, snapshot.web_none, snapshot.web_strict),
        (EntryPath.PLANNER, Carrier.PLANNER_TURN, snapshot.planner_none, snapshot.planner_strict),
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
                add(stage, SurfaceCapability.LISTED, name in palette)
                add(stage, SurfaceCapability.OFFERED, name in palette)
                add(stage, SurfaceCapability.CALLABLE, callable_here)
            if path is EntryPath.WEB and declared:
                add(replace(surface, lifecycle=Lifecycle.STAGE), SurfaceCapability.STAGEABLE, name in snapshot.proposal)
    mcp = replace(adapter, member=EntryMember(EntryPath.MCP, None), carrier=Carrier.MCP_CALL)
    add(mcp, SurfaceCapability.LISTED, name in snapshot.mcp)
    add(mcp, SurfaceCapability.CALLABLE, name in snapshot.mcp)
    if declared:
        replay = replace(adapter, member=EntryMember(EntryPath.APPROVAL_REPLAY, None), carrier=Carrier.AUDITED, lifecycle=Lifecycle.ACCEPT)
        add(replay, SurfaceCapability.REPLAYABLE, name in snapshot.proposal)
        if name == "set_pipeline":
            add(replace(replay, member=EntryMember(EntryPath.CANONICAL_COMMIT, None)), SurfaceCapability.REPLAYABLE, True)
            add(
                replace(replay, member=EntryMember(EntryPath.FROZEN_RETRY, None), lifecycle=Lifecycle.RETRY),
                SurfaceCapability.REPLAYABLE,
                True,
            )
    return ToolEligibility(tuple(rows))


def executable_surfaces(snapshot: RegistrarSnapshot, name: str) -> tuple[SurfaceKey, ...]:
    snapshot.origins()
    return tuple(
        row.surface
        for row in eligibility_for(snapshot, name).rows
        if row.reach is Reach.ELIGIBLE
        and row.capability in (SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE)
    )
