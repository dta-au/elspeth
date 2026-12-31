"""Run an independent CLI worker against a recovery fixture's SQLite store."""

import os
import subprocess
import sys
from pathlib import Path


def start_cli_joiner(root: Path, run_id: str, *, module: str = "elspeth.cli") -> subprocess.Popen[bytes]:
    """Start a joiner and leave its output available while the leader observes it."""
    with (root / "join.log").open("wb") as stream:
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                module,
                "join",
                run_id,
                "-s",
                str(root / "settings.yaml"),
                "-d",
                str(root / "audit.db"),
                "-f",
                "json",
            ],
            stdout=stream,
            stderr=subprocess.STDOUT,
            env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True", "TEST_JOIN_MARKERS": str(root)},
        )
