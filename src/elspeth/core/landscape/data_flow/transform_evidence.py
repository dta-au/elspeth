"""Detach transform evidence before giving it to the ordinary audit scrubber."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime, time
from decimal import Decimal
from types import MappingProxyType
from typing import Any, cast
from uuid import UUID

import numpy as np
import pandas as pd

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.contracts.evidence_fields_complete import CompleteFields, require_complete_error_fields
from elspeth.contracts.recorded_error import EvidenceBudgetExceeded, EvidenceKeyCollision, EvidenceMarker
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.secret_scrub import ScrubbedTransformDetail, scrub_payload_for_audit, scrub_transform_detail
from elspeth.core.canonical import canonical_json

# Count the original root and category, including when the category came last.
# Match the inclusive limits of contracts.credential_material._scrub.
_MAX_WIDTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_width
_MAX_NODES = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_nodes
_MAX_DEPTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_depth
_MAX_STRING_BYTES = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes

type _Value = None | str | bool | int | float | Decimal | bytes | date | time | UUID | np.generic | list[_Value] | dict[str, _Value]
type _Path = tuple[str | int | None, ...]


class _SetItems(list[_Value]):
    """Mark an array for ordering after redaction, while bytes are still typed."""


def _finish(original: Any, scrubbed: Any) -> Any:
    # The shared scrubber replaces even atomic leaves below its depth limit.
    # Restore only engine markers, never the plugin subtree they replaced.
    if type(original) is EvidenceMarker:
        return original.render()
    if type(scrubbed) is list:
        for index, child in enumerate(original):
            scrubbed[index] = _finish(child, scrubbed[index])
        if type(original) is _SetItems:
            scrubbed.sort(key=canonical_json)
    elif type(scrubbed) is dict:
        # The scrubber preserves insertion order, but may redact keys.
        if len(original) != len(scrubbed):
            raise EvidenceKeyCollision
        for child, key in zip(original.values(), scrubbed, strict=True):
            scrubbed[key] = _finish(child, scrubbed[key])
    return scrubbed


def has_base(value: object, base: type) -> bool:
    """Identity only. Neither ABC hooks nor the plugin's equality method participate."""
    return any(parent is base for parent in type(value).__mro__)


def _key(key: object) -> str:
    if not has_base(key, str):
        raise TransformEvidenceViolation("Transform evidence keys must be strings")
    return str.__str__(key)


class _Evidence:
    def __init__(self, complete_fields: CompleteFields | None) -> None:
        self.remaining = _MAX_NODES - 1
        self.active: set[int] = set()
        self.complete_fields = complete_fields
        self.bounded_details: dict[str, ScrubbedTransformDetail | list[str]] = {}

    def _object(self, pairs: Collection[tuple[Any, Any]], depth: int, path: _Path) -> dict[str, _Value] | EvidenceMarker:
        if len(pairs) > _MAX_WIDTH:
            if any(has_base(key, str) and str.__str__(key) == "__evidence_redacted__" for key, _ in pairs):
                raise TransformEvidenceViolation("Reserved transform evidence marker")
            return EvidenceMarker("width", path)
        result: dict[str, _Value] = {}
        for key, value in pairs:
            name = _key(key)
            if name == "__evidence_redacted__":
                raise TransformEvidenceViolation("Reserved transform evidence marker")
            if depth == 0 and name == "reason":
                continue
            if name in result:
                raise TransformEvidenceViolation("Duplicate transform evidence key")
            if depth == 0:
                detail: ScrubbedTransformDetail | list[str] | None = (
                    list(self.complete_fields.names)
                    if name == "fields" and self.complete_fields is not None
                    else scrub_transform_detail(name, value)
                )
                if detail is not None:
                    # Keep the key in the collision check. These fields were
                    # scrubbed against their own per-page or per-call limits.
                    self.bounded_details[name] = detail
                    result[name] = None
                    continue
            if depth:
                result[name] = self.visit(value, depth + 1, (*path, name))
                continue
            remaining = self.remaining
            try:
                result[name] = self.visit(value, 1, (name,))
            except EvidenceBudgetExceeded:
                # Withhold this value only. It then counts as one node.
                self.remaining = remaining - 1
                if self.remaining < 0:
                    raise
                marker: Any = EvidenceMarker("budget", (name,))
                result[name] = marker
        return result

    def _array(self, value: Any, depth: int, path: _Path) -> Any:
        array = np.ndarray.view(value, type=np.ndarray)
        # Check intermediate lists too. A shape ending in zero can have a
        # huge prefix even though the scalar count is zero.
        width = 1
        nodes = 0
        for dimension in array.shape:
            width *= dimension
            nodes += width
            if dimension > _MAX_WIDTH:
                return EvidenceMarker("width", path)
            if nodes > self.remaining:
                return EvidenceMarker("budget", path)
        if depth + array.ndim > _MAX_DEPTH:
            return EvidenceMarker("depth", path)
        self.remaining += 1  # the expanded root replaces this node
        return self.visit(array.tolist(), depth, path)

    def visit(self, value: Any, depth: int, path: _Path) -> Any:
        if id(value) in self.active:
            raise TransformEvidenceViolation("Cycle in transform evidence")
        self.remaining -= 1
        if self.remaining < 0:
            raise EvidenceBudgetExceeded
        if depth > _MAX_DEPTH:
            return EvidenceMarker("depth", path)
        if value is pd.NA or value is pd.NaT:
            return None
        if value is None or type(value) is bool:
            return value

        self.active.add(id(value))
        try:
            if has_base(value, dict):
                return self._object(dict.items(value), depth, path)
            if type(value) is MappingProxyType:
                return self._object(value.items(), depth, path)
            if has_base(value, PipelineRow):
                return self._object(PipelineRow.to_dict(value).items(), depth, path)
            for container in (list, tuple, set, frozenset):
                if has_base(value, container):
                    if container.__len__(value) > _MAX_WIDTH:
                        return EvidenceMarker("width", path)
                    if container is set or container is frozenset:
                        member_path = (*path, None)
                        return _SetItems(self.visit(child, depth + 1, member_path) for child in container.__iter__(value))
                    return [self.visit(child, depth + 1, (*path, i)) for i, child in enumerate(container.__iter__(value))]
            if has_base(value, np.ndarray):
                return self._array(value, depth, path)
            leaf = _leaf(value)
            if type(leaf) is str and len(leaf.encode("utf-8", "surrogatepass")) > _MAX_STRING_BYTES:
                return EvidenceMarker("budget", path)
            return leaf
        finally:
            self.active.remove(id(value))


