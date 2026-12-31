"""Run shipped examples one after the other in one checkout, as a reader does."""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _run(checkout: Path, example: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "elspeth.cli", "run", "--settings", f"examples/{example}/settings.yaml", "--execute"],
        cwd=checkout,
        env=dict(os.environ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"{example}\n{result.stdout}{result.stderr}"


def _row_count(path: Path) -> int:
    with path.open(newline="", encoding="utf-8") as handle:
        return len(list(csv.DictReader(handle)))


def test_two_examples_and_a_reset_share_one_checkout(example_pipeline_dir: Path, tmp_path: Path) -> None:
    for example in ("threshold_gate", "boolean_routing"):
        shutil.copytree(
            example_pipeline_dir / example,
            tmp_path / "examples" / example,
            ignore=shutil.ignore_patterns("runs", "output"),
        )
    reset = tmp_path / "examples" / "reset.sh"
    shutil.copy(example_pipeline_dir / "reset.sh", reset)

    _run(tmp_path, "threshold_gate")
    _run(tmp_path, "boolean_routing")
    subprocess.run(["bash", str(reset)], check=True, capture_output=True)
    _run(tmp_path, "threshold_gate")

    output = tmp_path / "examples" / "threshold_gate" / "output"
    assert sum(_row_count(path) for path in output.glob("*.csv")) == 8
    assert (tmp_path / "examples" / "threshold_gate" / "runs" / "payloads").is_dir()
    assert not (tmp_path / ".elspeth").exists()
