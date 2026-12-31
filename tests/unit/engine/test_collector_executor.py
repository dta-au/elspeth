# tests/unit/engine/test_collector_executor.py
"""CollectorExecutor arrival/loss/roster/flush semantics (WS4, spec §5).

Fixtures build a REAL landscape DB (`make_recorder_with_run`) and seed
group rosters through the production `expand_token` writer, mirroring the
Task 2/3 precedent — `BarrierRestoreReadModel.get_group_record` and its
siblings are real SQL reads with no production writer that accepts a
caller-chosen ``group_id``, so tests capture the REAL minted id from the
seeding call rather than hardcoding a literal (a mechanical adaptation of
the plan's illustrative "g-1" literals, not a behavioural change).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from pydantic import ConfigDict
from sqlalchemy import update

from elspeth.contracts import PluginSchema, TokenInfo
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, TokenRef
from elspeth.contracts.enums import FrameKind, GroupSettlementReason, NodeStateStatus, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    BatchQuarantineContradictionError,
    OrchestrationInvariantError,
    PluginContractViolation,
    SinkTransactionalInvariantError,
)
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkItem, TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.core.config import CollectorSettings, ScopeSettings
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler.group_losses import record_group_loss
from elspeth.core.landscape.scheduler.work_items import collector_barrier_key
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_records_table, node_states_table, token_lineage_frames_table, token_parents_table
from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome
from elspeth.engine.tokens import TokenManager
from elspeth.testing import make_field
from tests.fixtures.landscape import make_recorder_with_run, register_test_node
from tests.fixtures.plugins import _EngineTestSchema

_JOURNAL_T0 = datetime(2026, 1, 1, tzinfo=UTC)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_observed_contract(*field_names: str) -> SchemaContract:
    fields = tuple(
        make_field(name=name, original_name=f"'{name}'", python_type=object, required=False, source="inferred") for name in field_names
    )
    return SchemaContract(mode="OBSERVED", fields=fields, locked=True)


class _StrictItemSchema(PluginSchema):
    """A locked contract admitting exactly `item` — `extra="forbid"`.

    Stands in for a closer authored with `schema: {mode: fixed, fields: [...]}`,
    which is what the elspeth-c2fa61cf57 reproduction used. `seed_group` mints
    members whose payload IS `{"item": n}`, so this schema is what a CONFORMING
    group looks like — it is the paired control. `_StrictAssembledSchema` below
    is the one an arriving member violates.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    item: int


class _StrictAssembledSchema(PluginSchema):
    """A locked contract admitting exactly `assembled`.

    An arriving member `{"item": n}` violates it exactly as the reproduction's
    forwarded `id` did — an extra the locked contract forbids, plus a required
    field the row does not carry. The fake's emitted row
    (`{"assembled": ..., "count": ...}`) violates it too, on `count`.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    assembled: bool


class _DeclaresAssembledSchema(PluginSchema):
    """An output schema that DECLARES `assembled` (as an int) and admits the rest."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")

    assembled: int


# Beyond the JSON safe integer range (2**53 - 1): canonical JSON refuses it.
_NON_CANONICAL_INT = 1152921504606859321


class _SpanFactorySentinel:
    """Unused by CollectorExecutor's shown behaviour — stored, never invoked."""


class _FakeCollectorTransform:
    """A duck-typed BatchTransformProtocol stand-in with test-controllable behaviour."""

    passes_through_input = False
    can_drop_rows = False
    declared_output_fields = frozenset({"assembled", "count"})

    @property
    def declared_read_fields(self) -> frozenset[str]:
        # BatchTransformProtocol spelling surface: this fake declares its required input columns only.
        return self.schema_required_input_fields()

    # `BatchTransformProtocol` REQUIRES these two (plugin_protocols.py:600-601).
    # The fake omitted them for as long as the collector never read them, which
    # is the same blind spot as the defect: nothing on this path validated, so
    # nothing noticed the stand-in was incomplete (elspeth-c2fa61cf57). Both
    # default to the permissive engine-test schema so existing cases are
    # unaffected; a test that wants the preflight to BITE swaps in a strict one.
    input_schema: type[PluginSchema] = _EngineTestSchema
    output_schema: type[PluginSchema] = _EngineTestSchema
    # The declared presence requirement the flush preflight enforces (R1); a
    # test that wants the presence check to BITE sets a field name here.
    declared_required_columns: frozenset[str] = frozenset()
    # Also REQUIRED by `BatchTransformProtocol`: the flush postflight's ADR-050
    # value check reads it. None declares no output contract, so that check has
    # nothing to enforce on this stand-in.
    _output_schema_config: SchemaConfig | None = None

    def schema_required_input_fields(self) -> frozenset[str]:
        return self.declared_required_columns

    def effective_static_contract(self) -> frozenset[str]:
        return self.declared_output_fields

    def __init__(self, node_id: NodeID, name: str = "recording_stitch") -> None:
        self.name = name
        self.node_id = node_id
        self.quarantine_indices: list[int] = []
        self.return_empty_success = False
        self.return_zero_rows = False
        self.return_error = False
        self.echo_rows = False
        self.context_after: Any = None
        # Merged into the success reason's ``metadata``; a test puts a value
        # canonical JSON refuses here to arm the flush's reason serialisation.
        self.extra_reason_metadata: dict[str, Any] = {}
        # The value emitted under ``assembled``; a test swaps in a value canonical
        # JSON refuses (an int beyond 2**53) to arm the flush's output hash.
        self.emit_assembled: Any = True
        self.raise_on_process: BaseException | None = None
        self.seen_rows: list[dict[str, Any]] = []
        self.call_count = 0

    def declare_passthrough_filter(self) -> None:
        self.passes_through_input = True
        self.can_drop_rows = True
        self.declared_output_fields = frozenset()

    def process(self, rows: list[PipelineRow], ctx: PluginContext) -> Any:
        self.call_count += 1
        if self.raise_on_process is not None:
            raise self.raise_on_process
        self.seen_rows = [row.to_dict() for row in rows]
        if self.return_empty_success:
            # Deliberately bypasses TransformResult.__post_init__'s own
            # "row or rows required" guard (which would raise ValueError
            # before this ever reaches the executor) — a duck-typed stand-in
            # is the only way to exercise _execute_flush's OWN equivalent
            # check (aggregation.py:527-532 precedent).
            return SimpleNamespace(status="success", row=None, rows=None, reason=None, success_reason={"action": "noop"})
        from elspeth.contracts import TransformResult

        if self.return_error:
            # I-2 (fix round 2): a real "transform returned status=error"
            # failure — distinct from raise_on_process, which propagates
            # past NodeStateGuard entirely and never reaches _fail_group.
            return TransformResult.error(reason={"reason": "batch_failed"}, context_after=self.context_after)

        success_reason: dict[str, Any] = {"action": "collected"}
        metadata: dict[str, Any] = {}
        if self.quarantine_indices:
            metadata["quarantined_indices"] = list(self.quarantine_indices)
        metadata.update(self.extra_reason_metadata)
        if metadata:
            success_reason["metadata"] = metadata
        if self.return_zero_rows:
            # B-4: the auditable "intentionally emitted nothing" shape
            # (results.py:438-457) — NOT success_multi([]), which raises
            # ValueError (rows must not be empty). rows=() here, distinct
            # from return_empty_success's row=None/rows=None duck-type above.
            # Composes with quarantine_indices (I-1, fix round 2): a plugin
            # that quarantines every member AND legitimately emits nothing —
            # the metadata must still carry the indices even though rows=().
            return TransformResult.success_empty(success_reason=dict(success_reason, action="collected_empty"))
        if self.echo_rows:
            out_rows = tuple(rows)
        else:
            contract = _make_observed_contract("assembled", "count")
            out_rows = (PipelineRow({"assembled": self.emit_assembled, "count": len(rows)}, contract),)
        return TransformResult.success_multi(out_rows, success_reason=success_reason, context_after=self.context_after)


class _EnvExecutor:
    """Thin adapter injecting env.ctx into accept/notify_member_lost unless overridden."""

    def __init__(self, executor: CollectorExecutor, default_ctx: PluginContext) -> None:
        self._executor = executor
        self._default_ctx = default_ctx

    def accept(
        self, token: TokenInfo, collector_name: str, *, ctx: PluginContext | None = None, arrival_time: float | None = None
    ) -> CollectorOutcome:
        return self._executor.accept(token, collector_name, ctx if ctx is not None else self._default_ctx, arrival_time=arrival_time)

    def notify_member_lost(
        self, collector_name: str, group_id: str, member_key: str, reason: str, *, ctx: PluginContext | None = None
    ) -> CollectorOutcome | None:
        return self._executor.notify_member_lost(
            collector_name, group_id, member_key, reason, ctx if ctx is not None else self._default_ctx
        )

    def notify_empty_group(self, collector_name: str, group_id: str) -> CollectorOutcome:
        return self._executor.notify_empty_group(collector_name, group_id, self._default_ctx)

    def has_recorded_member_loss(self, collector_name: str, group_id: str, member_key: str) -> bool:
        return self._executor.has_recorded_member_loss(collector_name, group_id, member_key)

    def has_replayed_member_loss(self, collector_name: str, group_id: str, member_key: str) -> bool:
        return self._executor.has_replayed_member_loss(collector_name, group_id, member_key)

    def flush_restored_complete_groups(self, *, ctx: PluginContext | None = None) -> tuple[CollectorOutcome, ...]:
        return self._executor.flush_restored_complete_groups(ctx if ctx is not None else self._default_ctx)

    def buffered_member_count(self) -> int:
        return self._executor.buffered_member_count()

    def get_registered_names(self) -> list[str]:
        return self._executor.get_registered_names()

    def restore_from_journal(
        self,
        *,
        items: list[TokenWorkItem],
        state_ids: dict[str, str],
        attempt_offsets: dict[str, int],
        resume_checkpoint_id: str,
    ) -> None:
        self._executor.restore_from_journal(
            items=items, state_ids=state_ids, attempt_offsets=attempt_offsets, resume_checkpoint_id=resume_checkpoint_id
        )


