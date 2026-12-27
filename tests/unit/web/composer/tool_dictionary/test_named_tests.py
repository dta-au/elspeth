"""Pytest runs every test that a claim names. The checker reads their source, and here pytest itself is asked.

A test that skips itself in its body is collected all the same. Only a reader of the test can notice that.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from elspeth.web.composer.tool_dictionary.yaml_contracts import NAMED_TEST
from tests.unit.web.composer.tool_dictionary import collected_tests
from tests.unit.web.composer.tool_dictionary.binder import BYTE_TEST, FRAMING_TESTS, GUARDS
from tests.unit.web.composer.tool_dictionary.evidence import WITNESS_ROOT
from tests.unit.web.composer.tool_dictionary.test_handler_success import HANDLERS, handler_node

_REPO = Path(__file__).parents[5]
_FRAMING = f"{FRAMING_TESTS}::test_identifiable_framing"


def _collected(root: Path, *files: str) -> dict[str, list[list[str]]]:
    """What pytest would run of these files in the default selection: for each test the marks that keep its items from a proof."""
    plugin = collected_tests.__name__
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", "-p", "no:cacheprovider", "-p", plugin]
    done = subprocess.run([*command, "--rootdir", str(root), *files], cwd=_REPO, capture_output=True, text=True, check=False)
    rows = [line for line in done.stdout.splitlines() if line.startswith(collected_tests.LINE)]
    assert len(rows) == 1, f"exit {done.returncode}: {done.stdout[-2000:]}{done.stderr[-2000:]}"
    found: dict[str, list[list[str]]] = {}
    for item in json.loads(rows[0].removeprefix(collected_tests.LINE)):
        found.setdefault(item["id"].partition("[")[0], []).append(item["marks"])
        if "[" in item["id"]:
            found.setdefault(item["id"], []).append(item["marks"])
    return found


def _not_run(found: dict[str, list[list[str]]], names: set[str]) -> set[str]:
    return {name for name in names if name not in found or all(found[name])}


def test_pytest_runs_every_test_that_the_dictionary_names() -> None:
    texts = [path.read_text(encoding="utf-8") for path in (_REPO / "config/cicd/composer-tool-contracts").glob("*.yaml")]
    named = {name for text in texts for name in NAMED_TEST.findall(text)} | {*GUARDS, _FRAMING}
    named.update(handler_node(entry) for entry in HANDLERS)
    found = _collected(_REPO, *sorted({name.partition("::")[0] for name in named}))
    assert not _not_run(found, named)
    # One for each approved file, or a file is held to nothing.
    approved = list((_REPO / WITNESS_ROOT).glob("*/*.json"))
    assert approved and found[BYTE_TEST] == [[]] * len(approved)


@pytest.mark.parametrize(
    ("source", "runs"),
    [
        ("def test_named(): ...\n", True),
        ("@pytest.mark.parametrize('x', [1, pytest.param(2, marks=pytest.mark.skip)])\ndef test_named(x): ...\n", True),
        ("pytest.importorskip('a_module_that_is_not_installed')\ndef test_named(): ...\n", False),
        ("def test_named(): ...\ndel test_named\n", False),
        ("later = pytest.mark.skip(reason='x')\n@later\ndef test_named(): ...\n", False),
        ("slow = pytest.mark.slow\n@slow\ndef test_named(): ...\n", False),
        ("@pytest.mark.parametrize('x', [])\ndef test_named(x): ...\n", False),
    ],
    ids=["plain", "one-parameter-skipped", "module-skips-itself", "deleted", "renamed-mark", "deselected", "no-parameter"],
)
def test_a_test_that_pytest_does_not_run_is_noticed(tmp_path: Path, source: str, runs: bool) -> None:
    file = tmp_path / "test_sample.py"
    file.write_text(f"import pytest\n\n{source}\n\ndef test_beside(): ...\n", encoding="utf-8")
    found = {
        name.rpartition("::")[2]: marks for name, marks in _collected(tmp_path, "-c", str(_REPO / "pyproject.toml"), str(file)).items()
    }
    assert _not_run(found, {"test_named"}) == (set() if runs else {"test_named"})
