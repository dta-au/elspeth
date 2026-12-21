"""Refuse a transform result whose ordinary evidence exceeds the diagnostic limit.

An error reason is reduced to a bounded record when it is written. A success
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
# Fixed text around the field name in one warning (safety_utils.unscanned_field_warnings).
_WARNING_TEXT = 200


def _is_complete_field_list(key: str, value: object, names: frozenset[str]) -> bool:
    if type(value) is not list or len(value) > len(names) or not all(type(item) is str for item in value):
        return False
    if key == "validation_warnings":
        # One warning per field at most, no longer than its name allows.
        longest = max((len(repr(name)) for name in names), default=0)
        return all(len(item) <= longest + _WARNING_TEXT for item in value)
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


def require_bounded_evidence(result: TransformResult, *, producer: str, input_rows: Sequence[PipelineRow]) -> SerializedCompletionMetadata:
    """Serialise a result's success reason and context once, check each against its own limit, and return the text to store.

    A value the audit write cannot represent raises here as it would there: it is a plugin defect.
    """
    metadata = serialize_completion_metadata(success_reason=result.success_reason, context_after=result.context_after)
    # Few results come near the limit, so match complete records only for those that pass it.
    if _over_limit(metadata.success_reason_json) and _over_limit(_ordinary_json(result, input_rows)):
        raise PluginContractViolation(f"{producer} returned a success reason above {MAX_EVIDENCE_BYTES} bytes, excluding complete records.")
    if _over_limit(metadata.context_after_json):
        raise PluginContractViolation(f"{producer} returned completion context above {MAX_EVIDENCE_BYTES} bytes.")
    return metadata