class _CollectorEnv:
    """Real-DB-backed test environment for one registered collector 'stitch'."""

    def __init__(self, *, policy: str) -> None:
        self.policy = policy
        self.setup = make_recorder_with_run()
        self.db = self.setup.db
        self.factory = self.setup.factory
        self.run_id = self.setup.run_id
        self.node_id = NodeID(register_test_node(self.factory.data_flow, self.run_id, "stitch", plugin_name="recording_stitch"))
        self.opener_id = NodeID(register_test_node(self.factory.data_flow, self.run_id, "expand_node"))
        self.contract = _make_observed_contract("item")
        self.transform = _FakeCollectorTransform(self.node_id)
        self.ctx = PluginContext(
            run_id=self.run_id,
            config={},
            coordination_token=self.setup.coordination_token,
            member_token=self.setup.coordination_token.membership,
        )
        self.token_manager = TokenManager(self.factory.data_flow, step_resolver=lambda _node_id: 1)
        self._raw_executor = CollectorExecutor(
            self.factory.execution,
            _SpanFactorySentinel(),
            self.token_manager,
            self.run_id,
            step_resolver=lambda _node_id: 1,
            data_flow=self.factory.data_flow,
            barrier_restore_reads=self.factory.barrier_restore,
            # The collector sits behind an abstaining upstream here: the build proves none of its required fields.
            declared_input_proof={self.node_id: frozenset()},
        )
        settings = CollectorSettings(name="stitch", plugin="recording_stitch", input="pages_in", on_success="assembled_out")
        scope = ScopeSettings(name="scope1", opener="expand_node", closer="stitch", policy=policy)
        self._raw_executor.register_collector(settings, scope, self.node_id, self.transform, opener_node_id=self.opener_id)
        self.executor = _EnvExecutor(self._raw_executor, self.ctx)
        self._all_members: list[TokenInfo] = []
        self._row_counter = 0

    def _seed_opener(self) -> Any:
        self._row_counter += 1
        _, token = self.factory.data_flow.create_row_with_token(
            self.setup.source_node_id,
            self._row_counter,
            {"seed": self._row_counter},
            source_row_index=self._row_counter,
            ingest_sequence=self._row_counter,
            coordination_token=self.setup.coordination_token,
        )
        self.factory.execution.record_completed_node_state(
            token_id=token.token_id,
            node_id=self.opener_id,
            step_index=0,
            input_data={"seed": self._row_counter},
            output_data={},
            duration_ms=1.0,
            coordination_token=self.setup.coordination_token,
        )
        return token

    def seed_group(self, *, count: int) -> tuple[list[TokenInfo], str]:
        """Seed a real EXPAND group via the production writer. Returns (members, group_id)."""
        opener = self._seed_opener()
        payloads = [{"item": i} for i in range(count)]
        children, group_id = self.factory.data_flow.expand_token(
            member_token=self.setup.coordination_token.membership,
            parent_ref=TokenRef(token_id=opener.token_id, run_id=self.run_id),
            row_id=opener.row_id,
            child_payloads=payloads,
            output_contract=self.contract,
        )
        members = [
            TokenInfo(
                row_id=child.row_id, token_id=child.token_id, row_data=PipelineRow(payload, self.contract), lineage_path=child.lineage_path
            )
            for child, payload in zip(children, payloads, strict=True)
        ]
        self._all_members.extend(members)
        return members, group_id

    def seed_empty_group(self) -> str:
        opener = self._seed_opener()
        return self.factory.data_flow.record_empty_expansion(
            TokenRef(token_id=opener.token_id, run_id=self.run_id),
            member_token=self.setup.coordination_token.membership,
        )

    def reissue_with_new_token_id(self, original: TokenInfo) -> TokenInfo:
        """A durably-minted 'merged' token: fresh token_id, SAME frame (spec §5, arch minor 3)."""
        fresh_id = f"{original.token_id}-merged"
        self.factory.data_flow.create_token(
            row_id=original.row_id,
            token_id=fresh_id,
            lineage_path=original.lineage_path,
            coordination_token=self.setup.coordination_token,
        )
        reissued = TokenInfo(row_id=original.row_id, token_id=fresh_id, row_data=original.row_data, lineage_path=original.lineage_path)
        self._all_members.append(reissued)
        return reissued

    def plain_token(self) -> TokenInfo:
        return TokenInfo(row_id="stray-row", token_id="stray-token", row_data=PipelineRow({"x": 1}, self.contract), lineage_path=())

    def corrupt_group_record_member_count(self, *, group_id: str, member_count: int) -> None:
        from sqlalchemy import update

        with self.db.write_connection() as conn:
            conn.execute(
                update(group_records_table)
                .where(group_records_table.c.run_id == self.run_id)
                .where(group_records_table.c.group_id == group_id)
                .values(member_count=member_count)
            )

    def delete_token_parents_row(self, *, token_id: str) -> None:
        """Corrupt the OTHER durable authority: leaves token_id's roster
        membership (token_lineage_frames) intact but removes its
        token_parents row, so get_group_member_ordinals can no longer
        resolve its flush ordinal — the genuinely-fallible cross-table
        inconsistency FIX 1 (I-5 residual, fix round 3) targets."""
        from sqlalchemy import delete

        with self.db.write_connection() as conn:
            conn.execute(
                delete(token_parents_table)
                .where(token_parents_table.c.run_id == self.run_id)
                .where(token_parents_table.c.token_id == token_id)
            )

    def fresh_executor(self, *, second_collector_node_id: NodeID | None = None) -> _EnvExecutor:
        """A SECOND CollectorExecutor against the SAME Landscape (Task 7).

        ``second_collector_node_id`` additionally registers collector
        'other_stitch' at that node — a SECOND configured collector, for
        the META-35 scoped cross-check cases.

        Distinct in-memory state (own _pending/_completed_keys, own
        transform instance) sharing the same DB/run_id/node_id/registration
        as env.executor — the "takeover" shape: one process settles a
        group, a DIFFERENT process instance restores/redelivers against it,
        proving reconstruction reads durable state rather than happening to
        still hold in-memory history (task-6-7-review-prep.md AMENDMENT
        (b), takeover flavor).
        """
        transform = _FakeCollectorTransform(self.node_id)
        raw = CollectorExecutor(
            self.factory.execution,
            _SpanFactorySentinel(),
            self.token_manager,
            self.run_id,
            step_resolver=lambda _node_id: 1,
            data_flow=self.factory.data_flow,
            barrier_restore_reads=self.factory.barrier_restore,
            # The collector sits behind an abstaining upstream here: the build proves none of its required fields.
            declared_input_proof={self.node_id: frozenset()},
        )
        settings = CollectorSettings(name="stitch", plugin="recording_stitch", input="pages_in", on_success="assembled_out")
        scope = ScopeSettings(name="scope1", opener="expand_node", closer="stitch", policy=self.policy)
        raw.register_collector(settings, scope, self.node_id, transform, opener_node_id=self.opener_id)
        if second_collector_node_id is not None:
            raw.register_collector(
                CollectorSettings(name="other_stitch", plugin="recording_stitch", input="pages_in", on_success="assembled_out"),
                ScopeSettings(name="scope2", opener="other_expand_node", closer="other_stitch", policy=self.policy),
                second_collector_node_id,
                _FakeCollectorTransform(second_collector_node_id),  # type: ignore[arg-type]  # same fake the primary registration uses
                opener_node_id=NodeID("other_expand_node"),
            )
        wrapped = _EnvExecutor(raw, self.ctx)
        wrapped.transform = transform  # type: ignore[attr-defined]  # test-only convenience handle
        return wrapped

    def blocked_item_for(self, member: TokenInfo, *, collector_name: str, group_id: str | None = None) -> TokenWorkItem:
        """Build a BLOCKED journal row for `member` as list_blocked_barrier_items
        would return it (Task 7) — mirrors test_coalesce_executor.py's
        `_blocked_item` precedent, collector-shaped: barrier_key is the
        COMPOUND collector:<name>:<group_id> form (spec §4.3), not a bare
        name, and lineage_path carries member's real innermost EXPAND frame
        (never synthesised) since restore's I-6 cross-check depends on it.
        ``group_id`` names the member's OWN group when its innermost frame is
        a collector release-group frame (META-38: the real writer keys the
        barrier through the guarded walk, not ``[-1]``).
        """
        frame = member.lineage_path[-1]
        return TokenWorkItem(
            work_item_id=f"wi-{member.token_id}",
            run_id=self.run_id,
            token_id=member.token_id,
            row_id=member.row_id,
            node_id=str(self.node_id),
            step_index=0,
            ingest_sequence=0,
            row_payload_json=TokenSchedulerRepository.serialize_row_payload(member.row_data),
            status=TokenWorkStatus.BLOCKED,
            attempt=0,
            available_at=_JOURNAL_T0,
            created_at=_JOURNAL_T0,
            updated_at=_JOURNAL_T0,
            barrier_key=collector_barrier_key(collector_name, group_id if group_id is not None else frame.group_id),
            lineage_path=member.lineage_path,
            collector_name=collector_name,
            barrier_blocked_at=_JOURNAL_T0,
        )

    def state_ids_for(self, items: list[TokenWorkItem]) -> dict[str, str]:
        """Read back the real OPEN node_state ids for these journal items'
        tokens (Task 7) — the audit-derived state_ids restore_from_journal
        requires. The members must already have gone through a LIVE accept()
        (on env.executor, before the simulated crash) so a real PENDING hold
        exists to read back; a synthesised state_id would defeat M-4's
        open-hold cross-check by construction."""
        return self.factory.barrier_restore.get_open_node_state_ids(
            self.run_id,
            node_ids=[str(self.node_id)],
            token_ids=[item.token_id for item in items],
        )

    def open_hold_token_ids(self, *, node: str) -> list[str]:
        assert node == "stitch"
        result = self.factory.barrier_restore.get_open_node_state_ids(
            self.run_id,
            node_ids=[str(self.node_id)],
            token_ids=[m.token_id for m in self._all_members],
        )
        return sorted(result.keys())

    def quarantined_token_ids(self) -> list[str]:
        ids = []
        for member in self._all_members:
            outcome = self.factory.data_flow.get_token_outcome(member.token_id)
            if outcome is not None and outcome.path is TerminalPath.QUARANTINED_AT_SOURCE:
                ids.append(member.token_id)
        return ids

    def latest_node_state_error_phase(self, *, node: str) -> str:
        import json

        from sqlalchemy import select

        assert node == "stitch"
        with self.db.connection() as conn:
            row = (
                conn.execute(
                    select(node_states_table.c.error_json)
                    .where(node_states_table.c.run_id == self.run_id)
                    .where(node_states_table.c.node_id == str(self.node_id))
                    .where(node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.completed_at.desc())
                    .limit(1)
                )
                .mappings()
                .one()
            )
        return str(json.loads(row["error_json"])["phase"])

    def node_state_error_for_token(self, *, node: str, token_id: str) -> dict[str, Any]:
        """The full parsed error_json of THIS token's own hold state at the
        collector node (META-40: the survivor's structured cause + disposition)."""
        import json

        from sqlalchemy import select

        assert node == "stitch"
        with self.db.connection() as conn:
            row = (
                conn.execute(
                    select(node_states_table.c.error_json)
                    .where(node_states_table.c.run_id == self.run_id)
                    .where(node_states_table.c.node_id == str(self.node_id))
                    .where(node_states_table.c.token_id == token_id)
                    .where(node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.completed_at.desc())
                    .limit(1)
                )
                .mappings()
                .one()
            )
        parsed = json.loads(row["error_json"])
        assert isinstance(parsed, dict)
        return parsed

    def failed_flush_state_errors(self, *, node: str, member_token_ids: set[str]) -> list[dict[str, Any]]:
        """The parsed error_json of every FAILED state at the collector node that is
        NOT a member's own hold — i.e. the opener-anchored flush guard state(s)."""
        import json

        from sqlalchemy import select

        assert node == "stitch"
        with self.db.connection() as conn:
            rows = (
                conn.execute(
                    select(node_states_table.c.token_id, node_states_table.c.error_json)
                    .where(node_states_table.c.run_id == self.run_id)
                    .where(node_states_table.c.node_id == str(self.node_id))
                    .where(node_states_table.c.status == "failed")
                )
                .mappings()
                .all()
            )
        return [json.loads(row["error_json"]) for row in rows if row["token_id"] not in member_token_ids]

    def node_state_error_exception_for_token(self, *, node: str, token_id: str) -> str:
        """The error_json['exception'] text for THIS token's own hold state —
        disambiguates from the flush guard's separate opener-anchored state,
        which shares the same node_id but a different token_id."""
        import json

        from sqlalchemy import select

        assert node == "stitch"
        with self.db.connection() as conn:
            row = (
                conn.execute(
                    select(node_states_table.c.error_json)
                    .where(node_states_table.c.run_id == self.run_id)
                    .where(node_states_table.c.node_id == str(self.node_id))
                    .where(node_states_table.c.token_id == token_id)
                    .where(node_states_table.c.error_json.is_not(None))
                    .order_by(node_states_table.c.completed_at.desc())
                    .limit(1)
                )
                .mappings()
                .one()
            )
        return str(json.loads(row["error_json"])["exception"])


@pytest.fixture
def collector_env() -> _CollectorEnv:
    return _CollectorEnv(policy="require_all")


