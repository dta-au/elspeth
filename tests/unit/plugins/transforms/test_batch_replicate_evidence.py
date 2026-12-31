"""BatchReplicate diagnostics and member dispositions have different retention needs."""

from __future__ import annotations

import json

import pytest

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.engine import validated_quarantine_metadata
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.secret_scrub import scrub_transform_error_reason
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.engine.aggregation_result import aggregation_parent_dispositions, validated_quarantined_indices
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.testing import make_row, make_token_info
from tests.fixtures.factories import make_context

_WIDTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_width
_INVALID = _WIDTH + 1


@pytest.mark.parametrize("count", [2, _WIDTH, _INVALID, 4097])
def test_all_invalid_diagnostics_fit_the_scrubber_and_count_every_row(count: int) -> None:
    plugin = BatchReplicate(BatchReplicate.probe_config())
    result = plugin.process([make_row({"copies": 0}) for _ in range(count)], make_context())

    assert result.status == "error"
    assert result.retryable is False
    assert result.reason is not None
    assert result.reason["reason"] == "all_rows_failed"
    assert len(result.reason["row_errors"]) == min(count, _WIDTH)
    reason = scrub_transform_error_reason(result.reason)
    assert reason["batch_size"] == count
    assert reason["error"] == f"All {count} rows quarantined: invalid copies values"
    assert reason["row_errors"] == [{"row_index": i, "reason": "invalid_copies"} for i in range(min(count, _WIDTH))]
    if count > _WIDTH:
        assert reason["row_errors_omitted"] == count - _WIDTH
    else:
        assert "row_errors_omitted" not in reason


@pytest.mark.parametrize("count", [2, _WIDTH, _INVALID, 4097])
def test_mixed_diagnostics_fit_the_scrubber_and_count_every_quarantine(count: int) -> None:
    plugin = BatchReplicate(BatchReplicate.probe_config())
    rows = [make_row({"copies": 1})] + [make_row({"copies": 0}) for _ in range(count)]
    result = plugin.process(rows, make_context())

    assert result.status == "success"
    assert result.rows is not None and len(result.rows) == 1
    assert result.success_reason is not None
    saved = serialize_completion_metadata(success_reason=result.success_reason, context_after=None)
    assert saved.success_reason_json is not None
    metadata = json.loads(saved.success_reason_json)["metadata"]
    assert metadata["quarantined_count"] == count
    assert len(metadata["quarantined"]) == min(count, _WIDTH)
    assert metadata["quarantined"] == [
        {"field": "copies", "row_index": i + 1, "reason": "invalid_copies"} for i in range(min(count, _WIDTH))
    ]
    assert metadata["quarantined_indices"] == list(range(1, count + 1))
    if count > _WIDTH:
        assert metadata["quarantined_omitted"] == count - _WIDTH
    else:
        assert "quarantined_omitted" not in metadata


@pytest.mark.parametrize(
    ("metadata", "problem"),
    [
        ([0], "success_reason.metadata=[0]; expected dict when quarantine metadata is present"),
        ({"quarantined_indices": "0"}, "quarantined_indices='0'; expected list[int]"),
        ({"quarantined_indices": [0, "1"]}, "quarantined_indices[1]='1'; expected int"),
        ({"quarantined_indices": [True]}, "quarantined_indices[0]=True; expected int"),
        ({"quarantined_indices": [0, 2]}, "quarantined_indices[1]=2; valid index range is 0..1"),
        ({"quarantined_indices": [-1]}, "quarantined_indices[0]=-1; valid index range is 0..1"),
    ],
)
def test_a_quarantine_record_that_cannot_be_read_stops_the_run(metadata: object, problem: str) -> None:
    with pytest.raises(OrchestrationInvariantError) as caught:
        validated_quarantine_metadata(metadata, buffered_token_count=2, aggregation_name="batch")
    assert str(caught.value) == f"Aggregation 'batch' returned {problem}"


@pytest.mark.parametrize("metadata", [{}, {"quarantined_indices": []}, {"quarantined_indices": [1, 0]}])
def test_a_readable_quarantine_record_gives_its_positions(metadata: dict[str, list[int]]) -> None:
    expected = set(metadata["quarantined_indices"]) if metadata else set()
    assert validated_quarantine_metadata(metadata, buffered_token_count=2, aggregation_name="batch") == expected


@pytest.mark.parametrize("count", [_INVALID, 4097])
def test_last_quarantine_survives_success_serialization_and_terminal_planning(count: int) -> None:
    plugin = BatchReplicate(BatchReplicate.probe_config())
    # A valid member inside the invalid sequence rules out deriving positions from the count.
    tokens = [make_token_info(row_id=f"r{i}", data={"copies": 1 if i == 1 else 0}) for i in range(count + 1)]
    result = plugin.process([token.row_data for token in tokens], make_context())

    assert result.status == "success"
    expected = set(range(len(tokens))) - {1}
    indices = validated_quarantined_indices(result, buffered_token_count=len(tokens), aggregation_name=plugin.name)
    assert indices == expected
    saved = serialize_completion_metadata(success_reason=result.success_reason, context_after=None)
    assert saved.success_reason_json is not None
    metadata = json.loads(saved.success_reason_json)["metadata"]
    assert metadata["quarantined_count"] == len(expected)
    assert metadata["quarantined_indices"] == sorted(expected)
    assert validated_quarantine_metadata(metadata, buffered_token_count=len(tokens), aggregation_name=plugin.name) == expected

    plan = aggregation_parent_dispositions(tokens, run_id="run", batch_id="batch", quarantined_indices=indices)
    assert plan[1].path is TerminalPath.BATCH_CONSUMED
    assert plan[-1].parent_ref.token_id == tokens[-1].token_id
    assert plan[-1].outcome is TerminalOutcome.FAILURE
    assert plan[-1].path is TerminalPath.QUARANTINED_AT_SOURCE
    assert plan[-1].error_hash is not None
