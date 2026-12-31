"""The executor persists nominal retry evidence for each attempt."""

from collections.abc import Mapping

import pytest

from elspeth.contracts.audit import FIRST_NODE_ATTEMPT
from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.errors import PluginRetryableError
from elspeth.engine.executors import TransformExecutor
from tests.fixtures.executors import _make_factory, _make_span_factory, _make_token, _make_transform
from tests.fixtures.factories import make_context
from tests.unit.engine.conftest import make_test_step_resolver


class _RetryWithEvidence(PluginRetryableError, AuditEvidenceBase):
    """A plugin retry signal carrying nominal evidence; the engine knows no plugin type."""

    def __init__(self, *, flight_id: str, inherited: bool) -> None:
        super().__init__("transient provider failure", retryable=True)
        self.flight_id = flight_id
        self.inherited = inherited

    def to_audit_dict(self) -> Mapping[str, str | bool]:
        return {"flight_id": self.flight_id, "inherited": self.inherited}


@pytest.mark.parametrize("inherited", [False, True])
def test_executor_persists_leader_and_follower_flight(inherited):
    factory = _make_factory()
    transform = _make_transform()
    transform.process.side_effect = _RetryWithEvidence(flight_id="leader-attempt-0", inherited=inherited)
    executor = TransformExecutor(
        factory.execution,
        _make_span_factory(),
        make_test_step_resolver(),
        data_flow=factory.data_flow,
        check_coordination_latch=None,
        stop_cause=None,
    )
    with pytest.raises(_RetryWithEvidence):
        executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)
    completions = factory.execution.complete_node_state.call_args_list
    assert len(completions) == 1
    evidence = completions[0].kwargs["error"]
    assert evidence.context == {"flight_id": "leader-attempt-0", "inherited": inherited}
    assert evidence.phase is None