@pytest.fixture
def best_effort_env() -> _CollectorEnv:
    return _CollectorEnv(policy="best_effort")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestArrivals:
    def test_a_member_that_was_taken_up_again_begins_its_claim_above_the_recorded_attempts(self, collector_env: _CollectorEnv) -> None:
        (member, *_others), _group_id = collector_env.seed_group(count=2)
        collector_env.executor.accept(replace(member, resume_attempt_offset=2, resume_checkpoint_id="cp-0"), "stitch")
        (state,) = _member_hold_states(collector_env, [member])
        assert (state["attempt"], state["claim_first_attempt"]) == (2, 2)

    def test_members_are_held_until_roster_closes(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=3)
        assert env.executor.accept(members[0], "stitch").held is True
        assert env.executor.accept(members[1], "stitch").held is True
        outcome = env.executor.accept(members[2], "stitch")  # roster closes
        assert outcome.held is False
        assert outcome.group_id == members[0].lineage_path[-1].group_id

    def test_arrival_resolves_member_key_from_the_innermost_expand_frame(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=1)
        outcome = env.executor.accept(members[0], "stitch")
        assert outcome.held is False  # count=1 roster closes on the single arrival

    def test_duplicate_same_token_arrival_is_an_idempotent_skip(self, collector_env: _CollectorEnv) -> None:
        # spec §5: lease-expiry redelivery is by design — CAS-fenced skip, not a crash.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        again = env.executor.accept(members[0], "stitch")
        assert again.held is True
        assert env.executor.buffered_member_count() == 1

    def test_distinct_token_for_a_settled_member_is_an_integrity_error(self, collector_env: _CollectorEnv) -> None:
        # Build-time impossible everywhere (§7 rule 5) — runtime occurrence is a bug.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        impostor = env.reissue_with_new_token_id(members[0])
        with pytest.raises(AuditIntegrityError):
            env.executor.accept(impostor, "stitch")

    def test_post_closure_same_token_redelivery_is_a_cas_fenced_idempotent_skip(self, collector_env: _CollectorEnv) -> None:
        # I-3 (fix round 2): spec §5's "duplicate arrival of the SAME token
        # for a settled member is a CAS-fenced idempotent skip" — closure
        # deletes the pending entry, so the OLD code's claimed "pending-entry
        # check below" was unreachable and every post-closure arrival raised.
        # settled_token_ids (recorded at every in-process close) makes the
        # same-token-vs-distinct-token distinction directly instead.
        env = collector_env
        members, _group_id = env.seed_group(count=1)
        first = env.executor.accept(members[0], "stitch")
        assert first.held is False  # closes on the single arrival
        redelivered = env.executor.accept(members[0], "stitch")
        assert redelivered.held is True

    def test_post_closure_distinct_token_arrival_is_still_an_integrity_error(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=1)
        env.executor.accept(members[0], "stitch")  # closes
        impostor = env.reissue_with_new_token_id(members[0])
        with pytest.raises(AuditIntegrityError, match="not among the members"):
            env.executor.accept(impostor, "stitch")

    @pytest.mark.parametrize("lost", [0, 2])
    @pytest.mark.parametrize("count", [4, 16])
    def test_an_open_group_is_looked_up_once_whatever_its_size(
        self, best_effort_env: _CollectorEnv, monkeypatch: pytest.MonkeyPatch, count: int, lost: int
    ) -> None:
        # The lookup visits every member of an open group, so one per arrival
        # or loss would cost the square of the group's size.
        env = best_effort_env
        members, group_id = env.seed_group(count=count)
        lookup = BarrierRestoreReadModel.has_completed_group_for_node
        asked: list[str] = []

        def counted(self: BarrierRestoreReadModel, *, run_id: str, node_id: str, group_id: str) -> bool:
            asked.append(group_id)
            return lookup(self, run_id=run_id, node_id=node_id, group_id=group_id)

        monkeypatch.setattr(BarrierRestoreReadModel, "has_completed_group_for_node", counted)
        for member in members[lost:]:
            env.executor.accept(member, "stitch")
        for member in members[:lost]:
            closed = env.executor.notify_member_lost("stitch", group_id, member.lineage_path[-1].member_key, "lost")
        assert env.transform.call_count == 1
        assert lost == 0 or (closed is not None and not closed.held)
        assert asked == [group_id]

    def test_a_group_closed_by_an_earlier_process_is_found_in_the_audit_record(self, collector_env: _CollectorEnv) -> None:
        # The second executor holds nothing in memory, neither open nor
        # closed, so only the lookup can tell it that the group is over.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")
        fresh = env.fresh_executor()
        assert fresh.notify_member_lost("stitch", group_id, members[0].lineage_path[-1].member_key, "lost") is None
        with pytest.raises(AuditIntegrityError, match=r"after group .* closed"):
            env.fresh_executor().accept(members[0], "stitch")
        assert fresh.transform.call_count == 0

    def test_arriving_token_whose_innermost_frame_is_not_expand_crashes(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        stray = env.plain_token()  # lineage_path == ()
        with pytest.raises(OrchestrationInvariantError):
            env.executor.accept(stray, "stitch")

    def test_roster_cross_check_member_count_vs_frames(self, collector_env: _CollectorEnv) -> None:
        # spec §5 'minted': group_records.member_count cross-checked against
        # DISTINCT member_key in token_lineage_frames — mismatch = integrity error.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.corrupt_group_record_member_count(group_id=group_id, member_count=3)
        with pytest.raises(AuditIntegrityError):
            env.executor.accept(members[0], "stitch")

    def test_ordinal_mismatch_leaves_no_phantom_entry_and_no_orphaned_node_state(self, collector_env: _CollectorEnv) -> None:
        # FIX 1 / I-5 residual (fix round 3, META-20a). pending.roster comes
        # from get_group_member_keys (token_lineage_frames); pending.ordinals
        # comes from get_group_member_ordinals (token_parents) — two
        # different tables, so a member can hold a valid roster frame with
        # no token_parents row under the opener. That is a genuine audit
        # inconsistency (the raise is honest and must stay), but the OLD
        # ordering opened a durable node_state (begin_node_state) BEFORE
        # resolving the ordinal that then aborted the arrival — the
        # node_state's state_id lived only in a local variable and was
        # never stored into a _MemberEntry, so it became permanently
        # orphaned: _fail_group/_execute_flush only ever complete holds
        # reachable through pending.arrived, and _roster_settled can never
        # be satisfied for a group missing this member from both arrived
        # and lost, so neither close path is ever reached for this group.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.delete_token_parents_row(token_id=members[0].token_id)

        with pytest.raises(AuditIntegrityError, match="has no token_parents ordinal"):
            env.executor.accept(members[0], "stitch")

        # Mechanism, not symptom: no phantom _pending entry (assertion 1)...
        assert env.executor._executor._pending == {}
        # ...AND zero open node_states at the collector node (assertion 2)
        # — the assertion that distinguishes a real fix from a reorder that
        # only moved the install and left begin_node_state before the check.
        assert env.open_hold_token_ids(node="stitch") == []

        # A follow-up arrival for a DIFFERENT, valid member of the same
        # group still opens the group and accepts cleanly (assertion 3) —
        # the aborted attempt left no poisoned state behind. (The group
        # itself can never fully settle — member[0]'s token_parents row is
        # durably gone — but that is the underlying audit inconsistency's
        # own consequence, not a defect this fix is responsible for.)
        outcome = env.executor.accept(members[1], "stitch")
        assert outcome.held is True
        assert env.open_hold_token_ids(node="stitch") == [members[1].token_id]

    def test_collector_bound_to_a_non_expand_group_crashes_at_open(self, collector_env: _CollectorEnv) -> None:
        # I-6 (fix round 2): Task 2's group_records reads are deliberately
        # kind-agnostic (a group_id is globally unique per run regardless of
        # kind), so without this assertion a collector mis-bound to a FORK
        # group (a scope/binding-registry defect, not something a real token
        # would ever legitimately carry) would proceed with a roster of
        # branch names and ordinals keyed by token_ids, surfacing later as a
        # confusing "expansion audit inconsistency" instead of the real
        # binding error at its source. Craft a token whose OWN frame claims
        # an EXPAND arrival at a group_id that was actually durably opened
        # via fork_token — accept()'s own frame-kind check only validates
        # the token's claim, not the durable record it points at.
        env = collector_env
        opener = env._seed_opener()
        member_token = env.setup.coordination_token.membership
        work_item = env.factory.scheduler.enqueue_ready_claimed(
            member_token=member_token,
            token_id=opener.token_id,
            row_id=opener.row_id,
            node_id=str(env.node_id),
            step_index=1,
            ingest_sequence=env._row_counter,
            row_payload_json="{}",
            lease_owner=member_token.worker_id,
            lease_seconds=60,
        )
        (branch,), fork_group_id = env.factory.data_flow.fork_token(
            member_token=member_token,
            work_item=work_item,
            parent_ref=TokenRef(token_id=opener.token_id, run_id=env.run_id),
            row_id=opener.row_id,
            branches=["path-a"],
        )
        mismatched = TokenInfo(
            row_id=opener.row_id,
            token_id=branch.token_id,
            row_data=PipelineRow({"item": 0}, env.contract),
            lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id=fork_group_id, member_key=branch.token_id),),
        )
        with pytest.raises(AuditIntegrityError, match="not 'expand'"):
            env.executor.accept(mismatched, "stitch")

    def test_every_arrival_journals_a_durable_hold(self, collector_env: _CollectorEnv) -> None:
        # RATIFIED pin (2026-08-22 synthesis, canon item 11): collector arrivals
        # ALWAYS journal — accept() calls begin_node_state BEFORE the buffer
        # insert, so every held member has an open node_state at the collector.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        outcome = env.executor.accept(members[0], "stitch")
        assert outcome.held is True
        assert env.open_hold_token_ids(node="stitch") == [members[0].token_id]
        # The idempotent redelivery skip does NOT journal a second hold:
        env.executor.accept(members[0], "stitch")
        assert env.open_hold_token_ids(node="stitch") == [members[0].token_id]


