"""G4 named-base controls use only disposable synthetic git repositories."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from scripts.cicd.check_composer_tool_dictionary import compare_named_base

from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, RequirementKind
from elspeth.web.composer.tool_dictionary.yaml_contracts import EntryDocument, InventoryClaim, Replacement, ReviewedClaim

_BACKLOG = b"schema_version: 1\noutstanding:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: qualification.complete\nadditions: []\n"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(("git", "-C", str(repo), *args), capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _repo(tmp_path: Path, *, baseline: bytes | None = _BACKLOG, directory: bool = False) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Fixture")
    path = repo / "config/cicd/composer-tool-contract-backlog.yaml"
    if baseline is not None:
        if directory:
            path.mkdir(parents=True)
            (path / "child").write_text("x", encoding="utf-8")
        else:
            path.parent.mkdir(parents=True)
            path.write_bytes(baseline)
            entry = repo / "config/cicd/composer-tool-contracts/set_metadata.yaml"
            entry.parent.mkdir(parents=True)
            entry.write_text(
                "schema_version: 1\nnamespace: set_metadata\nclaims:\n  - id: qualification.complete\n    kind: inventory\n    ruling: reviewed\n",
                encoding="utf-8",
            )
    (repo / "anchor").write_text("anchor", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "synthetic base")
    base = _git(repo, "rev-parse", "HEAD")
    return repo, base


def test_g4_missing_base(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    with pytest.raises(ValueError, match="base ref unavailable"):
        compare_named_base(repo, "no-such-ref", _BACKLOG, bootstrap=False)


def test_g4_wrong_type_base_backlog(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, directory=True)
    with pytest.raises(ValueError, match="base backlog is not a regular blob"):
        compare_named_base(repo, base, _BACKLOG, bootstrap=False)


def test_g4_unreadable_base_backlog(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=b"\xff\xfe")
    with pytest.raises(ValueError, match="base backlog unreadable"):
        compare_named_base(repo, base, _BACKLOG, bootstrap=False)


def test_g4_false_bootstrap(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    with pytest.raises(ValueError, match="bootstrap requested but base contains backlog"):
        compare_named_base(repo, base, _BACKLOG, bootstrap=True)


def test_g4_proven_bootstrap(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None)
    comparison = compare_named_base(repo, base, _BACKLOG, bootstrap=True)
    assert comparison.bootstrap is True


def test_g4_swap_backlog_name_same_count(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(b"set_metadata", b"list_sources")
    with pytest.raises(ValueError, match=r"backlog members changed: added.*list_sources.*removed.*set_metadata"):
        compare_named_base(repo, base, changed, bootstrap=False)


def test_g4_unreviewed_addition(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    added = _BACKLOG.replace(
        b"additions: []",
        b"  - tool: list_sources\n    claim:\n      namespace: list_sources\n      claim_id: qualification.complete\nadditions: []",
    )
    with pytest.raises(ValueError, match="unreviewed backlog additions"):
        compare_named_base(repo, base, added, bootstrap=False)


def test_g4_script_requires_base_argument() -> None:
    result = subprocess.run(
        (sys.executable, "-m", "scripts.cicd.check_composer_tool_dictionary"), capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "--dictionary-base" in result.stderr


def test_g4_reviewed_replacement_retains_old_base_identity(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(b"qualification.complete", b"effects.empty_patch")
    claim = ReviewedClaim(
        "effects.empty_patch",
        RequirementKind.EFFECTS,
        "Preserve equal content.",
        "reviewed",
        PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")),
        "metadata_empty_patch",
        (Replacement(ClaimRef(ToolId("set_metadata"), "qualification.complete")),),
        (),
        (),
    )
    current = (EntryDocument(ToolId("set_metadata"), (claim,)),)
    comparison = compare_named_base(repo, base, changed, bootstrap=False, current_entries=current)
    assert comparison.added == frozenset({"set_metadata/effects.empty_patch"})
    assert comparison.removed == frozenset({"set_metadata/qualification.complete"})


def test_g4_replacement_requires_old_base_identity(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(b"qualification.complete", b"effects.empty_patch")
    claim = ReviewedClaim(
        "effects.empty_patch",
        RequirementKind.EFFECTS,
        "Preserve equal content.",
        "reviewed",
        PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")),
        "metadata_empty_patch",
        (Replacement(ClaimRef(ToolId("set_metadata"), "qualification.missing")),),
        (),
        (),
    )
    with pytest.raises(ValueError, match="replacement must pair a removed base claim"):
        compare_named_base(repo, base, changed, bootstrap=False, current_entries=(EntryDocument(ToolId("set_metadata"), (claim,)),))


def test_g4_stale_addition_note(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(
        b"additions: []",
        b"additions:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: qualification.complete\n    reason: already present\n    ruling: reviewed",
    )
    with pytest.raises(ValueError, match="unreviewed backlog additions"):
        compare_named_base(repo, base, changed, bootstrap=False)


def test_g4_reviewed_addition_exact_scope(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(
        b"additions: []",
        b"  - tool: list_sources\n    claim:\n      namespace: list_sources\n      claim_id: qualification.complete\n"
        b"additions:\n  - tool: list_sources\n    claim:\n      namespace: list_sources\n"
        b"      claim_id: qualification.complete\n    reason: New reviewed inventory obligation.\n    ruling: reviewed",
    )
    comparison = compare_named_base(repo, base, changed, bootstrap=False)
    assert comparison.added == frozenset({"list_sources/qualification.complete"})


_CARRIED_NOTE = _BACKLOG.replace(
    b"additions: []",
    b"additions:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n"
    b"      claim_id: qualification.complete\n    reason: Original reviewed reason.\n    ruling: reviewed",
)


def test_g4_carried_addition_note_cannot_disappear(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_CARRIED_NOTE)
    with pytest.raises(ValueError, match="carried addition note removed"):
        compare_named_base(repo, base, _BACKLOG, bootstrap=False)


def test_g4_carried_addition_note_cannot_change_meaning(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_CARRIED_NOTE)
    changed = _CARRIED_NOTE.replace(b"Original reviewed reason.", b"Altered reason.")
    with pytest.raises(ValueError, match="carried addition note changed"):
        compare_named_base(repo, base, changed, bootstrap=False)


def test_g4_claim_identity_laundering(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    entry = EntryDocument(ToolId("set_metadata"), (InventoryClaim("qualification.complete", "changed meaning"),))
    with pytest.raises(ValueError, match="claim meaning changed"):
        compare_named_base(repo, base, _BACKLOG, bootstrap=False, current_entries=(entry,))
