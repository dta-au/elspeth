"""A gate of a Web pipeline has to say where a row goes when no route can be chosen for it.

A saved draft whose gate does not say it opens, shows what is missing and does
not run. With ``on_error`` the same draft runs, and only the row that fails
goes there. Through the real routes, preflight, source and engine.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from elspeth.web.composer.state import NodeSpec
from tests.helpers.source_check_run import SourceRunOutcome, validate_and_run

#: The condition, its routes, a value it can judge and one it cannot.
_FAILURES = {
    "index": ("row['n'][0] == 'a'", ("true", "false"), "abc", ""),
    "division": ("10 / row['n'] > 1", ("true", "false"), 2, 0),
    "unknown_route": ("row['n']", ("a", "b"), "a", "zzz"),
    "null_route": ("row['n']", ("a", "b"), "a", None),
}


async def _run(tmp_path: Path, kind: str, failing: int, on_error: str | None) -> SourceRunOutcome:
    condition, labels, good, bad = _FAILURES[kind]
    gate = NodeSpec(
        id="check",
        node_type="gate",
        plugin=None,
        input="rows",
        on_success=None,
        on_error=on_error,
        options={},
        condition=condition,
        routes=dict.fromkeys(labels, "good"),
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    rows = [{"id": number, "n": bad if number == failing else good} for number in (1, 2, 3)]
    return await validate_and_run(
        tmp_path,
        "".join(json.dumps(row) + "\n" for row in rows).encode(),
        plugin="json",
        filename="rows.jsonl",
        mime_type="application/x-jsonlines",
        options={"format": "jsonl"},
        nodes=(gate,),
        output_names=("good", "bad") if on_error == "bad" else ("good",),
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_saved_draft_whose_gate_does_not_say_it_shows_what_to_write_and_does_not_run(tmp_path: Path) -> None:
    outcome = await _run(tmp_path, "division", 2, None)

    assert outcome.validation["is_valid"] is False
    messages = [error["message"] for error in outcome.validation["errors"]]
    [said] = [message for message in messages if "on_error" in message]
    assert "'check'" in said and "sink name" in said and "'discard'" in said
    assert outcome.execute_status != 202
    assert outcome.run is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("on_error", ["discard", "bad"])
@pytest.mark.parametrize("failing", [1, 3], ids=["first", "last"])
@pytest.mark.parametrize("kind", _FAILURES)
async def test_only_the_row_that_fails_goes_where_on_error_says(tmp_path: Path, kind: str, failing: int, on_error: str) -> None:
    outcome = await _run(tmp_path, kind, failing, on_error)

    assert outcome.validation["is_valid"] is True, outcome.validation["errors"]
    assert outcome.run is not None
    assert outcome.run["status"] == "completed_with_failures"
    assert outcome.values("good", "id") == [str(number) for number in (1, 2, 3) if number != failing]
    assert outcome.values("bad", "id") == ([str(failing)] if on_error == "bad" else [])