class TestLosses:
    def test_loss_settles_a_member_and_can_close_the_roster_best_effort(self, best_effort_env: _CollectorEnv) -> None:
        env = best_effort_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert outcome is not None and outcome.held is False  # arrived member flushes

    def test_require_all_group_with_a_loss_fails_only_at_closure(self, collector_env: _CollectorEnv) -> None:
        # Verdicts wait for settlement (spec §6.3 item 3): a loss alone does
        # not fail a 3-member group while a member is still unsettled.
        env = collector_env
        members, group_id = env.seed_group(count=3)
        env.executor.accept(members[0], "stitch")
        mid = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert mid is None  # roster not closed yet
        final = env.executor.accept(members[2], "stitch")  # closure
        assert final.failure_reason == "collector_missing_members"
        # META-11.2 fix-round: the executor no longer writes ARRIVED members'
        # terminal disposition itself (matches CoalesceExecutor's Task
        # 6/Ruling 37 removal of the same class of write) — the WS3
        # settle-member seam must record consumed_tokens' terminal outcomes.
        # META-17 (fix round 2, I-7): CollectorOutcome.outcomes_recorded was
        # deleted entirely rather than carried as a boolean the seam would
        # need to consult; pin the mechanism directly instead — no durable
        # terminal write exists for either arrived member.
        assert env.factory.data_flow.get_token_outcome(members[0].token_id) is None
        assert env.factory.data_flow.get_token_outcome(members[2].token_id) is None

    def test_duplicate_loss_dedup(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined")
        assert env.executor.has_recorded_member_loss("stitch", group_id, members[0].token_id) is True
        with pytest.raises(OrchestrationInvariantError):
            env.executor.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined")

    def test_has_recorded_member_loss_consults_the_durable_ledger_with_no_in_memory_state(self, collector_env: _CollectorEnv) -> None:
        # I-4 (fix round 2): a resumed worker's in-memory _pending carries no
        # history before a group opens, after it closes, or across a
        # takeover — WS3's durable group_losses ledger must be consulted
        # too, not just self._pending. No accept()/notify_member_lost() call
        # precedes this: self._pending has zero entries for this group.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        with env.db.write_connection() as conn:
            record_group_loss(
                conn,
                run_id=env.run_id,
                spec=GroupLossSpec(
                    closer_name="stitch",
                    group_id=group_id,
                    member_key=members[0].token_id,
                    token_id=members[0].token_id,
                    reason="quarantined",
                ),
                recorded_by="test-worker",
                now=datetime.now(UTC),
            )
        assert env.executor._executor._pending == {}
        assert env.executor.has_recorded_member_loss("stitch", group_id, members[0].token_id) is True
        assert env.executor.has_recorded_member_loss("stitch", group_id, members[1].token_id) is False

    def test_durable_loss_fallback_refuses_a_fork_frame(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, group_id = env.seed_group(count=2)
        member_key = members[0].token_id
        with env.db.write_connection() as conn:
            record_group_loss(
                conn,
                run_id=env.run_id,
                spec=GroupLossSpec(
                    closer_name="stitch", group_id=group_id, member_key=member_key, token_id=member_key, reason="quarantined"
                ),
                recorded_by="test-worker",
                now=datetime.now(UTC),
            )
        before = env.factory.scheduler.list_group_losses(run_id=env.run_id)
        assert len(before) == 1 and before[0].adopted_epoch is None
        assert env.executor.has_recorded_member_loss("stitch", group_id, member_key)
        with env.db.engine.begin() as conn:
            conn.execute(
                update(token_lineage_frames_table)
                .where(token_lineage_frames_table.c.token_id == member_key, token_lineage_frames_table.c.group_id == group_id)
                .values(kind=FrameKind.FORK.value)
            )

        with pytest.raises(AuditIntegrityError, match=rf"stitch.*{group_id}.*{member_key}"):
            env.executor.has_recorded_member_loss("stitch", group_id, member_key)

        assert env.factory.scheduler.list_group_losses(run_id=env.run_id) == before
        assert env.executor._executor._pending == {}
        assert not env.executor.has_replayed_member_loss("stitch", group_id, member_key)

    def test_takeover_loss_replay_restages_once_then_dedups_in_memory(self, collector_env: _CollectorEnv) -> None:
        # WS4 fix round 2 (b): the journal-first loss replay reads the durable
        # ledger, so every loss it replays is in that ledger BY CONSTRUCTION.
        # A replay that dedups through has_recorded_member_loss (whose I-4
        # fallback consults that same ledger) therefore skips every takeover
        # loss forever: the rebuilt executor never learns the member is lost
        # and the group never settles. The replay predicate is the in-memory
        # has_replayed_member_loss — mirroring CoalesceExecutor /
        # RowUnionExecutor.has_recorded_branch_loss — so a takeover re-stages
        # each loss exactly once and the second replay in the same process is
        # the no-op.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        with env.db.write_connection() as conn:
            record_group_loss(
                conn,
                run_id=env.run_id,
                spec=GroupLossSpec(
                    closer_name="stitch",
                    group_id=group_id,
                    member_key=members[0].token_id,
                    token_id=members[0].token_id,
                    reason="quarantined",
                ),
                recorded_by="crashed-worker",
                now=datetime.now(UTC),
            )
        fresh = env.fresh_executor()
        # The durable guard already says True (the trap) ...
        assert fresh.has_recorded_member_loss("stitch", group_id, members[0].token_id) is True
        # ... but nothing has been replayed into THIS process, so replay must proceed.
        assert fresh.has_replayed_member_loss("stitch", group_id, members[0].token_id) is False
        assert fresh.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined") is None
        assert fresh._executor._pending[("stitch", group_id)].lost == {members[0].token_id: "quarantined"}
        # Second replay in the same process: the in-memory marker dedups it.
        assert fresh.has_replayed_member_loss("stitch", group_id, members[0].token_id) is True
        with pytest.raises(OrchestrationInvariantError, match="duplicate loss notification"):
            fresh.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined")
        # The re-staged loss is live roster state: the surviving member's
        # arrival settles the group (require_all -> fails on the loss).
        outcome = fresh.accept(members[1], "stitch", ctx=env.ctx)
        assert outcome.held is False
        assert outcome.failure_reason == "collector_missing_members"

    def test_loss_for_a_member_outside_the_roster_crashes(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        _members, group_id = env.seed_group(count=2)
        with pytest.raises(OrchestrationInvariantError):
            env.executor.notify_member_lost("stitch", group_id, "tok-not-a-member", "quarantined")
        # I-5 (fix round 2): the rejected loss notification must not leave a
        # phantom _pending entry behind — self._pending was installed
        # BEFORE the roster-membership check in the pre-fix code.
        assert env.executor._executor._pending == {}

    def test_invalid_member_key_arrival_leaves_no_phantom_pending_entry(self, collector_env: _CollectorEnv) -> None:
        # I-5 (fix round 2): same install-after-validate fix on the accept()
        # side. A rejected arrival for a bogus member_key must not leave a
        # ghost _PendingGroup that WS5's satisfiability gate would count.
        env = collector_env
        members, group_id = env.seed_group(count=1)
        bogus = TokenInfo(
            row_id=members[0].row_id,
            token_id="bogus-token",
            row_data=members[0].row_data,
            lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id=group_id, member_key="not-a-real-member"),),
        )
        with pytest.raises(AuditIntegrityError):
            env.executor.accept(bogus, "stitch")
        assert env.executor._executor._pending == {}
        # The real member still settles normally afterward — no ghost blocked it.
        outcome = env.executor.accept(members[0], "stitch")
        assert outcome.held is False


class TestFlush:
    @pytest.mark.parametrize(("outer_state", "outer_operation"), [("outer_state", None), (None, "source_load")])
    def test_flush_scopes_member_ids_and_state_to_plugin_call(
        self, collector_env: _CollectorEnv, monkeypatch: pytest.MonkeyPatch, outer_state: str | None, outer_operation: str | None
    ) -> None:
        env = collector_env
        members, _ = env.seed_group(count=2)
        env.ctx.node_id = "outer_node"
        env.ctx.state_id = outer_state
        env.ctx.operation_id = outer_operation
        env.ctx.token = members[0]
        env.ctx.contract = members[0].row_data.contract
        env.ctx.batch_token_ids = ("outer_token",)
        process = env.transform.process

        def check_context(rows: list[PipelineRow], ctx: PluginContext) -> Any:
            assert ctx.node_id == env.node_id
            assert ctx.batch_token_ids == tuple(member.token_id for member in members)
            assert ctx.state_id is not None and ctx.state_id != outer_state
            assert ctx.operation_id is None
            assert ctx.token is None
            assert ctx.contract is None
            assert env.factory.execution.get_node_state(ctx.state_id).node_id == env.node_id
            return process(rows, ctx)

        monkeypatch.setattr(env.transform, "process", check_context)
        env.executor.accept(members[1], "stitch", ctx=env.ctx)
        env.executor.accept(members[0], "stitch", ctx=env.ctx)
        assert env.ctx.node_id == "outer_node"
        assert env.ctx.state_id == outer_state
        assert env.ctx.operation_id == outer_operation
        assert env.ctx.token is members[0]
        assert env.ctx.contract is members[0].row_data.contract
        assert env.ctx.batch_token_ids == ("outer_token",)

    def test_flush_orders_members_by_opener_ordinal_not_arrival_order(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=3)  # ordinals 0,1,2
        env.executor.accept(members[2], "stitch")  # arrive out of order
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.accept(members[1], "stitch")
        assert outcome.held is False
        # The recording plugin observed rows in ordinal order 0,1,2:
        assert env.transform.seen_rows == [m.row_data.to_dict() for m in members]
        assert outcome.consumed_tokens == tuple(members)

    def test_flush_order_resolves_a_merged_member_through_the_opener_ordinals(self, collector_env: _CollectorEnv) -> None:
        # A member whose subtree forked-and-coalesced arrives as a merged token
        # with a FRESH token_id; its member_key (the opener child's token_id)
        # still resolves the ordinal via token_parents (spec §5, arch minor 3).
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        merged = env.reissue_with_new_token_id(members[0])  # fresh token_id, same frame
        env.executor.accept(members[1], "stitch")
        outcome = env.executor.accept(merged, "stitch")
        assert outcome.held is False
        assert env.transform.seen_rows[0] == merged.row_data.to_dict()  # ordinal 0 first

    def test_group_relative_quarantine_indices(self, collector_env: _CollectorEnv) -> None:
        # Indices are relative to the FLUSHED GROUP in ordinal order —
        # validated_quarantined_indices reused with buffered_token_count=len(group).
        env = collector_env
        env.transform.quarantine_indices = [1]
        members, _group_id = env.seed_group(count=3)
        outcome = None
        for m in members:
            outcome = env.executor.accept(m, "stitch")
        assert outcome is not None and outcome.held is False
        assert env.quarantined_token_ids() == [members[1].token_id]

    def test_all_quarantined_with_output_is_an_invariant_violation(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        env.transform.quarantine_indices = [0, 1]
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        with pytest.raises(BatchQuarantineContradictionError) as raised:
            env.executor.accept(members[1], "stitch")
        assert raised.value.failure_kind == "every_input_quarantined_with_emission"
        assert raised.value.plugin == env.transform.name
        assert raised.value.node_id == str(env.node_id)
        assert raised.value.run_id == env.run_id
        assert (raised.value.buffered_token_count, raised.value.emitted_row_count) == (2, 1)

    def test_all_quarantined_without_output_is_an_invariant_violation(self, collector_env: _CollectorEnv) -> None:
        # I-1 (fix round 2): the pre-fix guard only checked `output_rows and
        # not surviving`, so an all-quarantined flush that ALSO emits zero
        # rows (success_empty() + quarantine metadata covering everyone)
        # fell through to collect_tokens(members=(), …) and died two layers
        # down on its own generic "requires at least one member token"
        # guard — a confusing crash site for what is the SAME collector-level
        # invariant violation as the "with output" case above.
        env = collector_env
        env.transform.declare_passthrough_filter()
        env.transform.quarantine_indices = [0, 1]
        env.transform.return_zero_rows = True
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        with pytest.raises(OrchestrationInvariantError) as raised:
            env.executor.accept(members[1], "stitch")
        # The collector's own check, not the shared one about rows given out.
        assert type(raised.value) is OrchestrationInvariantError

    def test_success_with_neither_row_nor_rows_is_a_contract_violation(self, collector_env: _CollectorEnv) -> None:
        # aggregation.py's guard, replicated with the same semantics: a Tier-2
        # violation that fails the group (operator ruling 2026-09-23, B2).
        env = collector_env
        env.transform.return_empty_success = True
        members, _group_id = env.seed_group(count=1)
        outcome = env.executor.accept(members[0], "stitch")
        assert outcome.failure_reason == "collector_contract_violation"
        assert outcome.released_tokens == ()
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["type"] == "PluginContractViolation"
        assert "neither row nor rows" in flush_error["exception"]

    def test_passthrough_quarantine_goes_through_ordinary_transform_mode_handling(self, collector_env: _CollectorEnv) -> None:
        # Collectors are transform-only; a plugin returning per-row passthrough
        # shape (rows out == rows in) still goes through ordinary transform-mode
        # quarantine handling — pinned via a plugin with len(rows)==len(members).
        env = collector_env
        env.transform.declare_passthrough_filter()
        env.transform.quarantine_indices = [0]
        env.transform.echo_rows = True  # rows out == rows in
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.accept(members[1], "stitch")
        assert outcome.held is False
        assert env.quarantined_token_ids() == [members[0].token_id]

    def test_transform_error_message_does_not_misattribute_lost_members_under_require_all(self, best_effort_env: _CollectorEnv) -> None:
        # I-2 (fix round 2): _fail_group is shared by the require_all-loss
        # arm AND the collector_transform_error arm; the OLD message
        # hardcoded "lost members ... under require_all" for both, even
        # though a transform-error failure under best_effort with no losses
        # has neither a require_all policy nor any lost members. The durable
        # audit record must not claim a cause it didn't have.
        env = best_effort_env
        env.transform.return_error = True
        members, _group_id = env.seed_group(count=1)
        outcome = env.executor.accept(members[0], "stitch")
        assert outcome.failure_reason == "collector_transform_error"
        exception_text = env.node_state_error_exception_for_token(node="stitch", token_id=members[0].token_id)
        assert "under require_all" not in exception_text
        assert "collector_transform_error" in exception_text

    def test_empty_group_cannot_fail_at_another_collector(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        group_id = env.seed_empty_group()
        second_id = NodeID(register_test_node(env.factory.data_flow, env.run_id, "other_stitch"))
        fresh = env.fresh_executor(second_collector_node_id=second_id)
        with pytest.raises(AuditIntegrityError, match=r"other_stitch.*opener.*stitch"):
            fresh.notify_empty_group("other_stitch", group_id)
        assert env.factory.barrier_restore.collector_group_failure_node(run_id=env.run_id, group_id=group_id) is None

    def test_empty_group_close_never_invokes_plugin(self, collector_env: _CollectorEnv, best_effort_env: _CollectorEnv) -> None:
        for env, expect_failure in ((collector_env, True), (best_effort_env, False)):
            group_id = env.seed_empty_group()
            outcome = env.executor.notify_empty_group("stitch", group_id)
            assert env.transform.call_count == 0
            assert outcome.closed_without_plugin == "empty_expansion"
            assert (outcome.failure_reason == "empty_expansion") is expect_failure
            assert env.factory.run_status_projection.count_failed_collector_groups(env.run_id) == int(expect_failure)
            env.executor.notify_empty_group("stitch", group_id)
            assert env.factory.run_status_projection.count_failed_collector_groups(env.run_id) == int(expect_failure)

    def test_all_members_lost_best_effort_closes_without_plugin(self, best_effort_env: _CollectorEnv) -> None:
        env = best_effort_env
        members, group_id = env.seed_group(count=2)
        env.executor.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined")
        outcome = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert outcome is not None
        assert outcome.closed_without_plugin == "all_members_lost"
        assert env.transform.call_count == 0

    def test_all_members_lost_require_all_records_one_group_failure(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, group_id = env.seed_group(count=2)
        assert env.executor.notify_member_lost("stitch", group_id, members[0].token_id, "quarantined") is None
        outcome = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert outcome is not None and outcome.failure_reason == "collector_missing_members"
        assert outcome.consumed_tokens == ()
        assert env.factory.run_status_projection.count_failed_collector_groups(env.run_id) == 1

    def test_plugin_emitting_zero_rows_flushes_the_contract_guard_and_mints_an_empty_release_durably(
        self, collector_env: _CollectorEnv
    ) -> None:
        """B-4: a plugin that intentionally emits nothing (TransformResult.success_empty(),
        rows=()) still DOES invoke the plugin (unlike notify_empty_group/all_members_lost,
        which close without ever calling it) — it must pass the "neither row nor rows"
        contract guard (rows=() is not None, so this is not the return_empty_success
        duck-typed shape), skip the all-quarantined guard entirely (output_rows is empty,
        so there's nothing to check members against), and mint the M=0 durable release
        group via collect_tokens (T3 fix-round ruling 1) rather than silently no-op'ing.

        (The addendum's literal "success_multi([])" is invalid — success_multi requires
        at least one row (results.py:422-424); success_empty() is the actual auditable
        zero-emission shape and is what a real plugin would return here.)
        """
        env = collector_env
        env.transform.declare_passthrough_filter()
        env.transform.return_zero_rows = True
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.accept(members[1], "stitch")

        assert outcome.held is False
        assert outcome.released_tokens == ()
        assert outcome.consumed_tokens == tuple(members)
        assert env.transform.call_count == 1  # the plugin WAS invoked, unlike an engine-closed empty/all-lost group

        records = env.factory.data_flow.get_group_records_for_run(env.run_id)
        release_records = [r for r in records if r["group_id"] != group_id and r["kind"] == "expand"]
        assert len(release_records) == 1
        assert release_records[0]["member_count"] == 0


def _flush_audit_state(env: _CollectorEnv, group_id: str, members: list[TokenInfo]) -> Any:
    from sqlalchemy import select

    record = env.factory.barrier_restore.get_group_record(run_id=env.run_id, group_id=group_id)
    assert record is not None
    member_ids = {member.token_id for member in members}
    with env.db.connection() as conn:
        rows = (
            conn.execute(
                select(node_states_table)
                .where(node_states_table.c.run_id == env.run_id)
                .where(node_states_table.c.node_id == str(env.node_id))
                .where(node_states_table.c.token_id == record.opener_token_id)
            )
            .mappings()
            .all()
        )
    flushes = [row for row in rows if row["token_id"] not in member_ids]
    assert len(flushes) == 1
    return flushes[0]


def _member_hold_states(env: _CollectorEnv, members: list[TokenInfo]) -> list[Any]:
    from sqlalchemy import select

    with env.db.connection() as conn:
        return list(
            conn.execute(
                select(node_states_table)
                .where(node_states_table.c.run_id == env.run_id)
                .where(node_states_table.c.node_id == str(env.node_id))
                .where(node_states_table.c.token_id.in_([member.token_id for member in members]))
            )
            .mappings()
            .all()
        )


class _ScriptedContext:
    """A plugin's post-execution context: returns a fixed payload and counts serialisations."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.to_dict_calls = 0

    def to_dict(self) -> dict[str, Any]:
        self.to_dict_calls += 1
        return dict(self._payload)


class TestFlushAudit:
    def test_flush_persists_success_reason(self, collector_env: _CollectorEnv) -> None:
        import json

        from sqlalchemy import select

        env = collector_env
        env.transform.quarantine_indices = [0]
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")
        flush = _flush_audit_state(env, group_id, members)
        assert flush["status"] == NodeStateStatus.COMPLETED.value
        assert flush["success_reason_json"] is not None
        assert json.loads(flush["success_reason_json"]) == {"action": "collected", "metadata": {"quarantined_indices": [0]}}
        with env.db.connection() as conn:
            member_reasons = (
                conn.execute(
                    select(node_states_table.c.success_reason_json)
                    .where(node_states_table.c.run_id == env.run_id)
                    .where(node_states_table.c.node_id == str(env.node_id))
                    .where(node_states_table.c.token_id.in_([member.token_id for member in members]))
                )
                .scalars()
                .all()
            )
        assert member_reasons == [None, None]

    def test_flush_persists_ordinary_success_reason_without_context(self, collector_env: _CollectorEnv) -> None:
        import json

        env = collector_env
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")
        flush = _flush_audit_state(env, group_id, members)
        assert flush["success_reason_json"] is not None
        assert json.loads(flush["success_reason_json"]) == {"action": "collected"}
        assert flush["context_after_json"] is None

    def test_flush_persists_plugin_context_after(self, collector_env: _CollectorEnv) -> None:
        import json

        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        context = GateEvaluationContext(condition="items accepted", result="True", route_label="true")
        env.transform.context_after = context
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")
        flush = _flush_audit_state(env, group_id, members)
        assert flush["context_after_json"] is not None
        assert json.loads(flush["context_after_json"]) == context.to_dict()

    def test_loss_triggered_flush_persists_reason(self, best_effort_env: _CollectorEnv) -> None:
        import json

        env = best_effort_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert outcome is not None and outcome.held is False
        flush = _flush_audit_state(env, group_id, members)
        assert flush["success_reason_json"] is not None
        assert json.loads(flush["success_reason_json"]) == {"action": "collected"}

    def test_failed_flush_has_error_and_no_success_reason(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        env.transform.return_error = True
        members, group_id = env.seed_group(count=2)
        for member in members:
            outcome = env.executor.accept(member, "stitch")
        assert outcome.failure_reason == "collector_transform_error"
        flush = _flush_audit_state(env, group_id, members)
        assert flush["status"] == NodeStateStatus.FAILED.value
        assert flush["error_json"] is not None
        assert flush["success_reason_json"] is None

    def test_plugin_free_closes_create_no_success_reason(self, best_effort_env: _CollectorEnv) -> None:
        from sqlalchemy import select

        env = best_effort_env
        empty_group = env.seed_empty_group()
        env.executor.notify_empty_group("stitch", empty_group)
        members, lost_group = env.seed_group(count=2)
        for member in members:
            env.executor.notify_member_lost("stitch", lost_group, member.token_id, "quarantined")
        assert env.transform.call_count == 0
        with env.db.connection() as conn:
            reasons = (
                conn.execute(
                    select(node_states_table.c.success_reason_json)
                    .where(node_states_table.c.run_id == env.run_id)
                    .where(node_states_table.c.node_id == str(env.node_id))
                )
                .scalars()
                .all()
            )
        assert reasons == []

    def test_restored_close_persists_reason(self, collector_env: _CollectorEnv) -> None:
        import json

        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        env.factory.execution.begin_node_state(
            token_id=members[1].token_id,
            node_id=str(env.node_id),
            member_token=env.setup.coordination_token.membership,
            step_index=1,
            input_data=members[1].row_data.to_dict(),
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        items = [env.blocked_item_for(member, collector_name="stitch") for member in members]
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items,
            state_ids=env.state_ids_for(items),
            attempt_offsets={member.token_id: 0 for member in members},
            resume_checkpoint_id="ckpt-1",
        )
        outcomes = fresh.flush_restored_complete_groups(ctx=env.ctx)
        assert len(outcomes) == 1 and outcomes[0].held is False
        flush = _flush_audit_state(env, group_id, members)
        assert flush["success_reason_json"] is not None
        assert json.loads(flush["success_reason_json"]) == {"action": "collected"}

    @pytest.mark.parametrize("bad_field", ["success_reason", "context_after"])
    def test_unserialisable_plugin_metadata_raises_before_any_side_effect(self, collector_env: _CollectorEnv, bad_field: str) -> None:
        """A plugin's reason or context that the audit write would refuse is refused
        BEFORE the release: no child token is minted, no member hold is closed, and no
        quarantine terminal is written. The group stays installed with every hold OPEN,
        as after a plugin exception, and the flush state is auto-failed."""
        env = collector_env
        env.transform.quarantine_indices = [0]
        if bad_field == "success_reason":
            env.transform.extra_reason_metadata = {"ratio": float("nan")}
        else:
            env.transform.context_after = _ScriptedContext({"ratio": float("nan")})
        members, group_id = env.seed_group(count=2)
        member_ids = {member.token_id for member in members}
        env.executor.accept(members[0], "stitch")

        with pytest.raises(ValueError, match="non-finite"):
            env.executor.accept(members[1], "stitch")

        records = env.factory.data_flow.get_group_records_for_run(env.run_id)
        assert [record for record in records if record["group_id"] != group_id] == []
        assert env.open_hold_token_ids(node="stitch") == sorted(member_ids)
        assert env.quarantined_token_ids() == []
        assert env.executor.buffered_member_count() == 2
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids=member_ids)
        assert flush_error["type"] == "ValueError"
        assert flush_error["phase"] == "collector_flush"

    def test_flush_context_is_serialised_once_and_persisted_as_serialised(self, collector_env: _CollectorEnv) -> None:
        """The early validation and the write share one serialisation: the context is
        rendered exactly once, and that rendering is what the flush state holds."""
        import json

        env = collector_env
        context = _ScriptedContext({"pool": "p1", "served": 2})
        env.transform.context_after = context
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")

        assert context.to_dict_calls == 1
        flush = _flush_audit_state(env, group_id, members)
        assert flush["context_after_json"] is not None
        assert json.loads(flush["context_after_json"]) == {"pool": "p1", "served": 2}

    def test_member_holds_carry_neither_reason_nor_context(self, collector_env: _CollectorEnv) -> None:
        """The batch-wide reason and context belong to the flush state only: neither the
        quarantined member's FAILED hold nor the survivor's COMPLETED hold carries them."""
        import json

        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        context = GateEvaluationContext(condition="items accepted", result="True", route_label="true")
        env.transform.context_after = context
        env.transform.quarantine_indices = [0]
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")

        flush = _flush_audit_state(env, group_id, members)
        assert flush["context_after_json"] is not None
        assert json.loads(flush["context_after_json"]) == context.to_dict()
        holds = {row["token_id"]: row for row in _member_hold_states(env, members)}
        assert holds[members[0].token_id]["status"] == NodeStateStatus.FAILED.value
        assert holds[members[1].token_id]["status"] == NodeStateStatus.COMPLETED.value
        for hold in holds.values():
            assert hold["success_reason_json"] is None
            assert hold["context_after_json"] is None

    @pytest.mark.parametrize("second_context", ["different", "none"])
    def test_successive_groups_persist_only_their_own_reason_and_context(self, collector_env: _CollectorEnv, second_context: str) -> None:
        import json

        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        first = GateEvaluationContext(condition="first group", result="True", route_label="true")
        env.transform.context_after = first
        env.transform.quarantine_indices = [0]
        first_members, first_group = env.seed_group(count=2)
        for member in first_members:
            env.executor.accept(member, "stitch")

        second = (
            GateEvaluationContext(condition="second group", result="False", route_label="false") if second_context == "different" else None
        )
        env.transform.context_after = second
        env.transform.quarantine_indices = []
        second_members, second_group = env.seed_group(count=2)
        for member in second_members:
            env.executor.accept(member, "stitch")

        first_flush = _flush_audit_state(env, first_group, first_members)
        second_flush = _flush_audit_state(env, second_group, second_members)
        assert first_flush["success_reason_json"] is not None
        assert json.loads(first_flush["success_reason_json"]) == {"action": "collected", "metadata": {"quarantined_indices": [0]}}
        assert first_flush["context_after_json"] is not None
        assert json.loads(first_flush["context_after_json"]) == first.to_dict()
        assert second_flush["success_reason_json"] is not None
        assert json.loads(second_flush["success_reason_json"]) == {"action": "collected"}
        if second is None:
            assert second_flush["context_after_json"] is None
        else:
            assert second_flush["context_after_json"] is not None
            assert json.loads(second_flush["context_after_json"]) == second.to_dict()


class TestFailedFlushContext:
    """The plugin's returned error may carry post-execution context; the FAILED flush
    state persists it, member holds never do, and no other failure arm has one."""

    def test_failed_flush_persists_plugin_error_context(self, collector_env: _CollectorEnv) -> None:
        import json

        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        context = GateEvaluationContext(condition="partial run", result="False", route_label="false")
        env.transform.return_error = True
        env.transform.context_after = context
        members, group_id = env.seed_group(count=2)
        for member in members:
            outcome = env.executor.accept(member, "stitch")

        assert outcome.failure_reason == "collector_transform_error"
        flush = _flush_audit_state(env, group_id, members)
        assert flush["status"] == NodeStateStatus.FAILED.value
        assert flush["success_reason_json"] is None
        assert flush["context_after_json"] is not None
        assert json.loads(flush["context_after_json"]) == context.to_dict()
        holds = _member_hold_states(env, members)
        assert [hold["status"] for hold in holds] == [NodeStateStatus.FAILED.value] * 2
        assert [(hold["success_reason_json"], hold["context_after_json"]) for hold in holds] == [(None, None)] * 2

    def test_failed_flush_context_is_serialised_once(self, collector_env: _CollectorEnv) -> None:
        import json

        env = collector_env
        context = _ScriptedContext({"attempted": 2})
        env.transform.return_error = True
        env.transform.context_after = context
        members, group_id = env.seed_group(count=2)
        for member in members:
            env.executor.accept(member, "stitch")

        assert context.to_dict_calls == 1
        flush = _flush_audit_state(env, group_id, members)
        assert flush["context_after_json"] is not None
        assert json.loads(flush["context_after_json"]) == {"attempted": 2}

    def test_unserialisable_error_context_raises_before_any_verdict_write(self, collector_env: _CollectorEnv) -> None:
        """A returned error whose context the audit write refuses is a plugin bug: it raises
        before the group verdict, so no group failure row exists and every hold stays OPEN."""
        env = collector_env
        env.transform.return_error = True
        env.transform.context_after = _ScriptedContext({"ratio": float("nan")})
        members, _group_id = env.seed_group(count=2)
        member_ids = {member.token_id for member in members}
        env.executor.accept(members[0], "stitch")

        with pytest.raises(ValueError, match="non-finite"):
            env.executor.accept(members[1], "stitch")

        assert env.factory.run_status_projection.count_failed_collector_groups(env.run_id) == 0
        assert env.open_hold_token_ids(node="stitch") == sorted(member_ids)
        assert env.executor.buffered_member_count() == 2
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids=member_ids)
        assert flush_error["type"] == "ValueError"
        assert flush_error["phase"] == "collector_flush"

    def test_contract_violation_after_a_contextual_success_writes_no_context(self, collector_env: _CollectorEnv) -> None:
        """A success result's context does not leak onto the FAILED flush state when the
        engine's own output check fails the group."""
        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        env.transform.context_after = GateEvaluationContext(condition="ran", result="True", route_label="true")
        env.transform.emit_assembled = _NON_CANONICAL_INT
        members, group_id = env.seed_group(count=2)
        for member in members:
            outcome = env.executor.accept(member, "stitch")

        assert outcome.failure_reason == "collector_contract_violation"
        flush = _flush_audit_state(env, group_id, members)
        assert flush["status"] == NodeStateStatus.FAILED.value
        assert flush["context_after_json"] is None
        assert [hold["context_after_json"] for hold in _member_hold_states(env, members)] == [None, None]

    def test_input_preflight_violation_writes_no_context(self, collector_env: _CollectorEnv) -> None:
        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        env.transform.context_after = GateEvaluationContext(condition="ran", result="True", route_label="true")
        env.transform.input_schema = _StrictAssembledSchema
        members, group_id = env.seed_group(count=1)
        outcome = env.executor.accept(members[0], "stitch")

        assert outcome.failure_reason == "collector_contract_violation"
        assert env.transform.call_count == 0
        flush = _flush_audit_state(env, group_id, members)
        assert flush["context_after_json"] is None
        assert [hold["context_after_json"] for hold in _member_hold_states(env, members)] == [None]

    def test_plugin_free_failures_write_no_context(self, collector_env: _CollectorEnv) -> None:
        """require_all with a lost member and require_all with an empty roster never run the
        plugin: the lost-member verdict writes its held member's hold with NULL context, and
        neither writes a flush state."""
        from elspeth.contracts.node_state_context import GateEvaluationContext

        env = collector_env
        env.transform.context_after = GateEvaluationContext(condition="ran", result="True", route_label="true")
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.notify_member_lost("stitch", group_id, members[1].token_id, "quarantined")
        assert outcome is not None and outcome.failure_reason == "collector_missing_members"
        empty_group = env.seed_empty_group()
        empty = env.executor.notify_empty_group("stitch", empty_group)
        assert empty.failure_reason == "empty_expansion"

        assert env.transform.call_count == 0
        holds = _member_hold_states(env, members)
        assert [(hold["token_id"], hold["status"], hold["context_after_json"]) for hold in holds] == [
            (members[0].token_id, NodeStateStatus.FAILED.value, None)
        ]
        assert env.failed_flush_state_errors(node="stitch", member_token_ids={member.token_id for member in members}) == []


class TestFlushContractPreflight:
    """elspeth-c2fa61cf57 — the collector must check its own declared contract.

    Before this, `_execute_flush` called `transform.process` with NO preflight
    (`grep -n model_validate collector.py` returned nothing), while the identical
    plugin under `aggregations:` raised. A row violating the closer's own
    `mode: fixed` contract reached the plugin and the run banked a clean
    COMPLETED over it — under ADR-010's audit-complete posture, silence reads
    as "checked and passed", so this wrote a WRONG AUDIT FACT rather than
    merely missing a diagnostic.
    """

    def test_buffered_row_violating_the_declared_input_contract_fails_the_group(self, collector_env: _CollectorEnv) -> None:
        """The violation fails the WHOLE group, as a returned error would, and the
        run goes on (operator ruling 2026-09-23, elspeth-5887fb7928 B2)."""
        env = collector_env
        # The closer admits `assembled` only, so the arriving member `{"item": 0}`
        # carries a forbidden extra AND misses a required field — the same shape
        # as the reproduction's forwarded `id`.
        env.transform.input_schema = _StrictAssembledSchema
        members, _group_id = env.seed_group(count=1)

        outcome = env.executor.accept(members[0], "stitch", ctx=env.ctx)

        assert outcome.held is False
        assert outcome.failure_reason == "collector_contract_violation"
        assert outcome.consumed_tokens == tuple(members)
        assert outcome.released_tokens == ()
        # The plugin must never have seen the violating row — preflight, not postmortem.
        assert env.transform.call_count == 0
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["type"] == "PluginContractViolation"
        assert flush_error["exception"].startswith("Collector transform ")
        assert "input validation failed for buffered row 0: " in flush_error["exception"]
        # The member's own hold is closed with the group cause, not left OPEN.
        member_error = env.node_state_error_for_token(node="stitch", token_id=members[0].token_id)
        assert member_error["context"]["failure_reason"] == "collector_contract_violation"

    def test_the_preflight_failure_is_audited_against_the_flush_phase(self, collector_env: _CollectorEnv) -> None:
        # Recorded on the flush state, in the same phase the plugin-exception
        # case records, rather than escaping unattributed.
        env = collector_env
        env.transform.input_schema = _StrictAssembledSchema
        members, _group_id = env.seed_group(count=1)

        env.executor.accept(members[0], "stitch", ctx=env.ctx)

        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["phase"] == "collector_flush"

    def test_emitted_row_violating_the_declared_output_contract_fails_the_group(self, collector_env: _CollectorEnv) -> None:
        # The OUTPUT half. The audit lane could only ARGUE this one, because it
        # could not author a plugin that violates its own output schema without
        # writing one — which is exactly what a stand-in transform is for.
        env = collector_env
        env.transform.output_schema = _StrictItemSchema
        members, _group_id = env.seed_group(count=1)

        outcome = env.executor.accept(members[0], "stitch", ctx=env.ctx)

        assert outcome.failure_reason == "collector_contract_violation"
        assert outcome.released_tokens == ()
        # The plugin DID run — this is postflight, unlike the input case above.
        assert env.transform.call_count == 1
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert "output validation failed for emitted row 0: " in flush_error["exception"]

    @pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
    def test_emitted_non_canonical_output_fails_the_group_naming_no_value(self, collector_env: _CollectorEnv, declared: bool) -> None:
        """The rows to release must canonicalize, as at the aggregation and per-row seams.

        Released, the value would end the run at the next node's input hash. The
        violation comes from the shared value-free builder: it names the field
        only when the output schema declares it, and never the value.
        """
        env = collector_env
        env.transform.emit_assembled = _NON_CANONICAL_INT
        if declared:
            env.transform.output_schema = _DeclaresAssembledSchema
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch", ctx=env.ctx)

        outcome = env.executor.accept(members[1], "stitch", ctx=env.ctx)

        assert outcome.held is False
        assert outcome.failure_reason == "collector_contract_violation"
        assert outcome.consumed_tokens == tuple(members)
        assert outcome.released_tokens == ()
        assert env.transform.call_count == 1
        member_ids = {member.token_id for member in members}
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids=member_ids)
        location = "emitted row 0 field 'assembled'" if declared else "emitted row 0, in a field its output schema does not declare"
        assert flush_error["type"] == "PluginContractViolation"
        assert flush_error["phase"] == "collector_flush"
        assert flush_error["exception"].startswith(
            f"Collector transform 'recording_stitch' emitted non-canonical data at {location} (IntegerDomainError). "
        )
        member_errors = [env.node_state_error_for_token(node="stitch", token_id=token_id) for token_id in sorted(member_ids)]
        assert {error["context"]["failure_reason"] for error in member_errors} == {"collector_contract_violation"}
        assert str(_NON_CANONICAL_INT) not in repr([flush_error, *member_errors])

    @pytest.mark.parametrize("message", ["plugin rejected row 0", ""])
    def test_a_contract_violation_raised_by_the_plugin_fails_the_group(self, collector_env: _CollectorEnv, message: str) -> None:
        env = collector_env
        env.transform.raise_on_process = PluginContractViolation(message)
        members, _group_id = env.seed_group(count=1)

        outcome = env.executor.accept(members[0], "stitch", ctx=env.ctx)

        assert outcome.failure_reason == "collector_contract_violation"
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["exception"] == (message or "PluginContractViolation")

    def test_a_tier_1_contract_violation_still_aborts(self, collector_env: _CollectorEnv) -> None:
        """``SinkTransactionalInvariantError`` is a PluginContractViolation AND Tier 1;
        registration opts it out of the group-failure arm (ADR-008)."""
        env = collector_env
        env.transform.raise_on_process = SinkTransactionalInvariantError("commit boundary diverged")
        members, _group_id = env.seed_group(count=1)

        with pytest.raises(SinkTransactionalInvariantError, match="commit boundary diverged"):
            env.executor.accept(members[0], "stitch", ctx=env.ctx)

        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["type"] == "SinkTransactionalInvariantError"

    def test_a_conforming_group_still_flushes_under_the_same_locked_contract(self, collector_env: _CollectorEnv) -> None:
        """The paired control, and it must use a LOCKED schema too.

        A control that left the permissive default schema in place would pass
        whether or not the preflight ran, proving nothing. This one runs the
        identical `extra="forbid"` machinery over a member that CONFORMS, so it
        fails if the preflight is over-strict and passes only if it discriminates.
        """
        env = collector_env
        env.transform.input_schema = _StrictItemSchema
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch", ctx=env.ctx)
        outcome = env.executor.accept(members[1], "stitch", ctx=env.ctx)

        assert outcome.held is False
        assert env.transform.call_count == 1

    @pytest.mark.parametrize(("declared", "fails"), [("score", True), ("item", False)], ids=["absent", "present-control"])
    def test_a_member_omitting_a_declared_required_field_fails_the_group(
        self, collector_env: _CollectorEnv, declared: str, fails: bool
    ) -> None:
        """elspeth-5887fb7928 R1: the permissive model cannot see the declaration; the presence check does.

        Before, the plugin's own ``row[field]`` raised KeyError and the run
        ended. The control declares a field every member carries, so the check
        must discriminate rather than fail every group.
        """
        env = collector_env
        env.transform.declared_required_columns = frozenset({declared})
        members, _group_id = env.seed_group(count=1)

        outcome = env.executor.accept(members[0], "stitch", ctx=env.ctx)

        if not fails:
            assert outcome.failure_reason is None
            assert env.transform.call_count == 1
            return
        assert outcome.failure_reason == "collector_contract_violation"
        assert outcome.consumed_tokens == tuple(members)
        assert env.transform.call_count == 0
        [flush_error] = env.failed_flush_state_errors(node="stitch", member_token_ids={members[0].token_id})
        assert flush_error["phase"] == "collector_flush"
        assert flush_error["exception"].startswith(
            "Collector transform 'recording_stitch' (buffered row 0) requires input field(s) ['score'] that the arriving row does not carry."
        )


def test_collector_flush_plugin_exception_autofails_with_phase(collector_env: _CollectorEnv) -> None:
    env = collector_env
    env.transform.raise_on_process = RuntimeError("boom")
    members, _group_id = env.seed_group(count=1)
    with pytest.raises(RuntimeError):
        env.executor.accept(members[0], "stitch", ctx=env.ctx)
    # NodeStateGuard auto-failed the flush state with the new phase:
    assert env.latest_node_state_error_phase(node="stitch") == "collector_flush"


class TestRestore:
    """restore_from_journal (Task 7, F1 resume path).

    task-6-7-review-prep.md's C-1/I-5/I-6/I-7/I-8/M-4 plus the META-20b
    AMENDMENT (settled-token-set reconstruction). See CollectorJournalRestorer's
    module docstring for the full design rationale.
    """

    def test_restore_rebuilds_buffers_and_ordinal_flush_survives_takeover(self, collector_env: _CollectorEnv) -> None:
        # Plan's Step 1 headline test, adapted to the real fixture. Arrival
        # order is unrecoverable after takeover, ordinal order is not:
        # journal items handed in reversed order, a subsequent LIVE closing
        # arrival must still flush 0,1,2.
        env = collector_env
        members, _group_id = env.seed_group(count=3)
        env.executor.accept(members[1], "stitch")
        env.executor.accept(members[2], "stitch")
        items = [env.blocked_item_for(m, collector_name="stitch") for m in (members[1], members[2])]
        state_ids = env.state_ids_for(items)
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=list(reversed(items)),
            state_ids=state_ids,
            attempt_offsets={m.token_id: 0 for m in (members[1], members[2])},
            resume_checkpoint_id="ckpt-1",
        )
        assert fresh.buffered_member_count() == 2
        # An INCOMPLETE restored roster is not the flush sweep's to close.
        assert fresh.flush_restored_complete_groups(ctx=env.ctx) == ()
        assert fresh.transform.seen_rows == []
        outcome = fresh.accept(members[0], "stitch", ctx=env.ctx)
        assert outcome.held is False
        assert fresh.transform.seen_rows == [m.row_data.to_dict() for m in members]  # ordinal order

    def test_restore_rejects_unknown_collector(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        item = env.blocked_item_for(members[0], collector_name="not-registered")
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="unknown collector"):
            fresh.restore_from_journal(
                items=[item], state_ids=state_ids, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )

    def test_restore_requires_empty_executor(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")  # env.executor already has a pending group
        item = env.blocked_item_for(members[0], collector_name="stitch")
        state_ids = env.state_ids_for([item])
        with pytest.raises(OrchestrationInvariantError, match="empty executor"):
            env.executor.restore_from_journal(
                items=[item], state_ids=state_ids, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )

    def test_restore_missing_state_id_for_a_live_item_is_an_audit_inconsistency(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        item = env.blocked_item_for(members[0], collector_name="stitch")
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="No entry in state_ids"):
            fresh.restore_from_journal(items=[item], state_ids={}, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1")

    def test_restore_missing_attempt_offset_is_an_audit_inconsistency(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        item = env.blocked_item_for(members[0], collector_name="stitch")
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="No entry in attempt_offsets"):
            fresh.restore_from_journal(items=[item], state_ids=state_ids, attempt_offsets={}, resume_checkpoint_id="ckpt-1")

    def test_restore_out_of_roster_member_crashes(self, collector_env: _CollectorEnv) -> None:
        # I-6: a journal item's frame naming a member_key the durable roster
        # does not contain must raise the SAME AuditIntegrityError the
        # fresh-arrival path gives — restore is not exempt from this
        # cross-check just because the restorer cannot perform it itself
        # (it has no access to _open_group).
        import dataclasses

        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        item = env.blocked_item_for(members[0], collector_name="stitch")
        bogus_frame = LineageFrame(kind=FrameKind.EXPAND, group_id=group_id, member_key="not-a-real-member")
        item = dataclasses.replace(item, lineage_path=(bogus_frame,))
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="durable roster"):
            fresh.restore_from_journal(
                items=[item], state_ids=state_ids, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )

    def test_restore_ordinal_mismatch_crashes(self, collector_env: _CollectorEnv) -> None:
        # I-6's ordinal twin: roster-valid member, but no token_parents row
        # under the opener (the same cross-table inconsistency FIX 1 /
        # fix round 3 targets on the LIVE path — this is its restore twin).
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        env.delete_token_parents_row(token_id=members[0].token_id)
        item = env.blocked_item_for(members[0], collector_name="stitch")
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="token_parents ordinal"):
            fresh.restore_from_journal(
                items=[item], state_ids=state_ids, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )

    def test_restore_rejects_a_state_id_that_does_not_name_an_open_hold(self, collector_env: _CollectorEnv) -> None:
        # M-4: presence in the caller's state_ids mapping is not enough — the
        # named state_id must actually be OPEN at this node. A stale or
        # already-completed state_id restored into a _MemberEntry would be
        # double-completed at flush.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        item = env.blocked_item_for(members[0], collector_name="stitch")
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="does not name an OPEN node_state"):
            fresh.restore_from_journal(
                items=[item],
                state_ids={members[0].token_id: "bogus-state-id"},
                attempt_offsets={members[0].token_id: 0},
                resume_checkpoint_id="ckpt-1",
            )

    def test_restore_of_a_complete_roster_flushes_through_the_post_restore_trigger(self, collector_env: _CollectorEnv) -> None:
        # I-8 under journal-before-dispatch (integration plan B7, WS4 fix
        # round 2 (a)): every arrival is journaled BLOCKED before the accept
        # that completes the roster, so a crash between the last adoption
        # and collect_tokens committing leaves a roster COMPLETE in the
        # journal on the ORDINARY crash-mid-flush path. Restore has no
        # PluginContext: it installs the group and parks it for the
        # post-restore flush sweep, which closes it exactly as a live closing
        # accept() would (ordinal order, holds completed, settled memory).
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        # The second member's own accept()-time durable hold, written
        # without the live executor (which would auto-flush the roster away).
        env.factory.execution.begin_node_state(
            token_id=members[1].token_id,
            node_id=str(env.node_id),
            member_token=env.setup.coordination_token.membership,
            step_index=1,
            input_data=members[1].row_data.to_dict(),
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        items = [env.blocked_item_for(m, collector_name="stitch") for m in reversed(members)]
        state_ids = env.state_ids_for(items)
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items,
            state_ids=state_ids,
            attempt_offsets={m.token_id: 0 for m in members},
            resume_checkpoint_id="ckpt-1",
        )
        # Restore installs but never flushes (no PluginContext here).
        assert fresh.buffered_member_count() == 2
        assert fresh.transform.seen_rows == []
        assert env.open_hold_token_ids(node="stitch") == sorted(m.token_id for m in members)

        outcomes = fresh.flush_restored_complete_groups(ctx=env.ctx)

        # Mutant R-1 (restore parks nothing / the sweep closes nothing):
        # the sweep must produce the closing outcome itself.
        assert len(outcomes) == 1
        assert outcomes[0].held is False
        assert outcomes[0].group_id == group_id
        assert [t.token_id for t in outcomes[0].consumed_tokens] == [m.token_id for m in members]
        assert fresh.transform.seen_rows == [m.row_data.to_dict() for m in members]  # ordinal order
        assert fresh.buffered_member_count() == 0
        assert env.open_hold_token_ids(node="stitch") == []
        # Idempotent: the parked keys were consumed.
        assert fresh.flush_restored_complete_groups(ctx=env.ctx) == ()
        # The settled memory a post-closure redelivery needs was recorded by
        # the close path, same as a live closure.
        assert fresh.accept(members[0], "stitch", ctx=env.ctx).held is True
        assert fresh.transform.seen_rows == [m.row_data.to_dict() for m in members]  # no second flush

    def _record_ledger_loss(self, env: _CollectorEnv, *, group_id: str, member: TokenInfo, reason: str, adopted: bool) -> None:
        with env.db.write_connection() as conn:
            record_group_loss(
                conn,
                run_id=env.run_id,
                spec=GroupLossSpec(
                    closer_name="stitch", group_id=group_id, member_key=member.token_id, token_id=member.token_id, reason=reason
                ),
                recorded_by="crashed-leader",
                now=datetime.now(UTC),
            )
            if adopted:
                from sqlalchemy import update

                from elspeth.core.landscape.schema import group_losses_table

                conn.execute(
                    update(group_losses_table)
                    .where(group_losses_table.c.run_id == env.run_id)
                    .where(group_losses_table.c.member_key == member.token_id)
                    .values(adopted_epoch=1)
                )

    def test_restore_rebuilds_pending_lost_from_the_full_ledger_including_adopted_losses(self, collector_env: _CollectorEnv) -> None:
        # WS4 fix round 2 (b), broadened: a loss the crashed leader already
        # ADOPTED is absent from list_unadopted_group_losses, so the
        # journal-first replay can never re-stage it — only a full-ledger
        # rebuild at restore puts it back into the roster accounting.
        env = collector_env
        members, group_id = env.seed_group(count=3)
        env.executor.accept(members[1], "stitch")
        self._record_ledger_loss(env, group_id=group_id, member=members[0], reason="quarantined", adopted=True)
        items = [env.blocked_item_for(members[1], collector_name="stitch")]
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items, state_ids=env.state_ids_for(items), attempt_offsets={members[1].token_id: 0}, resume_checkpoint_id="ckpt-1"
        )
        # (i) Mutant L-1 (rebuild reads only UNADOPTED losses): the adopted
        # pre-crash loss must be in pending.lost after restore.
        assert fresh._executor._pending[("stitch", group_id)].lost == {members[0].token_id: "quarantined"}
        assert fresh.has_replayed_member_loss("stitch", group_id, members[0].token_id) is True
        # An outstanding member keeps the roster open; the sweep has nothing.
        assert fresh.flush_restored_complete_groups(ctx=env.ctx) == ()
        # (ii) A loss recorded AFTER restore (what the replay actually sees)
        # is re-notified exactly once in this session and settles the group.
        assert fresh.has_replayed_member_loss("stitch", group_id, members[2].token_id) is False
        outcome = fresh.notify_member_lost("stitch", group_id, members[2].token_id, "quarantined")
        assert outcome is not None and outcome.held is False
        assert outcome.failure_reason == "collector_missing_members"
        assert [t.token_id for t in outcome.consumed_tokens] == [members[1].token_id]

    def test_restore_parks_a_roster_completed_by_a_ledger_loss_for_the_flush_sweep(self, collector_env: _CollectorEnv) -> None:
        # A roster complete only once the ledger loss is rebuilt: restore
        # parks it and the sweep renders the require_all verdict through
        # _close_group -> _fail_group, exactly as a live closing loss would.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[1], "stitch")
        self._record_ledger_loss(env, group_id=group_id, member=members[0], reason="quarantined", adopted=True)
        items = [env.blocked_item_for(members[1], collector_name="stitch")]
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items, state_ids=env.state_ids_for(items), attempt_offsets={members[1].token_id: 0}, resume_checkpoint_id="ckpt-1"
        )
        outcomes = fresh.flush_restored_complete_groups(ctx=env.ctx)
        assert len(outcomes) == 1
        assert outcomes[0].failure_reason == "collector_missing_members"
        assert fresh.transform.seen_rows == []  # require_all failure never invokes the plugin
        assert fresh.buffered_member_count() == 0
        assert env.open_hold_token_ids(node="stitch") == []

    def test_restore_rejects_a_ledger_loss_for_a_member_outside_the_roster(self, collector_env: _CollectorEnv) -> None:
        # Restore validates the loss against minted lineage before installing pending state.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        with env.db.write_connection() as conn:
            record_group_loss(
                conn,
                run_id=env.run_id,
                spec=GroupLossSpec(
                    closer_name="stitch",
                    group_id=group_id,
                    # A real token (group_losses.token_id is a foreign key)
                    # claiming a member_key the durable roster never minted.
                    member_key="not-a-real-member",
                    token_id=members[1].token_id,
                    reason="quarantined",
                ),
                recorded_by="crashed-leader",
                now=datetime.now(UTC),
            )
        items = [env.blocked_item_for(members[0], collector_name="stitch")]
        fresh = env.fresh_executor()
        with pytest.raises(AuditIntegrityError, match="carries no matching minted lineage frame"):
            fresh.restore_from_journal(
                items=items, state_ids=env.state_ids_for(items), attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )
        assert fresh._executor._pending == {}  # validate-before-mutate

    def test_restore_rejects_a_ledger_loss_for_a_journaled_arrival(self, collector_env: _CollectorEnv) -> None:
        # The same arrived-and-lost invariant notify_member_lost enforces live.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        self._record_ledger_loss(env, group_id=group_id, member=members[0], reason="quarantined", adopted=False)
        items = [env.blocked_item_for(members[0], collector_name="stitch")]
        fresh = env.fresh_executor()
        with pytest.raises(OrchestrationInvariantError, match="both a journaled arrival and a ledger loss"):
            fresh.restore_from_journal(
                items=items, state_ids=env.state_ids_for(items), attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )
        assert fresh._executor._pending == {}  # validate-before-mutate

    def _park_complete_group(self, env: _CollectorEnv, fresh: _EnvExecutor, count: int = 2) -> tuple[list[TokenInfo], str]:
        """Seed a group, complete it durably outside the live executor, and
        return it ready to be restored as a parked complete roster."""
        members, group_id = env.seed_group(count=count)
        env.executor.accept(members[0], "stitch")
        for member in members[1:]:
            env.factory.execution.begin_node_state(
                token_id=member.token_id,
                node_id=str(env.node_id),
                member_token=env.setup.coordination_token.membership,
                step_index=1,
                input_data=member.row_data.to_dict(),
                attempt=FIRST_NODE_ATTEMPT,
                resume_checkpoint_id=None,
            )
        return members, group_id

    def test_flush_sweep_resumes_after_a_plugin_exception_on_a_later_group(self, collector_env: _CollectorEnv) -> None:
        # Fix round 3 (I-1): two parked groups, the plugin raises on the
        # SECOND. The first group's close is durable and its outcome must
        # still reach the caller; the second stays parked; the retry sweep
        # delivers the first outcome and closes the second. The earlier
        # shape (clear the parked list, then close in one loop) left the
        # second group installed-but-unparked and the retry returning () —
        # the permanently-unflushable wedge the sweep exists to prevent.
        env = collector_env
        fresh = env.fresh_executor()
        members_a, group_a = self._park_complete_group(env, fresh)
        members_b, group_b = self._park_complete_group(env, fresh)
        items = [env.blocked_item_for(m, collector_name="stitch") for m in (*members_a, *members_b)]
        fresh.restore_from_journal(
            items=items,
            state_ids=env.state_ids_for(items),
            attempt_offsets={m.token_id: 0 for m in (*members_a, *members_b)},
            resume_checkpoint_id="ckpt-1",
        )
        assert fresh._executor._restored_complete_keys == [("stitch", group_a), ("stitch", group_b)]

        calls = {"n": 0}
        original_process = fresh.transform.process

        def raise_on_second(rows: list[PipelineRow], ctx: PluginContext) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom on group b")
            return original_process(rows, ctx)

        fresh.transform.process = raise_on_second  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="boom on group b"):
            fresh.flush_restored_complete_groups(ctx=env.ctx)
        # Mutant P-1 (un-park BEFORE the close): group b would be gone from
        # the parked list here and the retry would return () with b still
        # installed. Group a closed durably; b stays parked and installed.
        assert fresh._executor._restored_complete_keys == [("stitch", group_b)]
        assert ("stitch", group_b) in fresh._executor._pending
        assert ("stitch", group_a) not in fresh._executor._pending
        assert env.open_hold_token_ids(node="stitch") == sorted(m.token_id for m in members_b)

        outcomes = fresh.flush_restored_complete_groups(ctx=env.ctx)
        assert [o.group_id for o in outcomes] == [group_a, group_b]
        assert all(o.held is False for o in outcomes)
        assert fresh._executor._restored_complete_keys == []
        assert fresh.buffered_member_count() == 0
        assert env.open_hold_token_ids(node="stitch") == []
        assert fresh.flush_restored_complete_groups(ctx=env.ctx) == ()

    @pytest.mark.parametrize("bad_field", ["success_reason", "context_after", "error_context"])
    def test_sweep_retry_after_refused_plugin_metadata_opens_the_next_attempt(self, collector_env: _CollectorEnv, bad_field: str) -> None:
        """A reason or context the audit write refuses leaves the group parked and
        installed, as a plugin exception does, and its attempt consumed: the retry
        sweep opens the NEXT flush attempt (the refused one stays FAILED) and closes
        the group with the plugin's now-recordable reason and context."""
        import json

        from sqlalchemy import select

        env = collector_env
        fresh = env.fresh_executor()
        members, group_id = self._park_complete_group(env, fresh)
        items = [env.blocked_item_for(m, collector_name="stitch") for m in members]
        hold_state_ids = env.state_ids_for(items)
        fresh.restore_from_journal(
            items=items,
            state_ids=hold_state_ids,
            attempt_offsets={m.token_id: 0 for m in members},
            resume_checkpoint_id="ckpt-1",
        )
        transform = fresh.transform
        if bad_field == "success_reason":
            transform.extra_reason_metadata = {"ratio": float("nan")}
        else:
            transform.return_error = bad_field == "error_context"
            transform.context_after = _ScriptedContext({"ratio": float("nan")})

        with pytest.raises(ValueError, match="non-finite"):
            fresh.flush_restored_complete_groups(ctx=env.ctx)
        assert fresh._executor._restored_complete_keys == [("stitch", group_id)]
        assert env.open_hold_token_ids(node="stitch") == sorted(m.token_id for m in members)

        transform.extra_reason_metadata = {}
        transform.return_error = False
        transform.context_after = _ScriptedContext({"attempted": 2})
        outcomes = fresh.flush_restored_complete_groups(ctx=env.ctx)
        assert [(o.group_id, o.held) for o in outcomes] == [(group_id, False)]
        assert env.open_hold_token_ids(node="stitch") == []

        record = env.factory.barrier_restore.get_group_record(run_id=env.run_id, group_id=group_id)
        assert record is not None
        with env.db.connection() as conn:
            flush_states = sorted(
                (row.attempt, row.status, row.success_reason_json, row.context_after_json)
                for row in conn.execute(
                    select(
                        node_states_table.c.state_id,
                        node_states_table.c.attempt,
                        node_states_table.c.status,
                        node_states_table.c.success_reason_json,
                        node_states_table.c.context_after_json,
                    )
                    .where(node_states_table.c.run_id == env.run_id)
                    .where(node_states_table.c.node_id == str(env.node_id))
                    .where(node_states_table.c.token_id == record.opener_token_id)
                )
                if row.state_id not in set(hold_state_ids.values())
            )
        [(refused_attempt, refused_status, refused_reason, refused_context), (retry_attempt, retry_status, retry_reason, retry_context)] = (
            flush_states
        )
        assert (refused_status, refused_reason, refused_context) == ("failed", None, None)
        assert retry_attempt == refused_attempt + 1
        assert retry_status == "completed"
        assert retry_reason is not None and json.loads(retry_reason) == {"action": "collected"}
        assert retry_context is not None and json.loads(retry_context) == {"attempted": 2}

    def test_flush_sweep_refuses_a_parked_group_that_is_no_longer_roster_complete(self, collector_env: _CollectorEnv) -> None:
        # The sweep's guard is for genuinely inconsistent rosters only:
        # nothing between restore and the sweep may legitimately close or
        # reopen a parked group, so a parked key that no longer names an
        # installed, complete group is an invariant violation, not a race.
        env = collector_env
        members, group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        env.factory.execution.begin_node_state(
            token_id=members[1].token_id,
            node_id=str(env.node_id),
            member_token=env.setup.coordination_token.membership,
            step_index=1,
            input_data=members[1].row_data.to_dict(),
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        items = [env.blocked_item_for(m, collector_name="stitch") for m in members]
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items,
            state_ids=env.state_ids_for(items),
            attempt_offsets={m.token_id: 0 for m in members},
            resume_checkpoint_id="ckpt-1",
        )
        del fresh._executor._pending[("stitch", group_id)]  # corrupt: the parked group vanished
        with pytest.raises(OrchestrationInvariantError, match="no longer installed roster-complete"):
            fresh.flush_restored_complete_groups(ctx=env.ctx)

    def test_takeover_reflush_after_crash_mid_flush_uses_a_distinct_attempt(self, collector_env: _CollectorEnv) -> None:
        # C-1 / META-14.1's exact required trace: "crash mid-flush ->
        # takeover -> re-flush green at attempt=1." Constructed by hand (two
        # accept() calls plus a manual begin_node_state for the opener).
        # Integration ratified journal-before-dispatch (plan B7), so the
        # closing arrival IS journaled BLOCKED in production and the
        # crash-mid-flush roster is complete in the journal — that shape is
        # the complete-roster test above (restore + post-restore flush
        # sweep). This test keeps the OTHER half of the trace: the closing
        # member's journal row was lost/never written, restore sees the N-1
        # earlier arrivals only, and a later LIVE arrival for the missing
        # member must re-flush at a DISTINCT attempt, not collide with the
        # orphaned attempt=0 flush-guard state.
        env = collector_env
        members, group_id = env.seed_group(count=3)
        env.executor.accept(members[1], "stitch")
        env.executor.accept(members[2], "stitch")
        record = env.factory.barrier_restore.get_group_record(run_id=env.run_id, group_id=group_id)
        assert record is not None
        env.factory.execution.begin_node_state(
            token_id=record.opener_token_id,
            node_id=str(env.node_id),
            member_token=env.setup.coordination_token.membership,
            step_index=1,
            input_data={"batch_rows": []},
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        items = [env.blocked_item_for(m, collector_name="stitch") for m in (members[1], members[2])]
        state_ids = env.state_ids_for(items)
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=items,
            state_ids=state_ids,
            attempt_offsets={m.token_id: 0 for m in (members[1], members[2])},
            resume_checkpoint_id="ckpt-1",
        )
        outcome = fresh.accept(members[0], "stitch", ctx=env.ctx)
        assert outcome.held is False
        assert fresh.transform.seen_rows == [m.row_data.to_dict() for m in members]  # the re-flush actually ran

        from sqlalchemy import select

        with env.db.connection() as conn:
            attempts = sorted(
                (row.attempt, row.claim_first_attempt)
                for row in conn.execute(
                    select(node_states_table.c.attempt, node_states_table.c.claim_first_attempt)
                    .where(node_states_table.c.run_id == env.run_id)
                    .where(node_states_table.c.node_id == str(env.node_id))
                    .where(node_states_table.c.token_id == record.opener_token_id)
                )
            )
        # Mutant 14: the flush guard's attempt left at the literal 0 would
        # either collide (IntegrityError, test never reaches here) or,
        # if silently overwritten, leave only ONE row. Two DISTINCT
        # attempts (the orphaned 0, and the real re-flush's 1) proves both
        # that no collision occurred AND that attempt genuinely advanced.
        # The re-flush is the first attempt of a later claim.
        assert attempts == [(0, 0), (1, 1)]
        # Mutant 15 (I-5): the re-flushed members' duration_ms must not be a
        # boot-relative garbage number from a 0.0-seeded arrival_time —
        # restore-time monotonic keeps it small and truthful (post-restore
        # residence, not total hold time).
        with env.db.connection() as conn:
            durations = [
                row.duration_ms
                for row in conn.execute(
                    select(node_states_table.c.duration_ms)
                    .where(node_states_table.c.run_id == env.run_id)
                    .where(node_states_table.c.node_id == str(env.node_id))
                    .where(node_states_table.c.token_id.in_([members[1].token_id, members[2].token_id]))
                    .where(node_states_table.c.status == "completed")
                )
            ]
        assert durations and all(0 <= d < 60_000 for d in durations)  # sane, not boot-relative

    def test_restore_of_an_already_closed_group_settled_redelivery_skips_without_a_second_flush_call(
        self, collector_env: _CollectorEnv
    ) -> None:
        # META-20b takeover flavor (the AMENDMENT's required test): settling
        # done by env.executor, restore+redelivery by a SECOND executor
        # instance against the SAME Landscape — the property that
        # distinguishes "reconstructed from durable state" from "happened
        # to still be in memory". Also C-1's second required trace: "crash
        # post-flush -> takeover -> NO second plugin call."
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        outcome = env.executor.accept(members[1], "stitch")
        assert outcome.held is False
        assert env.transform.call_count == 1

        fresh = env.fresh_executor()
        fresh.restore_from_journal(items=[], state_ids={}, attempt_offsets={}, resume_checkpoint_id="ckpt-1")
        # Restore did NOT re-open the group — the reconstruction populated
        # _completed_keys, not a resurrected pending entry.
        assert fresh._executor._pending == {}

        redelivered = fresh.accept(members[0], "stitch", ctx=env.ctx)
        assert redelivered.held is True  # the skip shape, not merely "no crash"
        assert fresh.transform.call_count == 0  # NO second plugin call, on the FRESH instance

    def test_restore_of_an_already_closed_group_distinct_token_redelivery_still_raises(self, collector_env: _CollectorEnv) -> None:
        # The counter-case the skip test above sits beside (mutant guard):
        # a token that was NOT among the settled members must still raise
        # after restore — proves the reconstruction returns the REAL
        # settled set, not an accept-everything shortcut.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        env.executor.accept(members[1], "stitch")
        # A DISTINCT token for the same settled member (same EXPAND frame,
        # fresh token_id) — must still raise, unlike a SAME-token
        # redelivery, which the sibling test above proves is a skip.
        distinct = env.reissue_with_new_token_id(members[0])

        fresh = env.fresh_executor()
        fresh.restore_from_journal(items=[], state_ids={}, attempt_offsets={}, resume_checkpoint_id="ckpt-1")
        with pytest.raises(AuditIntegrityError, match="not among the members"):
            fresh.accept(distinct, "stitch", ctx=env.ctx)

    def test_restore_drops_post_closure_residual_items_without_raising(self, collector_env: _CollectorEnv) -> None:
        # The step-order fix a reviewer must be able to see directly: a
        # BLOCKED-looking journal row for a member of an ALREADY-completed
        # group has no entry in state_ids/attempt_offsets (its hold is
        # COMPLETED, not OPEN — the caller derives those mappings from OPEN
        # holds only). Validating coverage BEFORE partitioning completed
        # groups would reject this as journal corruption on a perfectly
        # healthy tree; partitioning FIRST drops it silently instead.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        env.executor.accept(members[0], "stitch")
        env.executor.accept(members[1], "stitch")
        stale_item = env.blocked_item_for(members[0], collector_name="stitch")  # residual, COMPLETED not OPEN

        fresh = env.fresh_executor()
        fresh.restore_from_journal(items=[stale_item], state_ids={}, attempt_offsets={}, resume_checkpoint_id="ckpt-1")
        assert fresh._executor._pending == {}
        assert fresh._executor._completed_keys

    @staticmethod
    def _complete_member_at(env: _CollectorEnv, member: TokenInfo, node_id: str, *, step_index: int = 1) -> None:
        """A REAL completed node_state for a group member at ``node_id`` —
        the durable write resolve_group_collector_node's join reads.
        ``step_index=0`` when the member ALSO holds at the collector (the
        env's step_resolver pins the collector hold at step 1, and
        node_states are unique on (token, step, attempt))."""
        state = env.factory.execution.begin_node_state(
            token_id=member.token_id,
            node_id=node_id,
            member_token=env.setup.coordination_token.membership,
            step_index=step_index,
            input_data=member.row_data.to_dict(),
            attempt=FIRST_NODE_ATTEMPT,
            resume_checkpoint_id=None,
        )
        env.factory.execution.complete_node_state(
            state.state_id,
            NodeStateStatus.COMPLETED,
            output_data={},
            duration_ms=1.0,
            member_token=env.setup.coordination_token.membership,
        )

    def test_restore_treats_intermediate_node_completion_as_no_collector_evidence(self, collector_env: _CollectorEnv) -> None:
        # META-35 (elspeth-421d9004bb): a member that completed an ORDINARY
        # node between opener and collector — the realistic
        # opener → transform → collector shape — is any-node evidence, not
        # collector evidence. The crashed run must RESUME; the pre-fix
        # cross-check refused it with a "disagree" AuditIntegrityError.
        env = collector_env
        members, _group_id = env.seed_group(count=2)
        transform_node_id = register_test_node(env.factory.data_flow, env.run_id, "mid-transform")
        self._complete_member_at(env, members[0], transform_node_id, step_index=0)
        env.executor.accept(members[0], "stitch")

        item = env.blocked_item_for(members[0], collector_name="stitch")
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=[item], state_ids=state_ids, attempt_offsets={members[0].token_id: 0}, resume_checkpoint_id="ckpt-1"
        )
        assert fresh.buffered_member_count() == 1

    def test_restore_cross_checks_durable_vs_config_collector_node_and_raises_on_divergence(self, collector_env: _CollectorEnv) -> None:
        # META-22, scoped by META-35: an item declares collector_name=
        # "stitch" (config node = env.node_id) for a group that durably
        # completed at a DIFFERENT CONFIGURED COLLECTOR node — durable and
        # config derivations of "the collector node for this group"
        # disagree. Must fail loudly rather than silently trusting either
        # side (misclassifying a residual, or routing a live arrival into
        # the wrong collector's roster rebuild).
        env = collector_env
        members, group_id = env.seed_group(count=2)
        other_collector_node_id = register_test_node(env.factory.data_flow, env.run_id, "other-stitch")
        member_a_frame = members[0].lineage_path[-1]
        assert member_a_frame.group_id == group_id
        self._complete_member_at(env, members[0], other_collector_node_id)

        item = env.blocked_item_for(members[1], collector_name="stitch")
        state_ids = env.state_ids_for([item])
        fresh = env.fresh_executor(second_collector_node_id=NodeID(other_collector_node_id))
        with pytest.raises(AuditIntegrityError, match="disagree"):
            fresh.restore_from_journal(
                items=[item], state_ids=state_ids, attempt_offsets={members[1].token_id: 0}, resume_checkpoint_id="ckpt-1"
            )


