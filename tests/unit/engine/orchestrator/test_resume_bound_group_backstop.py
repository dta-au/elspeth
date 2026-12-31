# tests/unit/engine/orchestrator/test_resume_bound_group_backstop.py
"""elspeth-76e936568e — the resume arm of the end-of-run bound-group backstop
is load-bearing.

``ResumeCoordinator._finalize_successful_resume`` calls
``assert_bound_groups_settled_from_audit`` BEFORE it derives the terminal
status, so a resumed run whose bound member never settled takes the resume
failure ceremony instead of converging. The fresh-run arm is pinned end to
end in ``tests/integration/pipeline/test_unsettled_group_end_of_run_backstop``;
the resume arm was not: deleting the call survived 22 tests (verification
seat, 2026-09-05), because every resume test either stubs a graph with no
bound groups or patches the derivation and never looks at the backstop.

These two pins are the deleting-the-call oracle. The control records the
backstop being called with the coordinator's own db, the run id and the
supplied graph, and that it ran before the terminal status was derived. The
refusal drives the same resume with the backstop raising, and asserts the
verdict propagates, the terminal status is never derived, and the run is
finalized FAILED by the resume failure ceremony. Delete the call and the
control sees no backstop call while the refusal converges COMPLETED.

Harness: the empty-journal early-completion resume from
``test_resume_failure`` — no unprocessed rows, no BLOCKED barrier work — so
``resume()`` reaches ``_finalize_successful_resume`` without a processing
pass. The owned graph carries an empty binding registry for the ENTRY guard
(which is real); the backstop itself is patched at its import site in
``resume.py`` because its semantics are pinned in ``test_run_status`` and
``tests/unit/core/checkpoint``; this file pins only the wiring.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from elspeth.contracts import Checkpoint, NodeID, NodeType, ResumePoint, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.orchestrator.core import Orchestrator
from elspeth.engine.orchestrator.run_state import ResumeState
from elspeth.engine.orchestrator.run_status import (
    assert_bound_groups_settled_from_audit,
    derive_resume_terminal_status_from_audit,
)
from elspeth.engine.orchestrator.types import ExecutionCounters, PipelineConfig
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.plugins import CollectSink, ListSource
from tests.fixtures.stores import MockPayloadStore
from tests.unit.engine.orchestrator.test_resume_failure import (
    _admit_resume_point,
    _insert_failed_run,
    _make_heartbeat_safe_token,
    _make_orchestrator,
)

_BACKSTOP = "elspeth.engine.orchestrator.resume.assert_bound_groups_settled_from_audit"
_DERIVE = "elspeth.engine.orchestrator.resume.derive_resume_terminal_status_from_audit"


class _EarlyCompletionResume:
    """One early-completion resume, ready to drive, with its collaborators exposed."""

    def __init__(self, run_id: str) -> None:
        self.db = make_landscape_db()
        self.orch: Orchestrator = _make_orchestrator(self.db)
        self.run_id = run_id
        _insert_failed_run(self.db, run_id)
        self.factory = MagicMock(spec=RecorderFactory)
        self.factory.scheduler.count_active_work.return_value = 0
        # Every token is accounted for: the resume coverage check finds nothing uncovered.
        self.factory.scheduler.leases.verify_resume_coverage.return_value = None
        self.factory.barrier_restore.pending_empty_expansion_groups.return_value = ()
        self.factory.barrier_restore.collector_groups_awaiting_verdict.return_value = ()
        self.factory.scheduler.list_unadopted_group_losses.return_value = []
        self.factory.data_flow.sweep_deferred_invariants_or_crash = MagicMock(spec=object)
        self.factory.run_lifecycle.finalize_run = MagicMock(spec=object)
        self.token = _make_heartbeat_safe_token(run_id, self.factory)
        checkpoint = Checkpoint(
            checkpoint_id=f"cp-{run_id}",
            run_id=run_id,
            sequence_number=1,
            created_at=datetime.now(UTC),
            upstream_topology_hash="a" * 64,
            format_version=Checkpoint.CURRENT_FORMAT_VERSION,
        )
        self.resume_point = ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number)
        self.resume_state = ResumeState(
            factory=self.factory,
            run_id=run_id,
            source_names_by_source={NodeID("source"): "source"},
            source_lifecycle_by_source={NodeID("source"): "exhausted"},
            has_restored_barrier_work=False,
            coordination_token=self.token,
        )
        self.config = PipelineConfig(
            sources={"source": as_source(ListSource([], on_success="output"))},
            transforms=[],
            sinks={"output": as_sink(CollectSink("output"))},
        )
        self.graph = ExecutionGraph()
        self.graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="list_source", config={"source_name": "source"})

    def drive(self, *, backstop: Any, derive: Any, **guards: Any) -> Any:
        with (
            _admit_resume_point(self.orch, self.resume_point),
            patch.object(self.orch._resume_coordinator, "reconstruct_resume_state", return_value=self.resume_state),
            patch.object(self.orch._resume_coordinator, "process_resumed_rows", side_effect=AssertionError("early exit expected")),
            patch(_BACKSTOP, new=backstop),
            patch(_DERIVE, new=derive),
            patch.object(self.orch._ceremony, "emit_telemetry"),
            patch.object(self.orch._checkpoints, "delete_checkpoints"),
        ):
            return self.orch.resume(self.resume_point, self.config, self.graph, payload_store=MockPayloadStore(), **guards)


def test_resume_finalize_asks_the_backstop_before_deriving_the_terminal_status() -> None:
    """Control and ordering pin: the backstop is called with the coordinator's
    db, the run id and the supplied graph, and it runs BEFORE derivation."""
    harness = _EarlyCompletionResume("run-backstop-order")
    harness.factory.run_status_projection.count_rows_discarded_by_source.return_value = 0
    harness.factory.run_status_projection.sources_cut_short.return_value = ()
    order: list[str] = []

    def backstop(db: Any, run_id: str, graph: Any) -> None:
        assert db is harness.orch._resume_coordinator._db
        assert run_id == harness.run_id
        assert graph is harness.graph
        order.append("backstop")

    def derive(factory: Any, run_id: str) -> tuple[RunStatus, ExecutionCounters]:
        assert factory is harness.factory
        order.append("derive")
        return RunStatus.COMPLETED, ExecutionCounters(rows_processed=3, rows_succeeded=3)

    result = harness.drive(backstop=backstop, derive=derive)

    assert order == ["backstop", "derive"], order  # deleting the call: ["derive"]
    assert result.status == RunStatus.COMPLETED
    harness.factory.run_lifecycle.finalize_run.assert_called_once_with(RunStatus.COMPLETED, coordination_token=harness.token)


def test_resume_finalize_refuses_an_unsettled_bound_group_and_finalizes_failed() -> None:
    harness = _EarlyCompletionResume("run-backstop-refuse")
    verdict = "Run 'run-backstop-refuse' reached end of run with bound-group members that never settled (elspeth-76e936568e)"
    # Specced against the real callables so the stand-ins refuse a call that
    # the real signatures would (mock-discipline gate, elspeth-bc97e06221 B6).
    backstop = MagicMock(spec=assert_bound_groups_settled_from_audit, side_effect=OrchestrationInvariantError(verdict))
    derive = MagicMock(
        spec=derive_resume_terminal_status_from_audit,
        return_value=(RunStatus.COMPLETED, ExecutionCounters(rows_processed=3, rows_succeeded=3)),
    )

    with pytest.raises(OrchestrationInvariantError, match="never settled"):
        harness.drive(backstop=backstop, derive=derive)

    backstop.assert_called_once()
    derive.assert_not_called()  # the verdict pre-empts the terminal-status derivation
    statuses = [call.args[0] for call in harness.factory.run_lifecycle.finalize_run.call_args_list]
    assert statuses == [RunStatus.FAILED], statuses  # the resume failure ceremony, never COMPLETED


def test_a_resume_that_cannot_read_its_discarded_rows_is_not_recorded_as_completed() -> None:
    harness = _EarlyCompletionResume("run-discards-unreadable")
    projection = harness.factory.run_status_projection
    projection.count_rows_discarded_by_source.side_effect = AuditIntegrityError("audit database cannot be read")
    derive = MagicMock(
        spec=derive_resume_terminal_status_from_audit,
        return_value=(RunStatus.COMPLETED, ExecutionCounters(rows_processed=3, rows_succeeded=3)),
    )

    with pytest.raises(AuditIntegrityError, match="cannot be read"):
        harness.drive(backstop=MagicMock(spec=assert_bound_groups_settled_from_audit), derive=derive)

    statuses = [call.args[0] for call in harness.factory.run_lifecycle.finalize_run.call_args_list]
    assert statuses == [RunStatus.FAILED], statuses


def test_resume_final_heartbeat_failure_survives_release_and_flush() -> None:
    harness = _EarlyCompletionResume("run-final-heartbeat")
    failure = AuditIntegrityError("final resume heartbeat corruption")
    harness.factory.run_coordination.worker_heartbeat.side_effect = failure
    backstop = MagicMock(spec=assert_bound_groups_settled_from_audit)
    derive = MagicMock(
        spec=derive_resume_terminal_status_from_audit,
        return_value=(RunStatus.COMPLETED, ExecutionCounters(rows_processed=3, rows_succeeded=3)),
    )
    with (
        patch.object(harness.orch._ceremony, "emit_run_summary") as summary,
        patch.object(harness.orch._ceremony, "safe_flush_telemetry") as flush,
        pytest.raises(AuditIntegrityError) as raised,
    ):
        harness.drive(backstop=backstop, derive=derive)
    assert raised.value is failure
    harness.factory.run_coordination.release_seat.assert_called()
    flush.assert_called_once()
    assert all(call.kwargs["status"].value != "completed" for call in summary.call_args_list)
