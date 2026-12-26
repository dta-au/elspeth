"""The validation route reports sampled gate failures with their component."""

from pathlib import Path

import pytest

from tests.helpers.source_check_run import validate_and_run
from tests.integration.web.test_csv_gate_check_agrees_with_the_run import _gate

_CODE = "gate_expression_type_mismatch_against_source_schema"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_validation_returns_a_warning_when_every_sampled_row_fails(tmp_path: Path) -> None:
    outcome = await validate_and_run(
        tmp_path,
        b"id,status\n1,ok\n2,ok\n",
        nodes=(_gate("1 / (len(row['status']) - 2) > 0"),),
        output_names=("matched", "other"),
    )
    assert outcome.validation["is_valid"] and outcome.execute_status == 202
    [warning] = [item for item in outcome.validation["warnings"] if item["warning_code"] == _CODE]
    assert (warning["component_id"], warning["component_type"]) == ("the_gate", "gate")
    assert "divides by zero" in warning["message"]
    assert "The condition fails on every sampled row." in warning["message"]
    assert "leaves through on_error" in warning["message"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_validation_keeps_a_proven_gate_failure_blocking(tmp_path: Path) -> None:
    outcome = await validate_and_run(
        tmp_path,
        b"id,status\n1,ok\n2,ok\n",
        nodes=(_gate("row['id'] > 1"),),
        output_names=("matched", "other"),
    )
    assert not outcome.validation["is_valid"] and outcome.execute_status != 202
    assert _CODE in outcome.blocking_codes
    assert all(item["warning_code"] != _CODE for item in outcome.validation["warnings"])