class TestCollectorInCollectorArrivalMeta38:
    """META-38 amendment 1: a collector-in-collector release arriving at the
    OUTER collector is keyed on the OUTER group — the first frame inward-out
    that is not a verified release group — never on its own release-group
    frame ``[-1]``. Under ``[-1]`` the executor opened the release group
    (member_count 1, roster = the release token itself) and silently closed
    it; the outer roster never filled."""

    def test_inner_release_fills_and_closes_the_outer_roster(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        # One outer page; its inner scope closes at an inner collector and
        # releases ONE token back into the outer group's membership.
        outer_members, outer_group_id = env.seed_group(count=1)
        page = outer_members[0]
        inner_children, inner_group_id = env.factory.data_flow.expand_token(
            member_token=env.setup.coordination_token.membership,
            parent_ref=TokenRef(token_id=page.token_id, run_id=env.run_id),
            row_id=page.row_id,
            child_payloads=[{"s": 0}, {"s": 1}],
            output_contract=env.contract,
        )
        committed = env.factory.data_flow.collect_tokens(
            coordination_token=env.setup.coordination_token,
            member_refs=[TokenRef(token_id=c.token_id, run_id=env.run_id) for c in inner_children],
            group_id=inner_group_id,
            collector_node_id="collector-inner",
            output_payloads=[{"item": "assembled"}],
            output_contracts=[env.contract],
        )
        [release] = committed.children
        lineage = env.factory.data_flow.load_lineage_paths(env.run_id, [release.token_id])[release.token_id]
        assert [f.group_id for f in lineage] == [outer_group_id, committed.release_group_id]
        assert lineage[0].member_key == page.lineage_path[-1].member_key
        release_token = TokenInfo(row_id=page.row_id, token_id=release.token_id, row_data=page.row_data, lineage_path=lineage)

        outcome = env.executor.accept(release_token, "stitch")

        assert outcome.held is False
        assert outcome.group_id == outer_group_id
        assert outcome.released_tokens and outcome.consumed_tokens == (release_token,)
        assert env.executor.buffered_member_count() == 0


class TestSurvivorHoldCarriesCauseAndDispositionMeta40:
    """META-40 (spec §6.3): a survivor of a FAILING group keeps the group's
    CAUSE structurally on its own hold node_state, beside its settlement
    disposition ``scope_group_failed`` — the closed vocabulary the settle
    seam also writes on its terminal — not only in the message text."""

    def test_require_all_loss_failure_writes_cause_and_disposition_on_every_survivor(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        members, group_id = env.seed_group(count=3)
        env.executor.accept(members[0], "stitch")
        env.executor.accept(members[1], "stitch")
        lost_key = members[2].lineage_path[-1].member_key
        outcome = env.executor.notify_member_lost("stitch", group_id, lost_key, "quarantined")

        assert outcome is not None and outcome.failure_reason == "collector_missing_members"
        for survivor in members[:2]:
            error = env.node_state_error_for_token(node="stitch", token_id=survivor.token_id)
            assert error["type"] == "CollectorGroupFailure"
            assert error["context"] == {
                "group_id": group_id,
                "failure_reason": "collector_missing_members",
                "lost_members": [lost_key],
                "member_disposition": GroupSettlementReason.SCOPE_GROUP_FAILED.value,
            }


class TestCollectorInCollectorReleaseRestoresUnderTheOuterGroupMeta38:
    """META-38 site 10 (journal restore, the reviewer's revert probe): a
    collector-in-collector release BLOCKED at the OUTER collector when the
    process dies must restore under the OUTER group — its own release-group
    frame is innermost on the journal row's lineage — so the outer roster
    fills and closes on the fresh process. Keyed on ``[-1]`` the restorer
    parked it under the release group: a silent post-crash wedge."""

    def test_release_blocked_at_the_outer_collector_restores_under_the_outer_group(self, collector_env: _CollectorEnv) -> None:
        env = collector_env
        outer_members, outer_group_id = env.seed_group(count=2)
        page_a, page_b = outer_members
        # Page B's inner scope closes at an inner collector and releases ONE
        # token back into the outer group's membership (page B's member key).
        inner_children, inner_group_id = env.factory.data_flow.expand_token(
            member_token=env.setup.coordination_token.membership,
            parent_ref=TokenRef(token_id=page_b.token_id, run_id=env.run_id),
            row_id=page_b.row_id,
            child_payloads=[{"s": 0}],
            output_contract=env.contract,
        )
        committed = env.factory.data_flow.collect_tokens(
            coordination_token=env.setup.coordination_token,
            member_refs=[TokenRef(token_id=inner_children[0].token_id, run_id=env.run_id)],
            group_id=inner_group_id,
            collector_node_id="collector-inner",
            output_payloads=[{"item": "assembled"}],
            output_contracts=[env.contract],
        )
        [release] = committed.children
        lineage = env.factory.data_flow.load_lineage_paths(env.run_id, [release.token_id])[release.token_id]
        release_token = TokenInfo(row_id=page_b.row_id, token_id=release.token_id, row_data=page_b.row_data, lineage_path=lineage)
        assert lineage[-1].group_id == committed.release_group_id  # the release frame IS innermost

        # Live arrival before the crash: held (roster 2, one arrived), OPEN hold journaled.
        assert env.executor.accept(release_token, "stitch").held is True
        item = env.blocked_item_for(release_token, collector_name="stitch", group_id=outer_group_id)
        state_ids = env.state_ids_for([item])
        assert state_ids, "the live accept must have left an OPEN hold to restore"

        fresh = env.fresh_executor()
        fresh.restore_from_journal(
            items=[item], state_ids=state_ids, attempt_offsets={release_token.token_id: 0}, resume_checkpoint_id="ckpt-1"
        )

        pending_keys = list(fresh._executor._pending)  # test-only peek at the rebuilt roster
        assert pending_keys == [("stitch", outer_group_id)], pending_keys
        assert ("stitch", committed.release_group_id) not in pending_keys
        assert set(fresh._executor._pending[("stitch", outer_group_id)].arrived) == {lineage[0].member_key}

        # The outer roster then fills and closes on the fresh process.
        outcome = fresh.accept(page_a, "stitch", ctx=env.ctx)
        assert outcome.held is False
        assert outcome.group_id == outer_group_id
        assert {t.token_id for t in outcome.consumed_tokens} == {page_a.token_id, release_token.token_id}
