"""The form of a recorded file. What is written reads back as it was, and a file has no second form."""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from typing import Any

import pytest

from tests.unit.web.composer.tool_dictionary.blocks import fold, unfold


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_STEP = {"id": "step", "note": "ä " * 120}
_DRAFT = {"name": "Orders", "nodes": [_STEP]}
_OTHER = {"name": "Returns", "nodes": [_STEP]}
_ANSWER = {"data": "x" * 300, "draft": _DRAFT}
_VARIANTS = [
    {
        "variant_id": "one",
        "steps": [
            {"state": {"before": _DRAFT, "after": _OTHER}, "record": _text({"answer": _text(_ANSWER), "id": "call_1"})},
            {"state": {"before": _OTHER, "after": _OTHER}, "record": _text(_ANSWER), "spaced": json.dumps(_ANSWER, indent=1)},
        ],
    },
    {"variant_id": "two", "steps": [{"answer": _ANSWER, "alone": "y" * 400, "short": ["a", "a"], "number": 1.0, "nothing": None}]},
]


def _document() -> dict[str, Any]:
    rows, blocks = fold(deepcopy(_VARIANTS))
    return {"variants": rows, "blocks": blocks}


def _name_of(value: Any) -> str:
    return sha256(_text(value).encode()).hexdigest()[:16]


def test_what_is_written_reads_back_as_it_was() -> None:
    document = _document()
    # Also the kind of a number, the order of a list and each character of a text that is JSON itself.
    assert _text(unfold(json.loads(json.dumps(document)))) == _text(_VARIANTS)
    assert type(unfold(document)[1]["steps"][0]["number"]) is float


def test_each_large_repeated_value_stands_once_and_a_single_one_in_its_place() -> None:
    document = _document()
    # The two drafts hold the same step. The answer stands as a text in two records, and its parts once more by themselves.
    repeated = ([_STEP], _DRAFT, _OTHER, _ANSWER["data"], _text(_ANSWER))
    assert document["blocks"].keys() == {_name_of(value) for value in repeated}
    whole = json.dumps(document, ensure_ascii=False)
    assert whole.count(_STEP["note"]) == 1 and whole.count("y" * 400) == 1
    assert document["variants"][1]["steps"][0]["alone"] == "y" * 400
    assert document["variants"][1]["steps"][0]["short"] == ["a", "a"]
    # Such a text cannot be made again from what it holds, so that it stays a text.
    assert document["variants"][0]["steps"][1]["spaced"] == json.dumps(_ANSWER, indent=1)


def test_two_places_of_one_block_are_two_values() -> None:
    first, second = unfold(_document())[0]["steps"]
    second["state"]["after"]["nodes"][0]["id"] = "another"
    assert second["state"]["before"] == first["state"]["after"] == _OTHER


def _of(value: Any) -> dict[str, str]:
    return {"$block": _name_of(value)}


def _lost(document: dict[str, Any]) -> None:
    del document["blocks"][_name_of(_OTHER)]


def _unnamed(document: dict[str, Any]) -> None:
    document["blocks"][_name_of("z" * 300)] = "z" * 300


def _changed(document: dict[str, Any]) -> None:
    document["blocks"][_name_of(_OTHER)]["name"] = "Refunds"


def _twice(document: dict[str, Any]) -> None:
    document["variants"][0]["steps"][0]["state"]["after"] = document["blocks"][_name_of(_OTHER)]


def _under_two_names(document: dict[str, Any]) -> None:
    document["blocks"]["0" * 16] = document["blocks"][_name_of(_OTHER)]
    document["variants"][0]["steps"][0]["state"]["after"] = {"$block": "0" * 16}


def _single(document: dict[str, Any]) -> None:
    document["blocks"][_name_of("y" * 400)] = "y" * 400
    document["variants"][1]["steps"][0]["alone"] = _of("y" * 400)


def _in_itself(document: dict[str, Any]) -> None:
    document["blocks"][_name_of(_OTHER)]["name"] = _of(_OTHER)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (_lost, f"names a block that it does not hold: {_name_of(_OTHER)}"),
        (_unnamed, rf"holds blocks that nobody names: \['{_name_of('z' * 300)}'\]"),
        (_changed, f"content of a block does not give its name: {_name_of(_OTHER)}"),
        (_twice, "states a large value twice"),
        (_under_two_names, "content of a block does not give its name: 0000000000000000"),
        (_single, "gives a block to one that stands there once"),
        (_in_itself, f"holds itself: {_name_of(_OTHER)}"),
        (lambda document: document.update(blocks=[]), "holds its blocks by their names"),
    ],
    ids=["no-block", "nobody-names-it", "another-content", "stated-twice", "two-names", "stands-once", "in-itself", "no-table"],
)
def test_a_file_that_is_not_in_its_one_form_is_refused(change: Callable[[dict[str, Any]], None], said: str) -> None:
    document = _document()
    change(document)
    with pytest.raises(ValueError, match=said):
        unfold(document)


@pytest.mark.parametrize("key", ["$block", "$json"])
def test_a_recorded_value_with_a_key_of_the_form_is_refused(key: str) -> None:
    with pytest.raises(ValueError, match="uses a key of the file form"):
        fold([{"variant_id": "one", "steps": [{"answer": {"deep": [{key: "0" * 16}]}}]}])


_LONG = "x" * 300


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"n": 1, "long": _LONG}, {"n": 1.0, "long": _LONG}),
        ({"n": 1, "long": _LONG}, {"n": True, "long": _LONG}),
        ({"n": 0.0, "long": _LONG}, {"n": -0.0, "long": _LONG}),
        ([1, 2, _LONG], [2, 1, _LONG]),
        ({"n": None, "long": _LONG}, {"long": _LONG}),
        (f'{{"a":1,"long":"{_LONG}"}}', f'{{"long":"{_LONG}","a":1}}'),
        (f'{{"a":1,"long":"{_LONG}"}}', f'{{"a":1.0,"long":"{_LONG}"}}'),
        (f'{{"a":100.0,"long":"{_LONG}"}}', f'{{"a":1e2,"long":"{_LONG}"}}'),
        (f'{{"a":1,"long":"{_LONG}"}}', f'{{"a":0,"a":1,"long":"{_LONG}"}}'),
        (f'{{"a":1,"long":"{_LONG}"}}', f'{{"a": 1,"long":"{_LONG}"}}'),
        (f'{{"a":"ä","long":"{_LONG}"}}', f'{{"a":"\\u00e4","long":"{_LONG}"}}'),
        (f'{{"a":1,"long":"{_LONG}"}}', {"a": 1, "long": _LONG}),
    ],
    ids=[
        "float",
        "true",
        "negative-zero",
        "order-of-a-list",
        "key-left-out",
        "text-key-order",
        "text-float",
        "text-exponent",
        "text-doubled-key",
        "text-space",
        "text-escape",
        "text-and-object",
    ],
)
def test_two_values_that_differ_never_share_a_block(one: Any, other: Any) -> None:
    """Each stands twice, so that both would go into the table. Python takes some of these pairs for equal."""
    variants = [{"variant_id": "one", "steps": [{"a": one, "b": other, "c": one, "d": other}]}]
    rows, blocks = fold(deepcopy(variants))
    (call,) = rows[0]["steps"]
    assert call["a"] == call["c"] and call["b"] == call["d"] and call["a"] != call["b"]
    (again,) = unfold(json.loads(json.dumps({"variants": rows, "blocks": blocks})))[0]["steps"]
    assert list(map(repr, again.values())) == list(map(repr, (one, other, one, other)))
