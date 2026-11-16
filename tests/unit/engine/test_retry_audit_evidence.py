"""The executor persists nominal retry evidence for each attempt."""

import pytest

from elspeth.contracts.errors import BucketRegionRetryableError
from elspeth.engine.executors import TransformExecutor
from tests.fixtures.executors import _make_factory, _make_span_factory, _make_token, _make_transform
from tests.fixtures.factories import make_context
from tests.unit.engine.conftest import make_test_step_resolver


@pytest.mark.parametrize("inherited", [False, True])
def test_executor_persists_leader_and_follower_flight(inherited):
    factory = _make_factory()
    transform = _make_transform()
    transform.process.side_effect = BucketRegionRetryableError(code="Throttling", flight_id="leader-attempt-0", inherited=inherited)
    executor = TransformExecutor(factory.execution, _make_span_factory(), make_test_step_resolver(), data_flow=factory.data_flow)
    with pytest.raises(BucketRegionRetryableError):
        executor.execute_transform(transform, _make_token(), make_context(), attempt=0)
    completions = factory.execution.complete_node_state.call_args_list
    assert len(completions) == 1
    evidence = completions[0].kwargs["error"]
    assert evidence.context == {"flight_id": "leader-attempt-0", "inherited": inherited}
    assert evidence.phase is None
