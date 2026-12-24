"""Config-derived binding facts for reading group settlement from the audit record.

``GroupBindingView`` crosses layers: the checkpoint resume gate builds it from
the builder's group-binding registry, and the Landscape settlement reads and
the engine's barrier coordination read it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import freeze_fields

__all__ = ["GroupBindingView"]


@dataclass(frozen=True, slots=True)
class GroupBindingView:
    """Config-derived binding facts for reading group settlement from the audit record.

    Built from the builder's group-binding registry by
    ``elspeth.core.checkpoint.recovery.group_binding_view_from_bindings``;
    unit tests construct it directly. Boundness is a config fact, never a
    durable one: ``group_records`` carries no binding column.

    ``coalesce_closer_nodes`` and ``collector_closer_nodes`` map a bound
    closer's name to its node id. Row-union closers appear in neither,
    because a failed row-union group is not recognised here.
    ``require_all_collectors`` identifies collectors whose entirely lost
    nonempty roster must produce a failure verdict.
    """

    fork_branch_closers: Mapping[str, str]
    fork_branch_rosters: Mapping[str, tuple[str, ...]]
    scope_opener_closers: Mapping[str, str]
    coalesce_closer_nodes: Mapping[str, str]
    collector_closer_nodes: Mapping[str, str]
    require_all_collectors: frozenset[str]
    # Direct repository callers may have bindings without a graph's computed regions.
    enclosing_fork_closers: Mapping[str, str] | None = None
    enclosing_expand_closers: Mapping[str, str] | None = None
    fork_rosters_by_closer: Mapping[str, tuple[str, ...]] = field(init=False, repr=False, compare=False)
    closer_frame_kinds: Mapping[str, FrameKind] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        rosters = {self.fork_branch_closers[branch]: roster for branch, roster in self.fork_branch_rosters.items()}
        fork_closers = set(self.fork_branch_closers.values())
        expand_closers = set(self.scope_opener_closers.values())
        if conflicting_closers := fork_closers & expand_closers:
            raise AuditIntegrityError(f"Closers bind both FORK and EXPAND frames: {sorted(conflicting_closers)}.")
        object.__setattr__(self, "fork_rosters_by_closer", rosters)
        object.__setattr__(
            self,
            "closer_frame_kinds",
            {**dict.fromkeys(fork_closers, FrameKind.FORK), **dict.fromkeys(expand_closers, FrameKind.EXPAND)},
        )
        freeze_fields(
            self,
            "fork_branch_closers",
            "fork_branch_rosters",
            "scope_opener_closers",
            "coalesce_closer_nodes",
            "collector_closer_nodes",
            "enclosing_fork_closers",
            "enclosing_expand_closers",
            "fork_rosters_by_closer",
            "closer_frame_kinds",
        )

    def escalation_candidate_closers(self) -> frozenset[str]:
        """Only children with a bound parent qualify when the graph is known."""
        if self.enclosing_fork_closers is not None or self.enclosing_expand_closers is not None:
            return frozenset(self.enclosing_fork_closers or ()) | frozenset(self.enclosing_expand_closers or ())
        # Without computed regions, a parent and child still require two
        # distinct bindings. Their relationship is checked against lineage.
        if len(self.closer_frame_kinds) < 2:
            return frozenset()
        return frozenset(self.coalesce_closer_nodes) | frozenset(self.collector_closer_nodes)

    def matches_parent(self, child: str, parent: str, kind: FrameKind) -> bool:
        """Require the direct parent from the graph whenever regions were supplied."""
        if child == parent or parent not in self.closer_frame_kinds or self.closer_frame_kinds[parent] is not kind:
            return False
        if self.enclosing_fork_closers is None and self.enclosing_expand_closers is None:
            return True
        parents = self.enclosing_fork_closers if kind is FrameKind.FORK else self.enclosing_expand_closers
        return parents is not None and child in parents and parents[child] == parent
