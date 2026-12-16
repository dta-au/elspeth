"""Detach transform evidence before giving it to the ordinary audit scrubber."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time
from decimal import Decimal
from types import MappingProxyType
from typing import Any, cast
from uuid import UUID

import numpy as np
import pandas as pd

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.secret_scrub import scrub_payload_for_audit
from elspeth.core.canonical import canonical_json

# Count the original root and category, including when the category came last.
# Match the inclusive limits of contracts.credential_material._scrub.
_MAX_WIDTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_width
_MAX_NODES = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_nodes
_MAX_DEPTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_depth

type _Value = None | str | bool | int | float | Decimal | bytes | date | time | UUID | np.generic | list[_Value] | dict[str, _Value]


class _SetItems(list[_Value]):
    """Mark an array for ordering after redaction, while bytes are still typed."""


def _order_sets(original: Any, scrubbed: Any) -> None:
    if type(scrubbed) is list:
        for child, recorded in zip(original, scrubbed, strict=True):
            _order_sets(child, recorded)
        if type(original) is _SetItems:
            scrubbed.sort(key=canonical_json)
    elif type(scrubbed) is dict:
        # The scrubber preserves insertion order, but may redact keys.
        # A collision cannot be paired with the original. Use the fallback.
        for child, recorded in zip(original.values(), scrubbed.values(), strict=True):
            _order_sets(child, recorded)


def has_base(value: object, base: type) -> bool:
    """Identity only. Neither ABC hooks nor the plugin's equality method participate."""
    return any(parent is base for parent in type(value).__mro__)


def _key(key: object) -> str:
    if not has_base(key, str):
        raise TransformEvidenceViolation("Transform evidence keys must be strings")
    return str.__str__(key)


class _Evidence:
    def __init__(self) -> None:
        self.remaining = _MAX_NODES - 1
        self.active: set[int] = set()
        self.has_sets = False

    def _object(self, pairs: Iterable[tuple[Any, Any]], depth: int) -> dict[str, _Value]:
        result = {}
        for index, (key, value) in enumerate(pairs):
            if index >= _MAX_WIDTH:
                raise ValueError("Transform evidence object exceeds the scrub width")
            name = _key(key)
            if depth == 0 and name == "reason":
                continue
            if name in result:
                raise TransformEvidenceViolation("Duplicate transform evidence key")
            result[name] = self.visit(value, depth + 1)
        return result

    def _array(self, value: Any, depth: int) -> Any:
        array = np.ndarray.view(value, type=np.ndarray)
        # Check intermediate lists too. A shape ending in zero can have a
        # huge prefix even though the scalar count is zero.
        width = 1
        nodes = 0
        for dimension in array.shape:
            width *= dimension
            nodes += width
            if dimension > _MAX_WIDTH or nodes > self.remaining:
                raise ValueError("Transform evidence array exceeds the scrub budget")
        if depth + array.ndim > _MAX_DEPTH:
            raise ValueError("Transform evidence array exceeds the scrub depth")
        self.remaining += 1  # the expanded root replaces this node
        return self.visit(array.tolist(), depth)

    def visit(self, value: Any, depth: int) -> Any:
        if id(value) in self.active:
            raise TransformEvidenceViolation("Cycle in transform evidence")
        self.remaining -= 1
        if self.remaining < 0 or depth > _MAX_DEPTH:
            raise ValueError("Transform evidence exceeds the scrub budget")
        if value is pd.NA or value is pd.NaT:
            return None
        if value is None or type(value) is bool:
            return value

        self.active.add(id(value))
        try:
            if has_base(value, dict):
                return self._object(dict.items(value), depth)
            if type(value) is MappingProxyType:
                return self._object(value.items(), depth)
            if has_base(value, PipelineRow):
                return self._object(PipelineRow.to_dict(value).items(), depth)
            for container in (list, tuple, set, frozenset):
                if has_base(value, container):
                    if container.__len__(value) > _MAX_WIDTH:
                        raise ValueError("Transform evidence sequence exceeds the scrub width")
                    items = [self.visit(child, depth + 1) for child in container.__iter__(value)]
                    if container is set or container is frozenset:
                        self.has_sets = True
                        return _SetItems(items)
                    return items
            if has_base(value, np.ndarray):
                return self._array(value, depth)
            return _leaf(value)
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


def scrub_transform_evidence(reason: object) -> dict[str, _Value]:
    """The caller has already checked the complete root and extracted its category."""
    traversal = _Evidence()
    owned = traversal.visit(reason, 0)
    scrubbed = scrub_payload_for_audit(owned)
    if traversal.has_sets:
        _order_sets(owned, scrubbed)
    return cast(dict[str, _Value], scrubbed)
