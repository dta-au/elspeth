"""Pure G4 inventory checker over an independently supplied registrar snapshot."""

from __future__ import annotations

from dataclasses import dataclass

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.tool_dictionary.eligibility import EntryMember, EntryPath
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, Registrar
from elspeth.web.composer.tool_dictionary.records import ClaimRef, InventoryRecord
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

    @property
    def universe(self) -> frozenset[str]:
        return frozenset((*self.declared, *self.async_names, *self.mcp, *self.planner))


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


def check_inventory(snapshot: RegistrarSnapshot, entries: tuple[EntryDocument, ...], backlog: Backlog) -> tuple[InventoryRecord, ...]:
    """Compare the imported denominator with actual reviewed entry stems and debt members."""
    for family in (snapshot.declared, snapshot.async_names, snapshot.mcp, snapshot.planner):
        if len(family) != len(set(family)):
            raise ValueError("duplicate name within registrar family")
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
    claims = {ClaimRef(entry.namespace, claim.id) for entry in entries for claim in entry.claims}
    check_backlog_members(backlog, frozenset(claims))
    records: list[InventoryRecord] = []
    for entry in entries:
        name = entry.namespace.value
        if not entry.claims:
            raise ValueError(f"{name} requires a reviewed obligation")
        if name in snapshot.declared:
            registrar = Registrar.DECLARED
        elif name in snapshot.async_names:
            registrar = Registrar.ASYNC
        elif name in snapshot.mcp:
            registrar = Registrar.MCP_MANAGEMENT
        else:
            registrar = Registrar.PLANNER_CONTROL
        members = [EntryMember(EntryPath.DIRECT, None)] if name in snapshot.declared else []
        if name in snapshot.discovery:
            members.append(EntryMember(EntryPath.DISCOVERY, None))
        if name in snapshot.web_none:
            members.append(EntryMember(EntryPath.WEB, ToolContractDialect.NONE))
        if name in snapshot.web_strict:
            members.append(EntryMember(EntryPath.WEB, ToolContractDialect.OPENAI_STRICT))
        if name in snapshot.planner_none:
            members.append(EntryMember(EntryPath.PLANNER, ToolContractDialect.NONE))
        if name in snapshot.planner_strict:
            members.append(EntryMember(EntryPath.PLANNER, ToolContractDialect.OPENAI_STRICT))
        if name in snapshot.mcp:
            members.append(EntryMember(EntryPath.MCP, None))
        kind = kinds[name] if registrar is Registrar.DECLARED else None
        records.append(
            InventoryRecord(
                entry.namespace, registrar, kind, tuple(ClaimRef(entry.namespace, claim.id) for claim in entry.claims), tuple(members)
            )
        )
    return tuple(records)
