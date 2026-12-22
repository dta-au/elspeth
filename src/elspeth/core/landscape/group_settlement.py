"""Durable reads of a bound group's settlement and of the loss a failed group owes.

Shared settlement reads serve four callers:

- escalation staging during intake asks whether a failed group's roster has
  settled and which token is the enclosing member its loss names;
- the resume entry gate asks whether a member that is neither lost, live nor
  arrived can still be settled by a resumed run, because a group inside it
  failed or still owes a failure verdict, and its loss has not been written yet;
- the first intake pass after a restore asks which failed groups still owe
  their enclosing member that loss, and parks each one for staging;
- the resume arm reads those same failed groups to choose between processing
  and finalizing without processing.

A failed group is recognised from the audit record alone. Its closer is a
bound coalesce or collector. Every roster member is lost or has a completed
carrier that did not hand off to another fork or expansion. The closer
released no member and the failure is on record. A coalesce has lost every
member or has a loss and a completed state at its closer. A collector has
its recorded group failure for a
nonempty expansion. A ``best_effort`` collector that loses every member
closes without a failure record. Its
complete loss roster proves a distinct obligation to the enclosing member.
Row unions are not covered.

The enclosing member can be a fork branch or a collector item. An expansion's
durable opener identifies its closer even before a resumed process registers it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind, GroupSettlementReason, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.scheduler import GROUP_FAILED_REASON

if TYPE_CHECKING:
    from elspeth.core.landscape.data_flow_repository import DataFlowRepository
    from elspeth.core.landscape.execution_repository import ExecutionRepository
    from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
    from elspeth.core.landscape.scheduler.restore_read_model import GroupRecordRow
    from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository

__all__ = ["FailedGroup", "GroupSettlementReads", "assert_expand_member_count"]


def assert_expand_member_count(*, run_id: str, group_id: str, declared: int, minted: int) -> None:
    """Check the roster count written in the same transaction as the member frames."""
    if minted != declared:
        raise AuditIntegrityError(
            f"Expand group {group_id!r} in run {run_id!r}: group_records.member_count="
            f"{declared} but {minted} distinct member frames exist. "
            "Roster cross-check failed (spec §5)."
        )


@dataclass(frozen=True, slots=True)
class FailedGroup:
    """A closed group that still owes its enclosing member a loss.

    An entirely lost best_effort roster owes a loss without a collector failure.
    """

    closer_name: str
    group_id: str
    enclosing: LineageFrame
    enclosing_closer_name: str
    all_members_lost: bool = False


class GroupSettlementReads:
    """Read whether a bound group settled, and what its failure owes the group around it."""

    def __init__(
        self,
        *,
        execution: ExecutionRepository,
        data_flow: DataFlowRepository,
        scheduler: TokenSchedulerRepository,
        memoize_lineage_for_pass: bool = False,
    ) -> None:
        self._execution = execution
        self._data_flow = data_flow
        self._scheduler = scheduler
        # Restore readers may reuse successful checks within a single pass.
        self._checked_group_lineage: set[tuple[str, str]] | None = set() if memoize_lineage_for_pass else None

    def lost_members(self, *, run_id: str, closer_name: str, group_id: str, kind: FrameKind) -> frozenset[str]:
        """Every member of one group named in ``group_losses`` at its closer, adopted or not."""
        return frozenset(
            loss.member_key
            for loss in self._scheduler.list_group_losses(
                run_id=run_id, closer_names=frozenset({closer_name}), group_id=group_id, verify_lineage=True, frame_kind=kind
            )
        )

    def roster_settled(self, *, run_id: str, closer_name: str, group_id: str, kind: FrameKind, fork_roster: tuple[str, ...]) -> bool:
        """Whether every minted member of a group has durably closed.

        A member is closed by a ``group_losses`` row or by a completed
        ``token_outcomes`` row for the token that carries it. A fork roster
        is the binding's declared ``fork_roster``; an expand roster is minted
        at runtime, so it is read from ``token_lineage_frames`` and checked
        against ``group_records.member_count``.

        A completed fork or expansion opener only handed off the member.
        Success replaces it with a successor at this frame. Failure must
        reach this member as a loss before the group can escalate.
        """
        return self._carriers_completed(
            run_id=run_id, closer_name=closer_name, group_id=group_id, kind=kind, fork_roster=fork_roster, include_openers=False
        )

    def _carriers_completed(
        self, *, run_id: str, closer_name: str, group_id: str, kind: FrameKind, fork_roster: tuple[str, ...], include_openers: bool
    ) -> bool:
        if kind is FrameKind.FORK:
            roster = fork_roster
        else:
            roster = self._execution.member_keys_for_group(run_id=run_id, group_id=group_id)
            record = self._execution.get_group_record(run_id=run_id, group_id=group_id)
            if record is None:
                raise AuditIntegrityError(
                    f"EXPAND group {group_id!r} (run {run_id!r}) roster mismatch: "
                    "group_records.member_count=None, "
                    f"DISTINCT token_lineage_frames.member_key count={len(roster)}."
                )
            assert_expand_member_count(run_id=run_id, group_id=group_id, declared=record.member_count, minted=len(roster))
        settled_members = self.lost_members(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=kind)
        for member_key in roster:
            if member_key in settled_members:
                continue
            token_id = self._execution.resolve_group_member_token(run_id=run_id, kind=kind, group_id=group_id, member_key=member_key)
            outcome = self._data_flow.get_token_outcome(token_id)
            if outcome is None or not outcome.completed:
                return False
            if not include_openers and outcome.path in (TerminalPath.FORK_PARENT, TerminalPath.EXPAND_PARENT):
                return False
        return True

    def opener_token_id(self, *, run_id: str, group_id: str) -> str:
        """The opener of a group referenced by a failure verdict."""
        record = self._execution.get_group_record(run_id=run_id, group_id=group_id)
        if record is None:
            raise AuditIntegrityError(
                f"Escalation for group {group_id!r} (run {run_id!r}) has no group_records row — "
                "the ledger references a group the audit trail never minted."
            )
        return record.opener_token_id

    def escalated_member_token(self, *, run_id: str, failed_group_id: str, enclosing: LineageFrame) -> str:
        """The one token an escalated loss is recorded against.

        It is the token that carries the enclosing frame now, resolved by the
        same ``resolve_group_member_token`` the in-claim escalation uses, so
        the two escalation write sites cannot disagree on a natural key. It
        must be the failed group's opener: the opener is the enclosing member
        the group consumed, and a group that failed minted no successor.

        Raises:
            AuditIntegrityError: The failed group has no ``group_records``
                row, or the token at the enclosing frame is not its opener.
        """
        opener_token_id = self.opener_token_id(run_id=run_id, group_id=failed_group_id)
        resolved = self._execution.resolve_group_member_token(
            run_id=run_id, kind=enclosing.kind, group_id=enclosing.group_id, member_key=enclosing.member_key
        )
        if resolved != opener_token_id:
            raise AuditIntegrityError(
                f"Escalation for failed group {failed_group_id!r} (run {run_id!r}): the live token at the "
                f"enclosing frame {enclosing!r} is {resolved!r}, but the failed group's opener is "
                f"{opener_token_id!r}; the opener and the minted lineage disagree."
            )
        return resolved

    def failed_groups(self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel) -> tuple[FailedGroup, ...]:
        """Read the current set of failed groups that need re-parking at intake."""
        return tuple(self._iter_failed_groups(run_id=run_id, bindings=bindings, restore=restore))

    def has_owed_group_failure(self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel) -> bool:
        """Stop at the first failed group whose enclosing member is owed a loss."""
        candidates = self._iter_failed_groups(run_id=run_id, bindings=bindings, restore=restore)
        return next(candidates, None) is not None

    def _iter_failed_groups(self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel) -> Iterator[FailedGroup]:
        """Every failed bound group whose enclosing bound member has no loss yet.

        Candidates come from coalesce losses, recorded collector failures
        and complete loss rosters at best_effort collectors. A
        group with no enclosing bound frame owes nothing, and neither does
        one whose enclosing member is already lost.

        Raises:
            AuditIntegrityError: A candidate group has no ``group_records``
                row, its loss names a closer that is not the group's own, or
                the token at its enclosing frame is not its opener.
        """
        candidate_closers = bindings.escalation_candidate_closers()
        if not candidate_closers:
            return
        candidates = restore.group_failure_candidates(
            run_id=run_id,
            coalesce_closer_nodes={name: node for name, node in bindings.coalesce_closer_nodes.items() if name in candidate_closers},
            collector_by_node={node: name for name, node in bindings.collector_closer_nodes.items() if name in candidate_closers},
            best_effort_by_opener={
                opener: name
                for opener, name in bindings.scope_opener_closers.items()
                if name in candidate_closers and name not in bindings.require_all_collectors
            },
            empty_collector_by_opener={
                opener: bindings.collector_closer_nodes[name]
                for opener, name in bindings.scope_opener_closers.items()
                if name in candidate_closers and name in bindings.require_all_collectors
            },
            scope_opener_nodes=tuple(bindings.scope_opener_closers),
            fork_branch_closers=bindings.fork_branch_closers,
            enclosing_fork_closers=bindings.enclosing_fork_closers,
            check_group_lineage=lambda group_id: self._check_group_lineage(run_id=run_id, group_id=group_id),
        )
        closer_for_frame = partial(self._frame_closer, run_id=run_id, bindings=bindings, restore=restore)
        for closer_name, group_id in candidates:
            record = restore.get_group_record(run_id=run_id, group_id=group_id)
            if record is None:
                self._check_group_lineage(run_id=run_id, group_id=group_id)
                raise AuditIntegrityError(
                    f"Failure evidence for group {group_id!r} (run {run_id!r}) names a group with no group_records row."
                )
            kind = FrameKind(record.kind)
            own_closer = self._group_closer(run_id=run_id, group_id=group_id, kind=kind, bindings=bindings, restore=restore)
            if own_closer != closer_name:
                raise AuditIntegrityError(
                    f"Failure evidence for group {group_id!r} (run {run_id!r}) is recorded at closer {closer_name!r}, "
                    f"but the group's bound closer is {own_closer!r}."
                )
            closed_without_release = self._closed_without_release(
                run_id=run_id, closer_name=closer_name, group_id=group_id, kind=kind, bindings=bindings, restore=restore
            )
            if not closed_without_release and closer_name not in bindings.collector_closer_nodes:
                continue
            all_lost = self._best_effort_all_lost(closer_name=closer_name, record=record, bindings=bindings, restore=restore)
            if not all_lost and not self._failure_on_record(
                run_id=run_id,
                closer_name=closer_name,
                group_id=group_id,
                declared=record.member_count,
                bindings=bindings,
                restore=restore,
            ):
                continue
            if not closed_without_release:
                continue
            enclosing = self.enclosing_frame(
                run_id=run_id, group_id=group_id, closer_for_frame=closer_for_frame, opener_token_id=record.opener_token_id
            )
            if enclosing is None:
                continue
            frame, enclosing_closer = enclosing
            if not bindings.matches_parent(closer_name, enclosing_closer, frame.kind):
                raise AuditIntegrityError(
                    f"Group {group_id!r} at {closer_name!r} has enclosing closer {enclosing_closer!r} contrary to the bound regions."
                )
            token_id = self.escalated_member_token(run_id=run_id, failed_group_id=group_id, enclosing=frame)
            losses = self._scheduler.list_group_losses(
                run_id=run_id,
                closer_names=frozenset({enclosing_closer}),
                group_id=frame.group_id,
                verify_lineage=True,
                frame_kind=frame.kind,
            )
            delivery = next((loss for loss in losses if loss.member_key == frame.member_key), None)
            if delivery is None:
                yield FailedGroup(
                    closer_name=closer_name,
                    group_id=group_id,
                    enclosing=frame,
                    enclosing_closer_name=enclosing_closer,
                    all_members_lost=all_lost,
                )
                continue
            if delivery.token_id != token_id:
                raise AuditIntegrityError(f"Enclosing loss for group {group_id!r} names {delivery.token_id!r}, not opener {token_id!r}.")
            if closer_name in bindings.collector_closer_nodes and closer_name not in bindings.require_all_collectors:
                expected = GroupSettlementReason.ALL_MEMBERS_LOST.value if all_lost else GROUP_FAILED_REASON
                if delivery.reason != expected:
                    raise AuditIntegrityError(
                        f"Enclosing loss for collector group {group_id!r} has reason {delivery.reason!r}, expected {expected!r}."
                    )

    def member_recoverable(
        self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel, member: LineageFrame
    ) -> bool:
        """Whether a resumed run will settle a member that is neither lost, live nor arrived.

        It will when a bound group the member encloses directly has failed on
        record: the first intake pass after the restore parks that failure
        and stages the member's loss. A nonempty require_all collector roster
        that is entirely lost can also write its verdict during restore intake.
        A coalesce group whose own members are all terminal, with none
        released, also counts when one of those
        members is recoverable in turn: its loss is staged first, and the
        group then fails on it. For a collector without a verdict every
        missing item must be recoverable that way to prove total loss.
        The walk descends one nesting level per step.

        Raises:
            AuditIntegrityError: The walk reaches a group twice, or the token
                at the member's frame is not the failed group's opener.
        """
        return self._recoverable(run_id=run_id, bindings=bindings, restore=restore, member=member, visited=frozenset())

    def _recoverable(
        self,
        *,
        run_id: str,
        bindings: GroupBindingView,
        restore: BarrierRestoreReadModel,
        member: LineageFrame,
        visited: frozenset[str],
    ) -> bool:
        for record in restore.groups_opened_under(run_id=run_id, group_id=member.group_id, member_key=member.member_key):
            if record.group_id in visited:
                raise AuditIntegrityError(
                    f"Group {record.group_id!r} (run {run_id!r}) is reached twice while walking down from member "
                    f"{member!r}; lineage frames cannot form a cycle."
                )
            kind = FrameKind(record.kind)
            closer_name = self._group_closer(run_id=run_id, group_id=record.group_id, kind=kind, bindings=bindings, restore=restore)
            if closer_name is None:
                continue
            # ENTRY can descend into completed openers to prove an owed
            # loss recursively, before their enclosing roster has settled.
            if not self._closed_without_release(
                run_id=run_id,
                closer_name=closer_name,
                group_id=record.group_id,
                kind=kind,
                bindings=bindings,
                restore=restore,
                include_openers=True,
            ):
                continue
            all_lost = self._best_effort_all_lost(closer_name=closer_name, record=record, bindings=bindings, restore=restore)
            recorded_failure = self._failure_on_record(
                run_id=run_id,
                closer_name=closer_name,
                group_id=record.group_id,
                declared=record.member_count,
                bindings=bindings,
                restore=restore,
            )
            # Empty expansions settle through the opener's filter disposition.
            if kind is FrameKind.EXPAND and record.member_count == 0:
                continue
            enclosing = self.enclosing_frame(
                run_id=run_id,
                group_id=record.group_id,
                closer_for_frame=partial(self._frame_closer, run_id=run_id, bindings=bindings, restore=restore),
                opener_token_id=record.opener_token_id,
            )
            if enclosing is None or enclosing[0] != member:
                continue
            if not bindings.matches_parent(closer_name, enclosing[1], member.kind):
                continue
            self.escalated_member_token(run_id=run_id, failed_group_id=record.group_id, enclosing=member)
            if recorded_failure or all_lost:
                return True
            if self.all_lost_collector_owes_verdict(closer_name=closer_name, record=record, bindings=bindings, restore=restore):
                return True
            if kind is FrameKind.EXPAND:
                # A collector without a verdict can still lose its entire
                # roster. Require a proven obligation for every missing item.
                lost = self.lost_members(run_id=run_id, closer_name=closer_name, group_id=record.group_id, kind=kind)
                missing = set(self._execution.member_keys_for_group(run_id=run_id, group_id=record.group_id)) - lost
                if missing and all(
                    self._recoverable(
                        run_id=run_id,
                        bindings=bindings,
                        restore=restore,
                        member=LineageFrame(kind=kind, group_id=record.group_id, member_key=key),
                        visited=visited | {record.group_id},
                    )
                    for key in missing
                ):
                    return True
                continue
            for member_key in _fork_roster(bindings, closer_name):
                inner = LineageFrame(kind=kind, group_id=record.group_id, member_key=member_key)
                if self._recoverable(run_id=run_id, bindings=bindings, restore=restore, member=inner, visited=visited | {record.group_id}):
                    return True
        return False

    def _entire_roster_lost(self, *, closer_name: str, record: GroupRecordRow) -> bool:
        """Both policies need exact nonempty membership, even after the last adoption."""
        if record.kind != FrameKind.EXPAND.value or record.member_count <= 0:
            return False
        roster = frozenset(self._execution.member_keys_for_group(run_id=record.run_id, group_id=record.group_id))
        assert_expand_member_count(run_id=record.run_id, group_id=record.group_id, declared=record.member_count, minted=len(roster))
        return self.lost_members(run_id=record.run_id, closer_name=closer_name, group_id=record.group_id, kind=FrameKind.EXPAND) == roster

    def _best_effort_all_lost(
        self, *, closer_name: str, record: GroupRecordRow, bindings: GroupBindingView, restore: BarrierRestoreReadModel
    ) -> bool:
        """Only a nonempty best_effort roster can close this way without a verdict."""
        if closer_name not in bindings.collector_closer_nodes or closer_name in bindings.require_all_collectors:
            return False
        if not self._entire_roster_lost(closer_name=closer_name, record=record):
            return False
        if restore.collector_group_failure_node(
            run_id=record.run_id, group_id=record.group_id
        ) is not None or restore.has_collector_activity(
            run_id=record.run_id,
            group_id=record.group_id,
            node_id=bindings.collector_closer_nodes[closer_name],
            opener_token_id=record.opener_token_id,
        ):
            raise AuditIntegrityError(f"Conflicting collector activity for all-lost group {record.group_id!r} in run {record.run_id!r}.")
        return True

    def all_lost_collector_owes_verdict(
        self, *, closer_name: str, record: GroupRecordRow, bindings: GroupBindingView, restore: BarrierRestoreReadModel
    ) -> bool:
        """Whether a nonempty require_all collector lost its whole roster and still owes its verdict.

        The caller has checked the declared roster count against the minted
        frames. Restore flushes an all-lost roster if any loss was adopted.
        Otherwise intake replay closes it. Both write the verdict.
        """
        return (
            closer_name in bindings.require_all_collectors
            and self._entire_roster_lost(closer_name=closer_name, record=record)
            and restore.collector_group_failure_node(run_id=record.run_id, group_id=record.group_id) is None
            and not restore.has_completed_group_for_node(
                run_id=record.run_id, node_id=bindings.collector_closer_nodes[closer_name], group_id=record.group_id
            )
        )

    def _closed_without_release(
        self,
        *,
        run_id: str,
        closer_name: str,
        group_id: str,
        kind: FrameKind,
        bindings: GroupBindingView,
        restore: BarrierRestoreReadModel,
        include_openers: bool = False,
    ) -> bool:
        """Check completed carriers and no release. Only the ENTRY walk may follow openers."""
        if closer_name in bindings.coalesce_closer_nodes:
            closer_node = bindings.coalesce_closer_nodes[closer_name]
        elif closer_name in bindings.collector_closer_nodes:
            closer_node = bindings.collector_closer_nodes[closer_name]
        else:
            return False
        fork_roster = _fork_roster(bindings, closer_name) if kind is FrameKind.FORK else ()
        if not self._carriers_completed(
            run_id=run_id, closer_name=closer_name, group_id=group_id, kind=kind, fork_roster=fork_roster, include_openers=include_openers
        ):
            return False
        return not restore.has_released_group_for_node(run_id=run_id, node_id=closer_node, group_id=group_id)

    def _failure_on_record(
        self,
        *,
        run_id: str,
        closer_name: str,
        group_id: str,
        declared: int,
        bindings: GroupBindingView,
        restore: BarrierRestoreReadModel,
    ) -> bool:
        """Whether the recorded failure of this settled group can owe an enclosing loss."""
        if closer_name in bindings.collector_closer_nodes:
            failure = restore.collector_group_failure_node(run_id=run_id, group_id=group_id)
            if failure is None:
                return False
            failure_node, reason = failure
            if failure_node != bindings.collector_closer_nodes[closer_name]:
                raise AuditIntegrityError(
                    f"Collector group {group_id!r} (run {run_id!r}) has its failure recorded at node {failure_node!r}, "
                    f"not at its bound collector {closer_name!r}."
                )
            empty_expansion = reason == CollectorGroupFailureReason.EMPTY_EXPANSION.value
            if empty_expansion:
                if closer_name not in bindings.require_all_collectors or not restore.has_empty_collector_verdict(
                    run_id=run_id, group_id=group_id, node_id=failure_node
                ):
                    raise AuditIntegrityError(
                        f"Collector group {group_id!r} in run {run_id!r}: failure reason {reason!r} "
                        f"disagrees with group_records.member_count={declared} or the bound empty expansion."
                    )
                # The opener's filter disposition owns the enclosing member's loss.
                return False
            if declared == 0:
                raise AuditIntegrityError(
                    f"Collector group {group_id!r} in run {run_id!r}: failure reason {reason!r} "
                    f"disagrees with group_records.member_count={declared}."
                )
            return True
        lost = self.lost_members(run_id=run_id, closer_name=closer_name, group_id=group_id, kind=FrameKind.FORK)
        if not lost:
            return False
        if lost == frozenset(_fork_roster(bindings, closer_name)):
            return True
        # A partial loss can coexist with a live nested contribution. Its
        # opener has already completed, even before the closer receives a
        # single arrival. The caller excluded successful releases, so only
        # a finished state at this coalesce proves a verdict in this case.
        return restore.has_completed_group_for_node(run_id=run_id, node_id=bindings.coalesce_closer_nodes[closer_name], group_id=group_id)

    def enclosing_frame(
        self,
        *,
        run_id: str,
        group_id: str,
        closer_for_frame: Callable[[LineageFrame], str | None],
        opener_token_id: str | None = None,
    ) -> tuple[LineageFrame, str] | None:
        """Verify every carrier against the opener, then resolve the enclosing frame from a witness."""
        self._check_group_lineage(run_id=run_id, group_id=group_id, opener_token_id=opener_token_id)
        witness = self._execution.any_member_token_for_group(run_id=run_id, group_id=group_id)
        if witness is None:
            raise AuditIntegrityError(f"Escalation for group {group_id!r} in run {run_id!r} found no minted lineage witness.")
        path = self._data_flow.load_lineage_paths(run_id, [witness])[witness]
        depth = next((index for index, frame in enumerate(path) if frame.group_id == group_id), None)
        if depth is None:
            raise AuditIntegrityError(
                f"Escalation for group {group_id!r} in run {run_id!r}: witness token {witness!r} lacks the group's lineage frame."
            )
        for frame in reversed(path[:depth]):
            closer_name = closer_for_frame(frame)
            if closer_name is not None:
                return frame, closer_name
        return None

    def _check_group_lineage(self, *, run_id: str, group_id: str, opener_token_id: str | None = None) -> None:
        """Check every carrier's dense path and its prefix against the durable opener path."""
        checked = self._checked_group_lineage
        key = (run_id, group_id)
        if checked is not None and key in checked:
            return
        if opener_token_id is None:
            record = self._execution.get_group_record(run_id=run_id, group_id=group_id)
            if record is not None:
                opener_token_id = record.opener_token_id
        # Read the opener separately so each carrier page contains exactly the carrier paths.
        opener_path: tuple[LineageFrame, ...] = ()
        if opener_token_id is not None:
            try:
                opener_path = self._data_flow.load_lineage_paths(run_id, [opener_token_id])[opener_token_id]
            except AuditIntegrityError as error:
                # A group with no carriers has no prefix to check.
                if next(self._data_flow.group_lineage_token_pages(run_id=run_id, group_id=group_id), ()):
                    raise AuditIntegrityError(f"Cannot verify member lineage of group {group_id!r} in run {run_id!r}: {error}") from error
                return
        # Hold one page of paths at a time: a group can have any number of descendants.
        found = False
        for members in self._data_flow.group_lineage_token_pages(run_id=run_id, group_id=group_id):
            found = True
            self._check_carrier_page(
                run_id=run_id, group_id=group_id, opener_token_id=opener_token_id, opener_path=opener_path, members=members
            )
        if found and checked is not None:
            checked.add(key)

    def _check_carrier_page(
        self, *, run_id: str, group_id: str, opener_token_id: str | None, opener_path: tuple[LineageFrame, ...], members: tuple[str, ...]
    ) -> None:
        if opener_token_id is None:
            raise AuditIntegrityError(
                f"Cannot verify member lineage of group {group_id!r} in run {run_id!r}: "
                f"token {members[0]!r} carries the group, but it has no group_records row."
            )
        if opener_token_id in members:
            raise AuditIntegrityError(
                f"Group {group_id!r} in run {run_id!r}: opener token {opener_token_id!r} carries its own group's lineage frame."
            )
        try:
            paths = self._data_flow.load_lineage_paths(run_id, members)
        except AuditIntegrityError as error:
            raise AuditIntegrityError(f"Cannot verify member lineage of group {group_id!r} in run {run_id!r}: {error}") from error
        for token_id in members:
            path = paths[token_id]
            depths = [depth for depth, frame in enumerate(path) if frame.group_id == group_id]
            if len(depths) != 1:
                raise AuditIntegrityError(
                    f"Group {group_id!r} in run {run_id!r}: token {token_id!r} must carry exactly one group lineage frame; "
                    f"found depths {depths}."
                )
            # The loader has established dense depths, so tuple indices are durable depths.
            if path[: depths[0]] != opener_path:
                raise AuditIntegrityError(
                    f"Group {group_id!r} in run {run_id!r}: token {token_id!r} lineage prefix disagrees with opener "
                    f"{opener_token_id!r} at group depth {depths[0]}."
                )

    def _frame_closer(
        self, frame: LineageFrame, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel
    ) -> str | None:
        if frame.kind is FrameKind.FORK:
            return bindings.fork_branch_closers[frame.member_key] if frame.member_key in bindings.fork_branch_closers else None
        return self._expand_closer(run_id=run_id, group_id=frame.group_id, bindings=bindings, restore=restore)

    def _group_closer(
        self, *, run_id: str, group_id: str, kind: FrameKind, bindings: GroupBindingView, restore: BarrierRestoreReadModel
    ) -> str | None:
        """The bound closer of a group itself; ``None`` for an unbound group."""
        if kind is not FrameKind.FORK:
            return self._expand_closer(run_id=run_id, group_id=group_id, bindings=bindings, restore=restore)
        members = self._execution.member_keys_for_group(run_id=run_id, group_id=group_id)
        closers = {bindings.fork_branch_closers[member] for member in members if member in bindings.fork_branch_closers}
        if not closers:
            return None
        if len(closers) > 1 or any(member not in bindings.fork_branch_closers for member in members):
            raise AuditIntegrityError(
                f"Fork group {group_id!r} (run {run_id!r}) violates whole-roster closure: members {list(members)} "
                f"bind closers {sorted(closers)}. Config/audit disagreement."
            )
        return next(iter(closers))

    def _expand_closer(self, *, run_id: str, group_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel) -> str | None:
        opener_node = restore.expand_group_opener_node(
            run_id=run_id, group_id=group_id, opener_node_ids=tuple(sorted(bindings.scope_opener_closers))
        )
        return None if opener_node is None else bindings.scope_opener_closers[opener_node]


def _fork_roster(bindings: GroupBindingView, closer_name: str) -> tuple[str, ...]:
    """The declared branch roster of one fork-bound closer."""
    if closer_name not in bindings.fork_rosters_by_closer:
        raise AuditIntegrityError(f"No declared fork roster binds closer {closer_name!r}.")
    return bindings.fork_rosters_by_closer[closer_name]
