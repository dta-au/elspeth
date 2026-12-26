"""Pure G4 inventory checker over an independently supplied registrar snapshot."""

from __future__ import annotations

from dataclasses import dataclass

from elspeth.web.composer.tool_dictionary.eligibility import eligibility_for
from elspeth.web.composer.tool_dictionary.owners import REGISTRAR_OWNERS, PythonOwnerRef, Registrar
from elspeth.web.composer.tool_dictionary.records import ClaimRef, FloorAssessment, InventoryRecord, evaluate_inventory
from elspeth.web.composer.tool_dictionary.yaml_contracts import Backlog, EntryDocument
from elspeth.web.composer.tools.declarations import ToolKind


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
    owner_refs: tuple[PythonOwnerRef, PythonOwnerRef, PythonOwnerRef, PythonOwnerRef]
    flat: tuple[str, ...]
    dispatch_kinds: tuple[tuple[str, ToolKind], ...]
    mcp_management: tuple[str, ...]
    planner_discovery: tuple[str, ...]
    proposal: tuple[str, ...]
    # Each tool that a strict request sends with "strict": false, and the open objects in its arguments.
    not_strict: tuple[tuple[str, tuple[str, ...]], ...]
    # The tools whose declaration names data for a failed call.
    data_on_failure: tuple[str, ...]

    @property
    def universe(self) -> frozenset[str]:
        return frozenset((*self.declared, *self.async_names, *self.mcp, *self.planner))

    def origins(self) -> dict[str, Registrar]:
        """Validate primary ownership separately from re-export and offer order."""
        if self.owner_refs != REGISTRAR_OWNERS or any(
            type(ref.symbol.module) is not str or type(ref.symbol.qualname) is not str for ref in self.owner_refs
        ):
            raise ValueError("registrar owner mismatch")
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


class BacklogMismatch(ValueError):
    def __init__(self, missing: frozenset[ClaimRef], unexpected: frozenset[ClaimRef]) -> None:
        self.missing = missing
        self.unexpected = unexpected
        super().__init__(
            f"backlog mismatch: missing {sorted(str(item) for item in missing)}; unexpected {sorted(str(item) for item in unexpected)}"
        )


def check_backlog_members(backlog: Backlog, computed_outstanding: frozenset[ClaimRef]) -> None:
    """Compare exact debt members, including a synthetic resolved-member control."""
    if any(member.claim.namespace != member.tool for member in backlog.outstanding):
        raise ValueError("backlog claim namespace differs from tool")
    if len(backlog.outstanding) != len(set(backlog.outstanding)):
        raise ValueError("duplicate backlog identity")
    actual = {member.claim for member in backlog.outstanding}
    if actual != computed_outstanding:
        raise BacklogMismatch(frozenset(computed_outstanding - actual), frozenset(actual - computed_outstanding))


def inventory_records(snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...]) -> tuple[InventoryRecord, ...]:
    """Compare the imported denominator with the actual reviewed entry stems."""
    for label, family in (
        ("declared", snapshot.declared),
        ("async", snapshot.async_names),
        ("mcp", snapshot.mcp),
        ("planner", snapshot.planner),
    ):
        if len(family) != len(set(family)):
            raise ValueError(f"duplicate name within registrar family: {label}")
    kinds = dict(snapshot.declared_kinds)
    if len(snapshot.declared_kinds) != len(kinds) or kinds.keys() != set(snapshot.declared):
        raise ValueError("declared kinds do not pair one-to-one with declared names")
    stems = tuple(entry.namespace.value for entry in entries)
    if len(stems) != len(set(stems)):
        raise ValueError("duplicate entry namespace")
    missing = snapshot.universe - set(stems)
    extra = set(stems) - snapshot.universe
    if missing or extra:
        raise ValueError(f"missing entries: {sorted(missing)}; orphan entries: {sorted(extra)}")
    for entry in entries:
        if len(entry.claims) != len({claim.id for claim in entry.claims}):
            raise ValueError(f"duplicate claim identity: {entry.namespace.value}")
    origins = snapshot.origins()
    records: list[InventoryRecord] = []
    for entry in entries:
        name = entry.namespace.value
        registrar = origins[name]
        members = eligibility_for(snapshot, name).members
        kind = kinds[name] if registrar is Registrar.DECLARED else None
        records.append(
            InventoryRecord(entry.namespace, registrar, kind, tuple(ClaimRef(entry.namespace, claim.id) for claim in entry.claims), members)
        )
    return tuple(records)


def _check_strict_form(snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...]) -> None:
    """A stored record says whether its tool was sent in the strict form. A person has to have said the same, and why."""
    live = dict(snapshot.not_strict)
    for entry in entries:
        name = entry.namespace.value
        opens = live[name] if name in live else ()
        if entry.not_strict_because_open != opens:
            raise ValueError(
                f"the claim file and the live tool disagree on the strict form: {name}: "
                f"file {list(entry.not_strict_because_open)}, tool {list(opens)}"
            )


def check_inventory(
    snapshot: RegistrarSnapshot,
    entries: tuple[EntryDocument, ...],
    backlog: Backlog,
    assessments: tuple[FloorAssessment, ...] = (),
) -> tuple[InventoryRecord, ...]:
    """Hold the backlog to exactly the claims the proof still owes. A tool without an assessment owes them all."""
    records = inventory_records(snapshot, entries)
    _check_strict_form(snapshot, entries)
    proofs = {assessment.tool: assessment for assessment in assessments}
    if len(proofs) != len(assessments) or not proofs.keys() <= {record.tool for record in records}:
        raise ValueError("duplicate or unknown assessment")
    owed = {
        claim
        for record in records
        for claim in evaluate_inventory(record, proofs[record.tool] if record.tool in proofs else None).outstanding
    }
    check_backlog_members(backlog, frozenset(owed))
    for record in records:
        if not record.claims:
            raise ValueError(f"{record.tool.value} requires a reviewed obligation")
    return records
