"""The flight board template of the maintainer's integration book builds, and refuses data that would be wrong."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

BOARD = Path(__file__).resolve().parents[3] / "docs" / "maintainer" / "flight-board"
DAY, CLOCK = "2027-01-31", "14:00"


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flight_board_builder", BOARD / "build_board.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILDER = _builder()


@pytest.fixture
def data() -> dict[str, Any]:
    """The empty data file with one package in the building stage."""
    board: dict[str, Any] = json.loads((BOARD / "board.json").read_text(encoding="utf-8"))
    board["packages"] = [
        {"id": "ONE", "name": "First", "group": 0, "kind": "core", "stage": "bld", "since": "2027-01-31 12:00", "note": "In work."}
    ]
    board["written_for"] = "planned 1, started 1, active 1, holding 0, landed 0, released 0"
    return board


def test_the_empty_data_file_builds() -> None:
    page, state = BUILDER.build(json.loads((BOARD / "board.json").read_text(encoding="utf-8")), DAY, CLOCK)
    assert state.startswith("planned 0,")
    assert "{{" not in page


def test_a_package_reaches_the_page_with_its_time_in_the_stage(data: dict[str, Any]) -> None:
    page, _ = BUILDER.build(data, DAY, CLOCK)
    assert '["ONE", "First", "bld", "", 0, "In work.", 0, "", "2 h", "core"]' in page


def test_texts_written_for_another_state_are_refused(data: dict[str, Any]) -> None:
    data["packages"][0].update(stage="psh", since="")
    with pytest.raises(BUILDER.Refused, match="Read headline"):
        BUILDER.build(data, DAY, CLOCK)


def test_more_packages_than_places_are_refused(data: dict[str, Any]) -> None:
    data["packages"] = [dict(copy.deepcopy(data["packages"][0]), id=f"P{number}") for number in range(6)]
    data["written_for"] = "planned 6, started 6, active 6, holding 0, landed 0, released 0"
    with pytest.raises(BUILDER.Refused, match="the limit is 5"):
        BUILDER.build(data, DAY, CLOCK)


@pytest.mark.parametrize(
    "text",
    ["see /" + "home/someone/notes", "in .claude" + "/lanes", "done on 3 March", "a <b>bold</b> word", "the Blue House project"],
)
def test_text_that_must_not_reach_the_page_is_refused(data: dict[str, Any], text: str) -> None:
    data["packages"][0]["note"] = text
    with pytest.raises(BUILDER.Refused, match=r"packages\[1\]\.note"):
        BUILDER.build(data, DAY, CLOCK, ["blue house"])


@pytest.mark.parametrize(("field", "value"), [("since", ""), ("stage", "air"), ("kind", "extra"), ("group", 7)])
def test_a_wrong_field_is_refused(data: dict[str, Any], field: str, value: object) -> None:
    data["packages"][0][field] = value
    with pytest.raises(BUILDER.Refused, match="ONE"):
        BUILDER.build(data, DAY, CLOCK)
