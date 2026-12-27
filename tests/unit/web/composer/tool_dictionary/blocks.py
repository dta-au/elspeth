"""A recorded file states every large repeated value once.

Most of a recording is the same draft, the same answer and the same record of it, many times over. The file holds such a
value once in a table, and each place names it. The name is the hash of what the value is, so that it says nothing else.
A text that is JSON itself, as a stored record is, stands there as the JSON that it holds.

Only the recorder and the reader of a file know this form. Whatever judges a run gets the whole values.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from hashlib import sha256
from typing import Any

# Shorter values stand in their place. A name with its line costs about as much as they do.
_LARGE = 200
_BLOCK, _JSON = "$block", "$json"
FORM = 2


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _name(value: Any) -> str | None:
    if type(value) not in (dict, list, str):
        return None
    text = _canonical(value)
    return sha256(text.encode()).hexdigest()[:16] if len(text) >= _LARGE else None


def _held(text: str) -> Any:
    """The object or list that a large text holds, if exactly this text can be made from it again."""
    if len(text) < _LARGE or text[0] not in "{[":
        return None
    try:
        value = json.loads(text)
        return value if _canonical(value) == text else None
    except ValueError:
        return None


def _members(value: Any) -> Iterator[Any]:
    if type(value) is str:
        value = _held(value)
    if type(value) is dict:
        yield from value.values()
    elif type(value) is list:
        yield from value


class _Fold:
    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self._places: Counter[str] = Counter()
        self.blocks: dict[str, Any] = {}
        for call in calls:
            for value in call.values():
                self._count(value)

    def _count(self, value: Any) -> None:
        """How often a value stands in the file, if each larger one that holds it stands there once."""
        name = _name(value)
        if name is not None:
            self._places[name] += 1
            if self._places[name] > 1:
                return
        for member in _members(value):
            self._count(member)

    def put(self, value: Any) -> Any:
        name = _name(value)
        if name is None or self._places[name] < 2:
            return self._inside(value)
        if name not in self.blocks:
            self.blocks[name] = self._inside(value)
        return {_BLOCK: name}

    def _inside(self, value: Any) -> Any:
        if type(value) is str:
            held = _held(value)
            return value if held is None else {_JSON: self._inside(held)}
        if type(value) is dict:
            if value.keys() & {_BLOCK, _JSON}:
                raise ValueError("a recorded value uses a key of the file form")
            return {key: self.put(member) for key, member in value.items()}
        return [self.put(member) for member in value] if type(value) is list else value


def fold(variants: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The variants of one file with names in the place of their repeated values, and the table of those values."""
    folded = _Fold([call for row in variants for call in row["steps"]])
    rows = [{**row, "steps": [{key: folded.put(value) for key, value in call.items()} for call in row["steps"]]} for row in variants]
    return rows, folded.blocks


class _Unfold:
    def __init__(self, blocks: dict[str, Any]) -> None:
        self._blocks = blocks
        self._open: list[str] = []
        self.named: set[str] = set()

    def value(self, stated: Any) -> Any:
        """The whole value. Each place gets a copy of its own, so that a change of one reaches no other."""
        if type(stated) is list:
            return [self.value(member) for member in stated]
        if type(stated) is not dict:
            return stated
        if stated.keys() == {_JSON}:
            return _canonical(self.value(stated[_JSON]))
        if stated.keys() == {_BLOCK}:
            return self._block(stated[_BLOCK])
        return {key: self.value(member) for key, member in stated.items()}

    def _block(self, name: Any) -> Any:
        if type(name) is not str or name not in self._blocks:
            raise ValueError(f"the file names a block that it does not hold: {name}")
        if name in self._open:
            raise ValueError(f"a block of the file holds itself: {name}")
        self._open.append(name)
        whole = self.value(self._blocks[name])
        self._open.pop()
        if name not in self.named and _name(whole) != name:
            raise ValueError(f"the content of a block does not give its name: {name}")
        self.named.add(name)
        return whole


def unfold(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The variants of one file with their whole values. A file has one form alone, the one that ``fold`` gives it."""
    blocks = document["blocks"]
    if type(blocks) is not dict:
        raise ValueError("the file holds its blocks by their names")
    whole = _Unfold(blocks)
    variants = [
        {**row, "steps": [{key: whole.value(value) for key, value in call.items()} for call in row["steps"]]}
        for row in document["variants"]
    ]
    if unnamed := sorted(blocks.keys() - whole.named):
        raise ValueError(f"the file holds blocks that nobody names: {unnamed}")
    if _canonical(fold(variants)) != _canonical((document["variants"], blocks)):
        raise ValueError("the file states a large value twice, or gives a block to one that stands there once")
    return variants
