"""Source-boundary semantics in the Composer training surfaces."""

from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[3]
_REJECTED_ROWS = (
    "Source validation uses its configured failure route so other rows can continue. "
    "That includes a row without a column that you promised on a data-contract card."
)


@pytest.mark.parametrize(
    "relative_path",
    (
        "docs/guides/composer-training-one-hour.md",
        "docs/guides/composer-training-one-hour-slides.html",
    ),
)
def test_training_says_that_a_row_without_a_promised_column_costs_only_itself(relative_path: str) -> None:
    text = " ".join((_ROOT / relative_path).read_text(encoding="utf-8").split())

    assert _REJECTED_ROWS in text
    assert "Auto-apply on" in text
    assert "Approval required" in text
    assert "Transforms step" not in text
    assert "Classify step · prompt" in text
    assert "guided" not in text.lower()
    assert "freeform" in text.lower()
