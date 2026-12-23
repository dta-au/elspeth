"""The output stand-ins that tests hand to the engine have what the engine may ask of an output."""

from __future__ import annotations

from collections.abc import Callable
from typing import get_protocol_members

import pytest
from tests.fixtures.base_classes import _TestSinkBase
from tests.fixtures.plugins import CollectSink, DivertingSink, FailingSink
from tests.fixtures.sink_effects import (
    DuplicateObservableSink,
    DuplicateObservableTarget,
    PartitioningObservableSink,
    ReaffirmingObservableSink,
)

from elspeth.contracts import RowDiversion, SinkProtocol
from elspeth.contracts.errors import FrameworkBugError

_STAND_INS: dict[str, Callable[[], _TestSinkBase]] = {
    "collect": CollectSink,
    "failing": FailingSink,
    "diverting": DivertingSink,
    "duplicate": lambda: DuplicateObservableSink(DuplicateObservableTarget()),
    "reaffirming": lambda: ReaffirmingObservableSink(DuplicateObservableTarget()),
    "partitioning": lambda: PartitioningObservableSink(DuplicateObservableTarget(), name="partitioning"),
}

# What the plugin catalogue and the web read from a registered output class; the engine reads none of it.
_CATALOGUE_MEMBERS = {
    "audit_characteristics",
    "capability_tags",
    "discovery_secret_requirements",
    "example_use",
    "get_agent_assistance",
    "get_post_call_hints",
    "policy_capabilities",
    "usage_when_not_to_use",
    "usage_when_to_use",
    "web_config_authority",
}


@pytest.fixture(params=_STAND_INS)
def sink(request: pytest.FixtureRequest) -> _TestSinkBase:
    return _STAND_INS[request.param]()


def test_a_stand_in_has_every_member_of_the_sink_protocol(sink: _TestSinkBase) -> None:
    members = get_protocol_members(SinkProtocol)
    assert "_log_diversions" in members
    assert members - set(dir(sink)) == _CATALOGUE_MEMBERS


def test_a_stand_in_gives_up_a_row_only_where_an_output_may(sink: _TestSinkBase) -> None:
    refused = RowDiversion(row_index=1, reason="does not fit", row_data={"id": 5})

    sink._log_diversions([refused])
    assert [(row.row_index, row.reason, dict(row.row_data)) for row in sink._get_diversions()] == [(1, "does not fit", {"id": 5})]
    sink._reset_diversion_log()
    assert sink._get_diversions() == ()

    sink._on_write_failure = None
    with pytest.raises(FrameworkBugError, match="_on_write_failure is not set"):
        sink._log_diversions([refused])
