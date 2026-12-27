"""One limit for a success reason and one for its context, with engine-checked complete records beside them."""

from __future__ import annotations

from typing import Any

import pytest

from elspeth.contracts import PipelineRow, TransformResult
from elspeth.contracts.errors import TIER_1_ERRORS, PluginContractViolation
from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata
from elspeth.engine.executors.evidence_limit import require_bounded_evidence
from elspeth.plugins.transforms.safety_utils import unscanned_value_warning, value_text
from elspeth.testing import make_row


class _Context:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def to_dict(self) -> dict[str, Any]:
        return self.payload


def _size(value: object) -> int:
    return len(canonical_json(value).encode())


def _unscanned_warnings(row: PipelineRow) -> list[str]:
    warnings: list[str] = []
    for field_name in row:
        warning = unscanned_value_warning(field_name, value_text(row[field_name]))
        if warning is not None:
            warnings.append(warning)
    return warnings


def _pad(value: dict[str, Any], holder: dict[str, Any], target: int, unit: str = "a") -> None:
    holder["pad"] = unit * ((target - _size({**value}) - 100) // len(unit.encode()))
    holder["rest"] = ""
    holder["rest"] = "x" * (target - _size(value))
    assert _size(value) == target


def _success(reason: Any, *, context: _Context | None = None, row: Any = None) -> TransformResult:
    return TransformResult.success(row or make_row({"out": 1}), success_reason=reason, context_after=context)


def _check(result: TransformResult, *input_rows: Any) -> None:
    require_bounded_evidence(result, producer="Transform 'example'", input_rows=input_rows or (make_row({"value": 1}),))


@pytest.mark.parametrize("unit", ["a", "Ω", "漢"])
def test_success_limit_is_inclusive_in_encoded_bytes_and_value_free(unit: str) -> None:
    metadata: dict[str, Any] = {}
    reason = {"action": "processed", "metadata": metadata}
    _pad(reason, metadata, MAX_EVIDENCE_BYTES, unit)
    _check(_success(reason))
    metadata["rest"] += "x"
    with pytest.raises(PluginContractViolation) as caught:
        _check(_success(reason))
    # Tier 2: the row follows on_error and the run goes on.
    assert not isinstance(caught.value, TIER_1_ERRORS)
    assert str(caught.value) == "Transform 'example' returned a success reason above 1048576 bytes, excluding complete records."


def test_many_small_items_are_counted_together() -> None:
    items = [{"id": i, "reason": "skipped"} for i in range(40_000)]
    with pytest.raises(PluginContractViolation, match="success reason above"):
        _check(_success({"action": "processed", "metadata": {"skipped": items}}))
    _check(_success({"action": "processed", "metadata": {"skipped": items[:20_000]}}))


@pytest.mark.parametrize("status", ["success", "error"])
def test_context_has_its_own_limit(status: str) -> None:
    metadata: dict[str, Any] = {}
    reason: Any = {"action": "processed", "metadata": metadata}
    _pad(reason, metadata, MAX_EVIDENCE_BYTES)
    payload: dict[str, Any] = {}
    _pad(payload, payload, MAX_EVIDENCE_BYTES)
    context = _Context(payload)

    def result() -> TransformResult:
        if status == "success":
            return _success(reason, context=context)
        return TransformResult.error({"reason": "api_error"}, context_after=context)

    _check(result())
    payload["rest"] += "x"
    if status == "success":
        with pytest.raises(PluginContractViolation, match="completion context above"):
            _check(result())
        return
    # The plugin's own error is the finding. Only its context is withheld.
    failed = result()
    stored = require_bounded_evidence(failed, producer="Transform 'example'", input_rows=(make_row({"value": 1}),))
    assert failed.reason == {"reason": "api_error"} and failed.context_after is not None
    assert failed.context_after.to_dict() == {"withheld": "completion context above 1048576 bytes"}
    assert stored.context_after_json == canonical_json(failed.context_after.to_dict())


def _names(count: int = 1200) -> list[str]:
    return [f"column_{i:05d}_".ljust(1000, "x") for i in range(count)]


@pytest.mark.parametrize("key", ["fields_added", "fields_modified", "fields_removed"])
def test_a_field_list_is_complete_only_for_fields_of_the_actual_rows(key: str) -> None:
    names = _names()
    reason = {"action": "processed", key: names}
    assert _size(reason) > MAX_EVIDENCE_BYTES
    wide = make_row(dict.fromkeys(names, 1))
    if key == "fields_removed":
        _check(_success(reason), wide)
    else:
        _check(_success(reason, row=wide))
    with pytest.raises(PluginContractViolation, match="success reason"):
        _check(_success(reason))
    with pytest.raises(PluginContractViolation, match="success reason"):
        _check(_success({**reason, key: [*names[1:], "invented"]}, row=wide))
    with pytest.raises(PluginContractViolation, match="success reason"):
        _check(_success({**reason, key: [names[0]] * (len(names) + 2)}, row=wide))


def test_unscanned_field_warnings_are_complete_up_to_one_per_field() -> None:
    row = make_row(dict.fromkeys(_names(), 1))
    warnings = _unscanned_warnings(row)
    assert len(warnings) == 1200 and _size(warnings) > MAX_EVIDENCE_BYTES
    _check(_success({"action": "validated", "validation_warnings": warnings}, row=row), row)
    with pytest.raises(PluginContractViolation):
        _check(_success({"action": "validated", "validation_warnings": [*warnings, warnings[0]]}, row=row), row)
    with pytest.raises(PluginContractViolation):
        _check(_success({"action": "validated", "validation_warnings": [warnings[0] + "x" * MAX_EVIDENCE_BYTES]}, row=row), row)
    for edited in (
        [text.replace("column_", "unknown") for text in warnings],
        ["漢" * 1100 for _ in warnings],
        [warnings[0]] * len(warnings),
        [text + "漢" * 200 for text in warnings],
    ):
        with pytest.raises(PluginContractViolation):
            _check(_success({"action": "validated", "validation_warnings": edited}, row=row), row)


def test_a_field_name_that_contains_the_warning_text_is_still_matched() -> None:
    names = [f"{i} not scanned: ".ljust(1000, "x") for i in range(1200)]
    row = make_row(dict.fromkeys(names, 1))
    _check(_success({"action": "validated", "validation_warnings": _unscanned_warnings(row)}, row=row), row)


def test_quarantine_positions_are_complete_only_within_the_batch() -> None:
    batch = [make_row({"value": 1})] * 180_000
    indices = list(range(180_000))
    reason: Any = {"action": "processed", "metadata": {"quarantined_indices": indices}}
    assert _size(reason) > MAX_EVIDENCE_BYTES
    _check(_success(reason), *batch)
    with pytest.raises(PluginContractViolation):
        _check(_success(reason), *batch[:-1])
    reason["metadata"]["quarantined_indices"] = [*indices[:-1], 0]
    with pytest.raises(PluginContractViolation):
        _check(_success(reason), *batch)


def _page(number: int, last: int) -> dict[str, Any]:
    return {
        "number": number,
        "request_url": f"https://example.test/items?page={number}",
        "final_url": f"https://example.test/items?page={number}",
        "request_ref": f"{number:064x}",
        "response_ref": f"{number:064x}",
        "body_bytes": 10,
        "next_source": "link_header",
        "selected_next_url": None,
        "stop": "followed" if number < last else "no_next",
        "link_evidence": [{"value": "x" * 4000}] * 16,
    }


@pytest.mark.parametrize("key", ["rejected_attempts", "pagination_pages"])
def test_histories_are_complete_in_their_closed_shape_and_stored_whole(key: str) -> None:
    records = (
        [{"call_id": f"{i:036d}", "reason": "json_parse_failed"} for i in range(20_000)]
        if key == "rejected_attempts"
        else [_page(number, 20) for number in range(1, 21)]
    )
    metadata: dict[str, Any] = {key: records}
    reason: Any = {"action": "enriched", "metadata": metadata}
    assert _size(reason) > MAX_EVIDENCE_BYTES
    _check(_success(reason))
    stored = serialize_completion_metadata(success_reason=reason, context_after=None).success_reason_json
    assert stored == canonical_json(reason)
    metadata[key] = [{**record, "extra": 1} for record in records]
    with pytest.raises(PluginContractViolation):
        _check(_success(reason))
    # A complete record does not hide its siblings.
    metadata[key] = records
    metadata["pad"] = "x" * MAX_EVIDENCE_BYTES
    with pytest.raises(PluginContractViolation):
        _check(_success(reason))


@pytest.mark.parametrize("field", ["request_url", "final_url", "request_ref", "response_ref", "selected_next_url"])
def test_page_text_is_complete_only_up_to_its_own_limit(field: str) -> None:
    def reason(length: int) -> Any:
        pages = [{**_page(number, 90), field: "x" * length} for number in range(1, 91)]
        return {"action": "enriched", "metadata": {"pagination_pages": pages}}

    assert _size(reason(16_384)) > MAX_EVIDENCE_BYTES
    _check(_success(reason(16_384)))
    with pytest.raises(PluginContractViolation, match="success reason above"):
        _check(_success(reason(16_385)))