def _leaf(value: Any) -> Any:
    # Preserve typed leaves through redaction. In particular, a base64
    # rendering of ordinary bytes is not an input to the text classifier.
    if has_base(value, str):
        return str.__str__(value)
    if has_base(value, bytes):
        return bytes.__bytes__(value)
    if has_base(value, int):
        return int.__index__(value)
    if has_base(value, float):
        return float.__float__(value)
    if has_base(value, Decimal):
        return Decimal(Decimal.__str__(value))
    if has_base(value, UUID):
        return UUID(UUID.__str__(value))
    # Keep the zone and fold until canonical_json applies its UTC policy.
    # Standalone times retain their own ISO spelling without a date.
    if type(value) is pd.Timestamp or type(value) is datetime or type(value) is time:
        return value
    if has_base(value, datetime):
        return datetime.combine(datetime.date(value), datetime.timetz(value))
    if has_base(value, time):
        return time.isoformat(value)
    if has_base(value, date):
        return date.fromisoformat(date.isoformat(value))
    if has_base(value, np.datetime64):
        return np.datetime64(value)
    if has_base(value, np.bool_) or has_base(value, np.integer) or has_base(value, np.floating):
        return np.asarray(value)[()]
    raise TransformEvidenceViolation("Unsupported transform evidence type")


def _withhold_largest(ordinary: dict[str, _Value]) -> dict[str, _Value]:
    """Replace the largest values with markers until the ordinary part fits its limit.

    Only a reason whose key names alone pass the limit is refused.
    """
    total = len(canonical_json(ordinary).encode())
    if total <= MAX_EVIDENCE_BYTES:
        return ordinary
    fitted = dict(ordinary)
    sizes = {key: len(canonical_json(value).encode()) for key, value in ordinary.items() if key != "reason"}
    for key in sorted(sizes, key=lambda name: (-sizes[name], name)):
        marker: Any = EvidenceMarker("budget", (key,)).render()
        total += len(canonical_json(marker).encode()) - sizes[key]
        fitted[key] = marker
        if total <= MAX_EVIDENCE_BYTES:
            return fitted
    raise EvidenceBudgetExceeded


def scrub_transform_evidence(reason: object, category: str, complete_fields: CompleteFields | None = None) -> dict[str, _Value]:
    """The caller has already checked the complete root and extracted its category.

    The result is bounded, except for the complete records it carries beside the
    ordinary diagnostics: proven field names, rejected attempts and page histories.
    Ordinary values that pass a limit are marked one by one, so the records stay.
    """
    if complete_fields is not None:
        # The reason is mutable. Refuse it if anything changed the proven list.
        require_complete_error_fields(reason, complete_fields)
        if not complete_fields.recordable:
            complete_fields = None
    traversal = _Evidence(complete_fields)
    owned = traversal.visit(reason, 0, ())
    if type(owned) is EvidenceMarker:
        return {**owned.render(), "reason": category}
    scrubbed = scrub_payload_for_audit(owned)
    # Redaction can merge keys anywhere, even when no marker was emitted.
    _finish(owned, scrubbed)
    scrubbed["reason"] = category
    ordinary = {key: value for key, value in scrubbed.items() if key not in traversal.bounded_details}
    fitted = _withhold_largest(ordinary)
    fitted.update(cast(dict[str, _Value], traversal.bounded_details))
    return fitted
