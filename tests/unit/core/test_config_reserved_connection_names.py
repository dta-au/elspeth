"""Regression tests for reserved connection names in settings validators."""

import pytest
from pydantic import ValidationError

from elspeth.core.config import (
    AggregationSettings,
    GateSettings,
    SourceSettings,
    TransformSettings,
    TriggerConfig,
)


def test_source_on_success_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        SourceSettings(
            plugin="csv",
            on_success="continue",
        )


def test_transform_input_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        TransformSettings(
            name="t1",
            plugin="passthrough",
            input="continue",
            on_success="output",
            on_error="discard",
        )


def test_transform_input_rejects_reserved_fork() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        TransformSettings(
            name="t1",
            plugin="passthrough",
            input="fork",
            on_success="output",
            on_error="discard",
        )


def test_transform_on_success_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        TransformSettings(
            name="t1",
            plugin="passthrough",
            input="in_conn",
            on_success="continue",
            on_error="discard",
        )


def test_gate_input_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        GateSettings(
            name="g1",
            input="continue",
            condition="row['label']",
            on_error="discard",
            routes={"high": "sink_a"},
        )


def test_aggregation_input_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        AggregationSettings(
            name="agg1",
            plugin="batch_stats",
            input="continue",
            on_error="discard",
            trigger=TriggerConfig(count=10),
        )


def test_aggregation_on_success_rejects_reserved_continue() -> None:
    with pytest.raises(ValidationError, match="reserved"):
        AggregationSettings(
            name="agg1",
            plugin="batch_stats",
            input="agg_in",
            on_success="continue",
            on_error="discard",
            trigger=TriggerConfig(count=10),
        )
