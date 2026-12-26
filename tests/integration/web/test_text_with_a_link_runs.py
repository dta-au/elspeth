"""A text file with a link in it runs, whether or not a step fetches the page behind the link."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers.source_check_run import validate_and_run


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(
            ["Please summarise this ticket.", "The customer says https://example.com/help was confusing.", "It was closed."],
            id="a link in a sentence",
        ),
        pytest.param(["https://example.com/a"], id="one address"),
        pytest.param(["https://example.com/a", "https://example.com/b"], id="a list of addresses"),
    ],
)
async def test_text_with_a_link_runs_without_a_step_that_fetches_it(tmp_path: Path, lines: list[str]) -> None:
    """Nothing in the run fails for want of a fetch: each line of the file is a row, as for any other text."""
    outcome = await validate_and_run(
        tmp_path,
        "".join(f"{line}\n" for line in lines).encode(),
        plugin="text",
        filename="notes.txt",
        mime_type="text/plain",
        options={"column": "line"},
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.outputs == {"rows": [{"line": line} for line in lines]}
