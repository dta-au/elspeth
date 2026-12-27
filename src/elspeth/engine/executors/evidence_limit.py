"""Refuse a transform result whose ordinary evidence exceeds the diagnostic limit.

An error reason is reduced to a bounded record when it is written, and the
context of an error is replaced when it is too large. A success
reason has no reduced form: other readers use its metadata, so it is stored as
the plugin returned it or not at all. One that is too large is a Tier-2
``PluginContractViolation``, which every seam already routes: the row, batch or
group fails and the run continues.

Lists that must stay complete are not diagnostics. They are left out of the
measurement only when they match the rows the engine passed in and got back, or
the closed record shapes in ``contracts.secret_scrub``. Any other content under
the same key counts as ordinary evidence.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise

from elspeth.contracts import TransformResult
from elspeth.contracts.errors import PluginContractViolation
from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.contracts.node_state_context import SerializedCompletionMetadata
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.secret_scrub import scrub_transform_detail
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.execution.node_states import serialize_completion_metadata

_FIELD_LISTS = ("fields_added", "fields_modified", "fields_removed")
# One warning from safety_utils.unscanned_value_warning: field 'name' not scanned: <fixed text and type name>
_WARNING_SEPARATOR = " not scanned: "
_MAX_WARNING_TAIL = 200


class _WithheldContext:
    """Stands in for the oversized context of an error, whose own reason is kept."""

    def to_dict(self) -> dict[str, str]:
        return {"withheld": f"completion context above {MAX_EVIDENCE_BYTES} bytes"}


def _is_warning_per_field(value: list[str], names: frozenset[str]) -> bool:
    """At most one warning for each field, each naming its field."""
    unused = {f"field {name!r}" for name in names}
    for item in value:
        head, _, tail = item.rpartition(_WARNING_SEPARATOR)
        if head not in unused or len(tail) > _MAX_WARNING_TAIL:
            return False
        unused.remove(head)
    return True


def _is_complete_field_list(key: str, value: object, names: frozenset[str]) -> bool:
    if type(value) is not list or len(value) > len(names) or not all(type(item) is str for item in value):
        return False
    if key == "validation_warnings":
        return _is_warning_per_field(value, names)
    return names.issuperset(value)


def _is_complete_record(key: str, value: object, batch_size: int) -> bool:
    if key == "quarantined_indices":
        return (
            type(value) is list
            and all(type(index) is int and 0 <= index < batch_size for index in value)
            and all(low < high for low, high in pairwise(value))
        )
    if key == "pagination_pages":
        return scrub_transform_detail("response", {"pagination_pages": value}) is not None
    return key == "rejected_attempts" and scrub_transform_detail(key, value) is not None


def _ordinary_json(result: TransformResult, input_rows: Sequence[PipelineRow]) -> str:
    """The success reason without its complete records."""
    output_rows = (result.row,) if result.row is not None else tuple(result.rows or ())
    names = frozenset(name for row in (*input_rows, *output_rows) for name in row)
    ordinary = {
        key: value
        for key, value in (result.success_reason or {}).items()
        if key not in (*_FIELD_LISTS, "validation_warnings") or not _is_complete_field_list(key, value, names)
    }
    metadata = ordinary["metadata"] if "metadata" in ordinary else None
    if type(metadata) is dict:
        ordinary["metadata"] = {
            key: value for key, value in metadata.items() if type(key) is not str or not _is_complete_record(key, value, len(input_rows))
        }
    return canonical_json(ordinary)


def _over_limit(text: str | None) -> bool:
    return text is not None and len(text.encode("utf-8")) > MAX_EVIDENCE_BYTES


def _require_bounded_success_reason(text: str | None, result: TransformResult, producer: str, input_rows: Sequence[PipelineRow]) -> None:
    # Few results come near the limit, so match complete records only for those that pass it.
    if _over_limit(text) and _over_limit(_ordinary_json(result, input_rows)):
        raise PluginContractViolation(f"{producer} returned a success reason above {MAX_EVIDENCE_BYTES} bytes, excluding complete records.")


def bounded_success_reason_json(result: TransformResult, *, producer: str, input_rows: Sequence[PipelineRow]) -> str | None:
    """Serialise and check the success reason alone, for a flush that stores the engine's context instead of the plugin's."""
    text = serialize_completion_metadata(success_reason=result.success_reason, context_after=None).success_reason_json
    _require_bounded_success_reason(text, result, producer, input_rows)
    return text


def require_bounded_evidence(result: TransformResult, *, producer: str, input_rows: Sequence[PipelineRow]) -> SerializedCompletionMetadata:
    """Serialise a result's success reason and context once, check each against its own limit, and return the text to store.

    A value the audit write cannot represent raises here as it would there: it is a plugin defect.
    """
    metadata = serialize_completion_metadata(success_reason=result.success_reason, context_after=result.context_after)
    _require_bounded_success_reason(metadata.success_reason_json, result, producer, input_rows)
    if _over_limit(metadata.context_after_json):
        if result.status == "success":
            raise PluginContractViolation(f"{producer} returned completion context above {MAX_EVIDENCE_BYTES} bytes.")
        result.context_after = _WithheldContext()
        return serialize_completion_metadata(success_reason=None, context_after=result.context_after)
    return metadata
