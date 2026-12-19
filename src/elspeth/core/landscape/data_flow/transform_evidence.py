"""Detach transform evidence before giving it to the ordinary audit scrubber."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from types import MappingProxyType
from typing import Any, cast
from uuid import UUID

import numpy as np
import pandas as pd

from elspeth.contracts.credential_material import (
    DEFAULT_CREDENTIAL_TRAVERSAL_POLICY,
    REDACTED_CREDENTIAL_TEXT,
    scrub_credential_material,
)
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.secret_scrub import scrub_payload_for_audit
from elspeth.core.canonical import canonical_json

# Count the original root and category, including when the category came last.
# Match the inclusive limits of contracts.credential_material._scrub.
_MAX_WIDTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_width
_MAX_NODES = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_nodes
_MAX_DEPTH = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_depth
_MAX_MARKER_PATH_LENGTH = 1024

type _Value = None | str | bool | int | float | Decimal | bytes | date | time | UUID | np.generic | list[_Value] | dict[str, _Value]
type _Path = tuple[str | int | None, ...]


class EvidenceBudgetExceeded(ValueError):
    """Even counting each redacted subtree once, the reason exceeds the node limit."""


class EvidenceKeyCollision(ValueError):
    """Credential redaction merged distinct keys in an evidence mapping."""


@dataclass(frozen=True)
class _Marker:
    limit: str
    path: _Path

    def render(self) -> dict[str, _Value]:
        parts: list[str] = []
        for segment in self.path:
            if segment is None:
                # Set members have no stable index after redaction and sorting.
                break
            if isinstance(segment, str):
                # Use the same key classification as the evidence mapping.
                scrubbed = scrub_credential_material({segment: None})
                key = next(iter(scrubbed)) if type(scrubbed) is dict else REDACTED_CREDENTIAL_TEXT
                escaped = key.replace("~", "~0").replace("/", "~1")
                parts.append(f"/{escaped}")
            else:
                parts.append(f"/{segment}")
        pointer = "".join(parts)
        # Scrub the complete pointer as text outside the evidence limits.
        return scrub_payload_for_audit(
            {"__evidence_redacted__": self.limit, "path": pointer if len(pointer) <= _MAX_MARKER_PATH_LENGTH else None}
        )


class _SetItems(list[_Value]):
    """Mark an array for ordering after redaction, while bytes are still typed."""


def _finish(original: Any, scrubbed: Any) -> Any:
    # The shared scrubber replaces even atomic leaves below its depth limit.
    # Restore only engine markers, never the plugin subtree they replaced.
    if type(original) is _Marker:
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
    def __init__(self) -> None:
        self.remaining = _MAX_NODES - 1
        self.active: set[int] = set()
        self.needs_finish = False

    def _marker(self, limit: str, path: _Path) -> _Marker:
        self.needs_finish = True
        return _Marker(limit, path)

    def _object(self, pairs: Collection[tuple[Any, Any]], depth: int, path: _Path) -> dict[str, _Value] | _Marker:
        if len(pairs) > _MAX_WIDTH:
            if any(has_base(key, str) and str.__str__(key) == "__evidence_redacted__" for key, _ in pairs):
                raise TransformEvidenceViolation("Reserved transform evidence marker")
            return self._marker("width", path)
        result = {}
        for key, value in pairs:
            name = _key(key)
            if name == "__evidence_redacted__":
                raise TransformEvidenceViolation("Reserved transform evidence marker")
            if depth == 0 and name == "reason":
                continue
            if name in result:
                raise TransformEvidenceViolation("Duplicate transform evidence key")
            result[name] = self.visit(value, depth + 1, (*path, name))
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
                return self._marker("width", path)
            if nodes > self.remaining:
                return self._marker("budget", path)
        if depth + array.ndim > _MAX_DEPTH:
            return self._marker("depth", path)
        self.remaining += 1  # the expanded root replaces this node
        return self.visit(array.tolist(), depth, path)

    def visit(self, value: Any, depth: int, path: _Path) -> Any:
        if id(value) in self.active:
            raise TransformEvidenceViolation("Cycle in transform evidence")
        self.remaining -= 1
        if self.remaining < 0:
            raise EvidenceBudgetExceeded
        if depth > _MAX_DEPTH:
            return self._marker("depth", path)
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
                        return self._marker("width", path)
                    if container is set or container is frozenset:
                        self.needs_finish = True
                        member_path = (*path, None)
                        return _SetItems(self.visit(child, depth + 1, member_path) for child in container.__iter__(value))
                    return [self.visit(child, depth + 1, (*path, i)) for i, child in enumerate(container.__iter__(value))]
            if has_base(value, np.ndarray):
                return self._array(value, depth, path)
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
    owned = traversal.visit(reason, 0, ())
    if type(owned) is _Marker:
        return owned.render()
    scrubbed = scrub_payload_for_audit(owned)
    if traversal.needs_finish:
        _finish(owned, scrubbed)
    return cast(dict[str, _Value], scrubbed)
