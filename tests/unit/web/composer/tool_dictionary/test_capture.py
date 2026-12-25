"""Observation lifecycle checks use the index and an isolated checkout."""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest
from scripts.cicd.check_composer_tool_dictionary import main
from scripts.cicd.composer_tool_page import PAGE_PATH

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tool_dictionary.yaml_contracts import WITNESS_ROOT, parse_entry_text
from tests.unit.web.composer.tool_dictionary.capture import audit_observations, write_candidate
from tests.unit.web.composer.tool_dictionary.test_base import _REPLACED_ENTRY, _WITNESS_PATH, _envelope, _git, _repo

_TOOL = ToolId("set_metadata")
_CASE = "empty_patch"
_VARIANT = "direct.default"
_RAW = _envelope(_VARIANT)
_CLAIM = _REPLACED_ENTRY.replace(
    "    cases: []",
    """    cases:
      - id: empty_patch
        recipe: ready
        assertion: metadata_empty_patch
        inputs:
          semantic_json: '{}'
        observation_bindings:
          - case_id: empty_patch
            variant_id: direct.default""",
)


def test_dictionary_command_checks_the_index_and_approved_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = Path(__file__).resolve().parents[5]
    repo, _ = _repo(tmp_path, baseline=None)
    config = Path("config/cicd")
    shutil.copytree(root / config / "composer-tool-contracts", repo / config / "composer-tool-contracts")
    shutil.copyfile(root / config / "composer-tool-contract-backlog.yaml", repo / config / "composer-tool-contract-backlog.yaml")
    if (root / WITNESS_ROOT).exists():
        shutil.copytree(root / WITNESS_ROOT, repo / WITNESS_ROOT)
    # The claims cite Composer modules and tests, and the check reads both in the same checkout.
    composer = Path("src/elspeth/web/composer")
    shutil.copytree(root / composer, repo / composer, ignore=shutil.ignore_patterns("__pycache__"))
    texts = [entry.read_text(encoding="utf-8") for entry in (root / config / "composer-tool-contracts").rglob("*.yaml")]
    tests = {path for text in texts for path in re.findall(r"tests/[\w/]+\.py", text)}
    modules = {f"src/{name.replace('.', '/')}.py" for text in texts for name in re.findall(r"module: (elspeth\.[\w.]+)", text)}
    for cited in sorted(tests | modules):
        (repo / cited).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / cited, repo / cited)
    public = repo / PAGE_PATH
    public.parent.mkdir(parents=True)
    shutil.copyfile(root / PAGE_PATH, public)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    # Reviewed claims name the placeholder that they replaced, so that the base has to hold the dictionary.
    _git(repo, "add", "--", str(config))
    _git(repo, "commit", "-qm", "reviewed claims")
    args = ["--root", str(repo), "--dictionary-base", _git(repo, "rev-parse", "HEAD")]
    assert main(args) == 0
    capsys.readouterr()
    reviewed = public.read_text(encoding="utf-8")
    public.write_text(reviewed.replace("| `set_metadata` |", "| `set_metadata_old` |"), encoding="utf-8")
    assert main(args) == 1
    assert "differs from the live tools" in capsys.readouterr().err
    assert main([*args, "--write-page"]) == 0
    assert public.read_text(encoding="utf-8") == reviewed
    candidate = write_candidate(repo, _TOOL, _CASE, _RAW)
    _git(repo, "add", "-f", "--", str(candidate))
    assert main(args) == 1
    assert "tracked candidate" in capsys.readouterr().err
    _git(repo, "rm", "--cached", "--", str(candidate))
    orphan = repo / WITNESS_ROOT / _TOOL.value / "orphan.json"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(_envelope(_VARIANT, case_id="orphan"))
    assert main(args) == 1
    assert "orphan" in capsys.readouterr().err
    orphan.unlink()
    assert main(args) == 0
    shared = repo / config / "composer-tool-contracts/shared.yaml"
    shared.write_text(shared.read_text(encoding="utf-8").replace("Web sends feedback.", "Web sends no feedback."), encoding="utf-8")
    capsys.readouterr()
    assert main(args) == 1
    assert "shared claim meaning changed" in capsys.readouterr().err


def test_candidates_are_exclusive_and_never_approved_by_the_writer(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    target = write_candidate(repo, _TOOL, _CASE, _RAW)
    assert (
        target.relative_to(repo / ".claude/lanes/composer-tool-contracts/candidates").as_posix()
        == "set_metadata/empty_patch.candidate.json"
    )
    assert target.read_bytes() == _RAW
    assert not (repo / _WITNESS_PATH).exists()
    with pytest.raises(FileExistsError):
        write_candidate(repo, _TOOL, _CASE, _envelope("other"))
    assert target.read_bytes() == _RAW
    assert not audit_observations(repo, ())
    _git(repo, "add", "-f", "--", str(target))
    target.unlink()
    with pytest.raises(ValueError, match="tracked candidate"):
        audit_observations(repo, ())


def test_candidates_cannot_write_approved_bytes_through_an_alias(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    approved = repo / WITNESS_ROOT
    approved.mkdir(parents=True)
    scratch = repo / ".claude/lanes/composer-tool-contracts"
    scratch.mkdir(parents=True)
    (scratch / "candidates").symlink_to(approved, target_is_directory=True)
    with pytest.raises(ValueError, match="candidate"):
        write_candidate(repo, _TOOL, _CASE, _RAW)
    assert not list(approved.iterdir())


@pytest.mark.parametrize("case_id", ("../observed/set_metadata/empty_patch", "other/case", "/absolute", "..", ""))
def test_capture_refuses_non_local_case_id(tmp_path: Path, case_id: str) -> None:
    with pytest.raises(ValueError):
        write_candidate(tmp_path, _TOOL, case_id, _envelope(_VARIANT, case_id=case_id))
    assert not list(tmp_path.iterdir())


def test_inventory_joins_every_approved_variant_to_a_real_binding(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, entry_text=_CLAIM, witness=_RAW)
    entries = (parse_entry_text(_CLAIM, _TOOL.value),)
    assert audit_observations(repo, entries) == {ObservationRef(_TOOL, _CASE, _VARIANT)}
    with pytest.raises(ValueError, match="orphan"):
        audit_observations(repo, ())
    path = repo / _WITNESS_PATH
    path.write_bytes(_envelope(_VARIANT, "extra"))
    with pytest.raises(ValueError, match="orphan"):
        audit_observations(repo, entries)
    path.write_bytes(_envelope(_VARIANT, _VARIANT))
    with pytest.raises(ValueError, match="duplicate"):
        audit_observations(repo, entries)
    path.write_bytes(_envelope(_VARIANT, case_id="substituted"))
    with pytest.raises(ValueError, match="identity"):
        audit_observations(repo, entries)
    path.unlink()
    with pytest.raises(ValueError, match="missing"):
        audit_observations(repo, entries)


def test_wrong_candidate_envelope_creates_nothing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="identity"):
        write_candidate(tmp_path, _TOOL, _CASE, _envelope(_VARIANT, tool="list_sources"))
    assert not list(tmp_path.iterdir())


def test_renamed_candidate_location_is_still_rejected(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    staged = repo / "sample.candidate.json"
    staged.write_bytes(_RAW)
    _git(repo, "add", "--", str(staged))
    with pytest.raises(ValueError, match="tracked candidate"):
        audit_observations(repo, ())
