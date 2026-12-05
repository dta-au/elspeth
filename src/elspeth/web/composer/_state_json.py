"""Read plain Composer JSON and project its standard frozen containers."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import TypeGuard

from pydantic import JsonValue

from elspeth.contracts.composer_state import CompositionJsonObject
from elspeth.contracts.freeze import FrozenJsonArray

type _JsonScalar = bool | int | float | str | None


def _plain_scalar(value: object) -> TypeGuard[_JsonScalar]:
    return value is None or type(value) in (bool, int, str) or (type(value) is float and isfinite(value))


def _is_plain_json_object(value: object) -> TypeGuard[CompositionJsonObject]:
    if type(value) is not dict or any(type(key) is not str for key in value):
        return False
    pending: list[tuple[int, Iterator[object]]] = [(id(value), iter(value.values()))]
    active = {id(value)}
    while pending:
        token, iterator = pending[-1]
        try:
            child = next(iterator)
        except StopIteration:
            pending.pop()
            active.remove(token)
            continue
        if _plain_scalar(child):
            continue
        child_token = id(child)
        if child_token in active:
            return False
        if type(child) is dict:
            if any(type(key) is not str for key in child):
                return False
            children = iter(child.values())
        elif type(child) is list:
            children = iter(child)
        else:
            return False
        active.add(child_token)
        pending.append((child_token, children))
    return True


def admit_composition_json_object(value: object, field: str) -> CompositionJsonObject:
    """Return the same exact object after proving its JSON shape, unchanged."""
    if type(value) is not dict or any(type(key) is not str for key in value):
        raise ValueError(f"{field} must be an object with text keys")
    if not _is_plain_json_object(value):
        raise ValueError(f"{field} must contain only finite JSON values and text object keys")
    return value


@dataclass(slots=True)
class _ObjectProjection:
    token: int
    children: Iterator[tuple[object, object]]
    output: CompositionJsonObject


@dataclass(slots=True)
class _ArrayProjection:
    token: int
    children: Iterator[object]
    output: list[JsonValue]


def _project_json(value: object, field: str, *, frozen_authority: bool) -> JsonValue:
    if _plain_scalar(value):
        return value

    def container(item: object) -> _ObjectProjection | _ArrayProjection:
        if type(item) is MappingProxyType or (not frozen_authority and type(item) is dict):
            return _ObjectProjection(id(item), iter(item.items()), {})
        if type(item) is FrozenJsonArray or (not frozen_authority and (type(item) is list or type(item) is tuple)):
            return _ArrayProjection(id(item), iter(item), [])
        raise ValueError(f"{field} must contain only finite JSON values and text object keys")

    root = container(value)
    pending = [root]
    active = {root.token}

    def project_child(item: object) -> JsonValue:
        if _plain_scalar(item):
            return item
        child = container(item)
        if child.token in active:
            raise ValueError(f"{field} contains a recursive JSON value")
        active.add(child.token)
        pending.append(child)
        return child.output

    while pending:
        frame = pending[-1]
        if type(frame) is _ObjectProjection:
            try:
                key, item = next(frame.children)
            except StopIteration:
                pending.pop()
                active.remove(frame.token)
                continue
            if type(key) is not str:
                raise ValueError(f"{field} must be an object with text keys")
            frame.output[key] = project_child(item)
        elif type(frame) is _ArrayProjection:
            try:
                item = next(frame.children)
            except StopIteration:
                pending.pop()
                active.remove(frame.token)
                continue
            frame.output.append(project_child(item))
        else:
            raise AssertionError("unknown Composer JSON projection frame")
    return root.output


def _require_projected_object(value: JsonValue, field: str) -> CompositionJsonObject:
    if type(value) is not dict:
        raise ValueError(f"{field} must be an object with text keys")
    return value


def project_composition_json_object(value: object, field: str) -> CompositionJsonObject:
    """Project owned writer configuration or a source object's frozen JSON bag."""
    if type(value) is not dict and type(value) is not MappingProxyType:
        raise ValueError(f"{field} must be an object with text keys")
    return _require_projected_object(_project_json(value, field, frozen_authority=False), field)


def thaw_composition_authority_object(value: MappingProxyType[str, object], field: str) -> CompositionJsonObject:
    """Thaw the exact mapping and tagged-array carriers written by proposal sealing."""
    return _require_projected_object(_project_json(value, field, frozen_authority=True), field)


def thaw_composition_column(value: object, field: str) -> JsonValue:
    """Project a session DTO column frozen from JSON, not arbitrary iterables."""
    return _project_json(value, field, frozen_authority=False)
