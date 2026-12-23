# tests/unit/engine/orchestrator/test_checkpoint_leader_fence_guard.py
"""CheckpointCoordinator carries no leader token of its own (ADR-048 §3).

Every checkpoint create/delete the coordinator performs takes the leader
``CoordinationToken`` as a PARAMETER of that call and forwards exactly that
object to ``CheckpointManager`` — never a token bound earlier, never one
re-read mid-run. The run a checkpoint belongs to is ``coordination_token.run_id``
(ADR-048 §2), so the draft the coordinator builds is addressed to the token's
run; the manager refuses any other pairing before its first database effect
(pinned in ``tests/unit/core/checkpoint/test_manager.py``).

Ordering pins kept from the former bind-once guard (elspeth-fab455790d):
- disabled/unconfigured checkpointing still short-circuits before any manager
  call (a no-checkpoint run never touches the fence);
- delete has no enabled gate by design — only the manager-None arm skips.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from elspeth.contracts import NodeType
from elspeth.contracts.barrier_scalars import BarrierScalars
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.identity import TokenInfo
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator
from elspeth.core.dag import ExecutionGraph
from elspeth.engine.orchestrator import checkpointing
from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
from elspeth.engine.orchestrator.ports import BarrierScalarsSource

RUN_ID = "run-fenced"


def _token(run_id: str = RUN_ID) -> CoordinationToken:
    return CoordinationToken(run_id=run_id, worker_id="leader-a", leader_epoch=1)


def _make_coordinator(
    *,
    manager: Mock | None = ...,  # type: ignore[assignment]
    enabled: bool = True,
    frequency: int = 1,
) -> tuple[CheckpointCoordinator, Mock | None]:
    resolved_manager: Mock | None = Mock(spec=CheckpointManager) if manager is ... else manager
    config = Mock(spec=RuntimeCheckpointConfig)
    config.enabled = enabled
    config.frequency = frequency
    coordinator = CheckpointCoordinator(checkpoint_manager=resolved_manager, checkpoint_config=config)
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="test", config={})
    coordinator.set_active_graph(graph)
    return coordinator, resolved_manager


def _loop_ctx() -> SimpleNamespace:
    processor = SimpleNamespace(get_barrier_scalars=lambda: BarrierScalars(aggregation={}, coalesce={}))
    return SimpleNamespace(processor=processor)


def _fire(coordinator: CheckpointCoordinator, path: str, token: CoordinationToken) -> None:
    if path == "run_start":
        coordinator.checkpoint_run_start(coordination_token=token)
    elif path == "maybe":
        coordinator.maybe_checkpoint(coordination_token=token, barrier_scalars_source=None)
    elif path == "interrupted":
        coordinator.checkpoint_interrupted_progress(_loop_ctx(), coordination_token=token)  # type: ignore[arg-type]
    elif path == "after_sink":
        factory = coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor, coordination_token=token)
        # Specced against the exact type the callback declares. The callback
        # deletes the argument unread, so an unspecced Mock would pass while
        # admitting any object at all — the whole-tree mock-discipline gate
        # refuses that, and it is right to: the spec is what keeps this call
        # site honest if the signature ever gains a real use for the token.
        factory("sink-0")(Mock(spec_set=TokenInfo))
    else:
        raise AssertionError(f"unknown path {path!r}")


CREATE_PATHS = ["run_start", "maybe", "interrupted", "after_sink"]


class TestCreatePathsForwardTheParameterToken:
    @pytest.mark.parametrize("path", CREATE_PATHS)
    def test_the_exact_token_reaches_the_manager_with_a_draft_for_its_run(self, path: str) -> None:
        coordinator, manager = _make_coordinator()
        assert manager is not None
        token = _token()
        _fire(coordinator, path, token)
        assert manager.create_checkpoint.call_count == 1
        assert manager.create_checkpoint.call_args.kwargs["coordination_token"] is token
        assert manager.create_checkpoint.call_args.kwargs["draft"].run_id == token.run_id

    @pytest.mark.parametrize("path", CREATE_PATHS)
    def test_the_token_is_a_required_keyword(self, path: str) -> None:
        """No default, no bound fallback: a caller without the seat cannot write."""
        coordinator, manager = _make_coordinator()
        assert manager is not None
        with pytest.raises(TypeError, match="coordination_token"):
            if path == "run_start":
                coordinator.checkpoint_run_start()  # type: ignore[call-arg]
            elif path == "maybe":
                coordinator.maybe_checkpoint(barrier_scalars_source=None)  # type: ignore[call-arg]
            elif path == "interrupted":
                coordinator.checkpoint_interrupted_progress(_loop_ctx())  # type: ignore[arg-type,call-arg]
            else:
                coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor)  # type: ignore[call-arg]
        manager.create_checkpoint.assert_not_called()

    @pytest.mark.parametrize("path", CREATE_PATHS)
    def test_disabled_checkpointing_short_circuits(self, path: str) -> None:
        """The gate runs first: a no-checkpoint run never reaches the manager or the fence."""
        coordinator, manager = _make_coordinator(enabled=False)
        assert manager is not None
        _fire(coordinator, path, _token())  # must not raise
        manager.create_checkpoint.assert_not_called()

    @pytest.mark.parametrize("path", CREATE_PATHS)
    def test_unconfigured_manager_short_circuits(self, path: str) -> None:
        coordinator, _manager = _make_coordinator(manager=None)
        _fire(coordinator, path, _token())  # must not raise

    def test_every_n_skip_still_forwards_nothing_and_writes_nothing(self) -> None:
        coordinator, manager = _make_coordinator(frequency=1000)
        assert manager is not None
        coordinator.maybe_checkpoint(coordination_token=_token(), barrier_scalars_source=None)
        manager.create_checkpoint.assert_not_called()

    def test_after_sink_reads_barrier_state_only_on_due_tokens(self) -> None:
        coordinator, manager = _make_coordinator(frequency=2)
        assert manager is not None
        source = Mock(spec_set=BarrierScalarsSource)
        source.get_barrier_scalars.return_value = BarrierScalars(aggregation={}, coalesce={})
        after_sink = coordinator.make_checkpoint_after_sink_factory(source, coordination_token=_token())("sink")
        token = Mock(spec_set=TokenInfo)
        after_sink(token)
        source.get_barrier_scalars.assert_not_called()
        after_sink(token)
        source.get_barrier_scalars.assert_called_once_with()
        manager.create_checkpoint.assert_called_once()


class TestOneCheckpointForEachOutputWrite:
    """``SinkFlushCoordinator`` asks the factory for a callback once per output write."""

    @staticmethod
    def _numbers_after(frequency: int, writes: list[int]) -> list[list[int]]:
        """The numbers of the checkpoints that each of these writes made."""
        coordinator, manager = _make_coordinator(frequency=frequency)
        assert manager is not None
        factory = coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor, coordination_token=_token())
        made: list[list[int]] = []
        for rows in writes:
            manager.create_checkpoint.reset_mock()
            after_sink = factory("sink")
            for _ in range(rows):
                after_sink(Mock(spec_set=TokenInfo))
            after_sink.flush()
            made.append([call.kwargs["draft"].sequence_number for call in manager.create_checkpoint.call_args_list])
        return made

    @pytest.mark.parametrize("frequency", [0, 1])
    def test_the_first_row_of_every_write_makes_the_only_one(self, frequency: int) -> None:
        assert self._numbers_after(frequency, [5, 1, 3]) == [[1], [6], [7]]

    def test_every_n_makes_one_when_a_multiple_is_crossed_inside_the_write(self) -> None:
        # Rows 1-2, 3-4, 5-11, 12, 13-14: multiples of 3 are 3; 6 and 9; 12; none.
        assert self._numbers_after(3, [2, 2, 7, 1, 2]) == [[], [3], [6], [12], []]

    def test_the_shutdown_checkpoint_goes_on_from_the_counted_rows(self) -> None:
        coordinator, manager = _make_coordinator()
        assert manager is not None
        after_sink = coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor, coordination_token=_token())("sink")
        for _ in range(4):
            after_sink(Mock(spec_set=TokenInfo))
        _fire(coordinator, "interrupted", _token())
        assert [call.kwargs["draft"].sequence_number for call in manager.create_checkpoint.call_args_list] == [1, 5]

    def test_fifty_writes_store_the_topology_hash_that_was_computed_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        computed: list[str] = []
        compute = CheckpointCompatibilityValidator.compute_full_topology_hash

        def counting(self: CheckpointCompatibilityValidator, graph: ExecutionGraph) -> str:
            computed.append(compute(self, graph))
            return computed[-1]

        monkeypatch.setattr(CheckpointCompatibilityValidator, "compute_full_topology_hash", counting)
        coordinator, manager = _make_coordinator()
        assert manager is not None
        factory = coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor, coordination_token=_token())
        for _ in range(50):
            factory("sink")(Mock(spec_set=TokenInfo))
        stored = [call.kwargs["draft"].upstream_topology_hash for call in manager.create_checkpoint.call_args_list]
        assert len(computed) == 1
        assert stored == computed * 50

    def test_a_checkpoint_that_failed_is_not_taken_for_made(self) -> None:
        coordinator, manager = _make_coordinator()
        assert manager is not None
        manager.create_checkpoint.side_effect = [RuntimeError("store"), None]
        after_sink = coordinator.make_checkpoint_after_sink_factory(_loop_ctx().processor, coordination_token=_token())("sink")
        with pytest.raises(RuntimeError, match="store"):
            after_sink(Mock(spec_set=TokenInfo))
        after_sink(Mock(spec_set=TokenInfo))
        assert manager.create_checkpoint.call_count == 2


class TestDeleteForwardsTheParameterToken:
    def test_the_exact_token_reaches_the_manager(self) -> None:
        coordinator, manager = _make_coordinator()
        assert manager is not None
        token = _token()
        coordinator.delete_checkpoints(coordination_token=token)
        assert manager.delete_checkpoints.call_count == 1
        assert manager.delete_checkpoints.call_args.kwargs == {"coordination_token": token}

    def test_the_token_is_a_required_keyword(self) -> None:
        coordinator, manager = _make_coordinator()
        assert manager is not None
        with pytest.raises(TypeError, match="coordination_token"):
            coordinator.delete_checkpoints()  # type: ignore[call-arg]
        manager.delete_checkpoints.assert_not_called()

    def test_manager_none_returns_silently(self) -> None:
        """delete has no _checkpoint_gate by design; the manager-None arm stays."""
        coordinator, _manager = _make_coordinator(manager=None)
        coordinator.delete_checkpoints(coordination_token=_token())  # must not raise


def test_coordinator_holds_no_token_of_its_own() -> None:
    """ADR-048 §3 structural pin: the coordinator never stores or rebinds a token.

    The former ``bind_coordination`` seam kept a token on the instance and
    every write read it back, so a token bound for one run or epoch could
    fence a later write. Parsed from source (not ``hasattr``): no method
    binds a token, and no attribute holding one is assigned anywhere.
    """
    tree = ast.parse(Path(checkpointing.__file__).read_text(encoding="utf-8"))
    method_names = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
    assert "bind_coordination" not in method_names
    assert "_require_fence" not in method_names
    stored_attributes = {
        target.attr
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self"
    }
    assert not {name for name in stored_attributes if "token" in name}, stored_attributes
