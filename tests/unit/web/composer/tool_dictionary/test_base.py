"""G4 named-base controls use only disposable synthetic git repositories."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from scripts.cicd.check_composer_tool_dictionary import compare_named_base

from elspeth.web.composer.tool_dictionary.checker import BacklogMismatch, RegistrarSnapshot, check_inventory
from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, RequirementKind
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    EntryDocument,
    InventoryClaim,
    Replacement,
    ReviewedClaim,
    parse_backlog_text,
    parse_entry,
    parse_entry_text,
)
from elspeth.web.composer.tools.declarations import ToolKind
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_BACKLOG = b"schema_version: 1\noutstanding:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: qualification.complete\nadditions: []\n"
_REPLACED_BACKLOG = _BACKLOG.replace(b"qualification.complete", b"effects.empty_patch")
_REPLACED_ENTRY = (
    "schema_version: 1\nnamespace: set_metadata\nclaims:\n"
    "  - id: effects.empty_patch\n    kind: effects\n    ruling: reviewed\n"
    "    rule: Preserve equal content.\n"
    "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n"
    "      qualname: get_tool_definitions\n"
    "    assertion: metadata_empty_patch\n"
    "    replaces:\n      - namespace: set_metadata\n        claim_id: qualification.complete\n"
    "    cases: []\n"
)
_EXCEPTION = (
    "    exceptions:\n      - id: observed_mismatch\n        witness_case: empty_patch\n"
    "        witness_variants: [direct.default]\n        witness_assertion: mismatch\n"
    "        retirement_assertion: repaired\n        retirement_condition: Verify repaired call.\n"
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(("git", "-C", str(repo), *args), capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _repo(
    tmp_path: Path,
    *,
    baseline: bytes | None = _BACKLOG,
    directory: bool = False,
    checker: bytes | None = b"# synthetic G4 checker\n",
    checker_directory: bool = False,
    entry_text: str | None = None,
    base_witness: bool = False,
) -> tuple[Path, str]:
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
                entry_text
                or "schema_version: 1\nnamespace: set_metadata\nclaims:\n  - id: qualification.complete\n    kind: inventory\n    ruling: reviewed\n",
                encoding="utf-8",
            )
    if base_witness:
        witness = repo / "tests/fixtures/composer_tool_contracts/observed/set_metadata/empty_patch.json"
        witness.parent.mkdir(parents=True)
        witness.write_text("{}", encoding="utf-8")
    (repo / "anchor").write_text("anchor", encoding="utf-8")
    if checker is not None:
        checker_path = repo / "scripts/cicd/check_composer_tool_dictionary.py"
        checker_path.parent.mkdir(parents=True)
        if checker_directory:
            checker_path.mkdir()
            (checker_path / "child").write_text("x", encoding="utf-8")
        else:
            checker_path.write_bytes(checker)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "synthetic base")
    base = _git(repo, "rev-parse", "HEAD")
    return repo, base


def test_g4_missing_base(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    with pytest.raises(ValueError, match="base ref unavailable"):
        compare_named_base(repo, "no-such-ref", _BACKLOG)


def test_g4_wrong_type_base_backlog(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, directory=True)
    with pytest.raises(ValueError, match="base backlog is not a regular blob"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_unreadable_base_backlog(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=b"\xff\xfe")
    with pytest.raises(ValueError, match="base backlog unreadable"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_checker_without_backlog_refuses_bootstrap(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None)
    with pytest.raises(ValueError, match="base has the dictionary checker but no backlog"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_proven_bootstrap(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None, checker=None)
    root = Path(__file__).resolve().parents[5]
    entries_dir = root / "config/cicd/composer-tool-contracts"
    current = tuple(parse_entry(path) for path in sorted(entries_dir.glob("*.yaml")) if path.name != "shared.yaml")
    current_bytes = (root / "config/cicd/composer-tool-contract-backlog.yaml").read_bytes()
    backlog = parse_backlog_text(current_bytes.decode("utf-8"))
    records = check_inventory(snapshot_live_registrars(), current, backlog)
    comparison = compare_named_base(repo, base, current_bytes, current_entries=current)
    assert comparison.bootstrap is True
    assert len(records) == len(current)
    assert comparison.added == frozenset(f"{member.tool.value}/{member.claim.claim_id}" for member in backlog.outstanding)


def test_g4_checker_absence_is_the_only_bootstrap_condition(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, checker=None)
    comparison = compare_named_base(repo, base, _BACKLOG)
    assert comparison.bootstrap is True


def test_g4_wrong_type_base_checker(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None, checker_directory=True)
    with pytest.raises(ValueError, match="base dictionary checker is not a regular blob"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_unreadable_base_checker(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None)
    oid = _git(repo, "rev-parse", f"{base}:scripts/cicd/check_composer_tool_dictionary.py")
    (repo / ".git/objects" / oid[:2] / oid[2:]).unlink()
    with pytest.raises(ValueError, match="base dictionary checker unreadable"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_normal_base_rejects_missing_entry_file(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    comparison = compare_named_base(repo, base, _BACKLOG)
    assert comparison.bootstrap is False
    entry_path = repo / "config/cicd/composer-tool-contracts/set_metadata.yaml"
    entry = parse_entry(entry_path)
    owner = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"))
    snapshot = RegistrarSnapshot(("set_metadata",), (), (), (), (ToolKind.MUTATION,), (), (), (), (), (), (owner, owner, owner, owner))
    assert len(check_inventory(snapshot, (entry,), parse_backlog_text(_BACKLOG.decode("utf-8")))) == 1
    entry_path.unlink()
    entries = tuple(parse_entry(path) for path in entry_path.parent.glob("*.yaml"))
    with pytest.raises(ValueError, match="missing entries: \\['set_metadata'\\]"):
        check_inventory(snapshot, entries, parse_backlog_text(_BACKLOG.decode("utf-8")))


def test_g4_swap_backlog_name_same_count(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(b"set_metadata", b"list_sources")
    with pytest.raises(ValueError, match=r"backlog members changed: added.*list_sources.*removed.*set_metadata"):
        compare_named_base(repo, base, changed)


def test_g4_unreviewed_addition(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    added = _BACKLOG.replace(
        b"additions: []",
        b"  - tool: list_sources\n    claim:\n      namespace: list_sources\n      claim_id: qualification.complete\nadditions: []",
    )
    with pytest.raises(ValueError, match="unreviewed backlog additions"):
        compare_named_base(repo, base, added)


def test_g4_script_requires_base_argument() -> None:
    result = subprocess.run(
        (sys.executable, "-m", "scripts.cicd.check_composer_tool_dictionary"), capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert "--dictionary-base" in result.stderr


def test_g4_script_rejects_bootstrap_argument() -> None:
    result = subprocess.run(
        (sys.executable, "-m", "scripts.cicd.check_composer_tool_dictionary", "--dictionary-base", "HEAD", "--bootstrap"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "unrecognized arguments: --bootstrap" in result.stderr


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
    comparison = compare_named_base(repo, base, changed, current_entries=current)
    assert comparison.added == frozenset({"set_metadata/effects.empty_patch"})
    assert comparison.removed == frozenset({"set_metadata/qualification.complete"})


def test_g4_carried_replacement_passes_second_base(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=_REPLACED_ENTRY)
    current = parse_entry_text(_REPLACED_ENTRY, "set_metadata")
    comparison = compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))
    assert comparison.added == comparison.removed == frozenset()


def test_g4_modified_carried_replacement_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=_REPLACED_ENTRY)
    changed = parse_entry_text(_REPLACED_ENTRY.replace("qualification.complete", "qualification.other"), "set_metadata")
    with pytest.raises(ValueError, match="claim meaning changed"):
        compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(changed,))


@pytest.mark.parametrize("new_first", [True, False], ids=["new-first", "carried-first"])
@pytest.mark.parametrize("addition_note", [True, False], ids=["with-note", "without-note"])
def test_g4_second_relation_to_carried_old_refused(tmp_path: Path, new_first: bool, addition_note: bool) -> None:
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=_REPLACED_ENTRY)
    new_claim = (
        "  - id: effects.new\n    kind: effects\n    ruling: reviewed\n"
        "    rule: New effect.\n    implementation_owner:\n"
        "      module: elspeth.web.composer.tools._dispatch\n"
        "      qualname: get_tool_definitions\n"
        "    assertion: metadata_new_effect\n"
        "    replaces:\n      - namespace: set_metadata\n"
        "        claim_id: qualification.complete\n    cases: []\n"
    )
    if new_first:
        entry_text = _REPLACED_ENTRY.replace("claims:\n", "claims:\n" + new_claim, 1)
    else:
        entry_text = _REPLACED_ENTRY + new_claim
    current_entry = parse_entry_text(entry_text, "set_metadata")
    current_backlog = _REPLACED_BACKLOG.replace(
        b"additions: []",
        b"  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: effects.new\nadditions: []",
    )
    if addition_note:
        current_backlog = current_backlog.replace(
            b"additions: []",
            b"additions:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n"
            b"      claim_id: effects.new\n    reason: New reviewed effect.\n    ruling: reviewed",
        )
    backlog = parse_backlog_text(current_backlog.decode("utf-8"))
    owner = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"))
    snapshot = RegistrarSnapshot(("set_metadata",), (), (), (), (ToolKind.MUTATION,), (), (), (), (), (), (owner, owner, owner, owner))
    assert len(check_inventory(snapshot, (current_entry,), backlog)) == 1
    # The carried pair stays carried; the second pair names an old claim the base had already retired.
    with pytest.raises(
        ValueError,
        match=r"replacement must pair a removed base claim with an added current claim: "
        r"set_metadata/qualification\.complete -> set_metadata/effects\.new$",
    ):
        compare_named_base(repo, base, current_backlog, current_entries=(current_entry,))


# Replacement cardinality: every (old, new) pair is its own relation, through the real YAML parsers and check_inventory.
_INVENTORY_ROW = "  - id: qualification.complete\n    kind: inventory\n    ruling: reviewed\n"


def _reviewed_row(claim_id: str, *olds: str) -> str:
    row = (
        f"  - id: {claim_id}\n    kind: effects\n    ruling: reviewed\n    rule: Reviewed {claim_id}.\n"
        "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n"
        "      qualname: get_tool_definitions\n"
        f"    assertion: metadata_{claim_id.replace('.', '_')}\n"
    )
    if olds:
        row += "    replaces:\n" + "".join(f"      - namespace: set_metadata\n        claim_id: {old}\n" for old in olds)
    return row + "    cases: []\n"


def _entry_text(*rows: str) -> str:
    return "schema_version: 1\nnamespace: set_metadata\nclaims:\n" + "".join(rows)


def _backlog_bytes(*claim_ids: str) -> bytes:
    rows = "".join(
        f"  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: {claim_id}\n" for claim_id in claim_ids
    )
    return f"schema_version: 1\noutstanding:\n{rows}additions: []\n".encode()


def _inventoried(entry_text: str, backlog: bytes) -> EntryDocument:
    """Parse the current entry and prove it passes the exact inventory before the base comparison."""
    entry = parse_entry_text(entry_text, "set_metadata")
    owner = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"))
    snapshot = RegistrarSnapshot(("set_metadata",), (), (), (), (ToolKind.MUTATION,), (), (), (), (), (), (owner, owner, owner, owner))
    assert len(check_inventory(snapshot, (entry,), parse_backlog_text(backlog.decode("utf-8")))) == 1
    return entry


def test_g4_one_to_one_replacement_accepted(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    backlog = _backlog_bytes("effects.single")
    entry = _inventoried(_entry_text(_reviewed_row("effects.single", "qualification.complete")), backlog)
    comparison = compare_named_base(repo, base, backlog, current_entries=(entry,))
    assert comparison.added == frozenset({"set_metadata/effects.single"})
    assert comparison.removed == frozenset({"set_metadata/qualification.complete"})


def test_g4_one_to_many_split_accepted(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    backlog = _backlog_bytes("effects.split_a", "effects.split_b")
    entry = _inventoried(
        _entry_text(_reviewed_row("effects.split_a", "qualification.complete"), _reviewed_row("effects.split_b", "qualification.complete")),
        backlog,
    )
    comparison = compare_named_base(repo, base, backlog, current_entries=(entry,))
    assert comparison.added == frozenset({"set_metadata/effects.split_a", "set_metadata/effects.split_b"})
    assert comparison.removed == frozenset({"set_metadata/qualification.complete"})


def test_g4_many_to_one_merge_accepted(tmp_path: Path) -> None:
    # A clean base: the second old claim is an ordinary reviewed claim with no replacement history.
    base_backlog = _backlog_bytes("qualification.complete", "effects.previous")
    repo, base = _repo(tmp_path, baseline=base_backlog, entry_text=_entry_text(_INVENTORY_ROW, _reviewed_row("effects.previous")))
    backlog = _backlog_bytes("effects.merged")
    entry = _inventoried(_entry_text(_reviewed_row("effects.merged", "qualification.complete", "effects.previous")), backlog)
    comparison = compare_named_base(repo, base, backlog, current_entries=(entry,))
    assert comparison.added == frozenset({"set_metadata/effects.merged"})
    assert comparison.removed == frozenset({"set_metadata/qualification.complete", "set_metadata/effects.previous"})


@pytest.mark.parametrize("invalid_last", [True, False], ids=["invalid-last", "invalid-first"])
def test_g4_many_to_one_with_one_old_absent_from_base_refused(tmp_path: Path, invalid_last: bool) -> None:
    repo, base = _repo(tmp_path)
    olds = ("qualification.complete", "qualification.missing") if invalid_last else ("qualification.missing", "qualification.complete")
    backlog = _backlog_bytes("effects.merged")
    entry = _inventoried(_entry_text(_reviewed_row("effects.merged", *olds)), backlog)
    with pytest.raises(
        ValueError,
        match=r"replacement must pair a removed base claim with an added current claim: "
        r"set_metadata/qualification\.missing -> set_metadata/effects\.merged$",
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_one_to_many_with_one_new_already_in_base_backlog_refused(tmp_path: Path) -> None:
    # The only way to reach the pair check with a not-added new claim: the base backlog lists it but its base entry
    # does not hold it (a consistent base gives `claim meaning changed` first; see the next test).
    repo, base = _repo(tmp_path, baseline=_backlog_bytes("qualification.complete", "effects.split_b"))
    backlog = _backlog_bytes("effects.split_a", "effects.split_b")
    entry = _inventoried(
        _entry_text(_reviewed_row("effects.split_a", "qualification.complete"), _reviewed_row("effects.split_b", "qualification.complete")),
        backlog,
    )
    with pytest.raises(
        ValueError,
        match=r"replacement must pair a removed base claim with an added current claim: "
        r"set_metadata/qualification\.complete -> set_metadata/effects\.split_b$",
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_one_to_many_with_one_carried_new_claim_refused(tmp_path: Path) -> None:
    base_backlog = _backlog_bytes("qualification.complete", "effects.split_b")
    repo, base = _repo(tmp_path, baseline=base_backlog, entry_text=_entry_text(_INVENTORY_ROW, _reviewed_row("effects.split_b")))
    backlog = _backlog_bytes("effects.split_a", "effects.split_b")
    entry = _inventoried(
        _entry_text(_reviewed_row("effects.split_a", "qualification.complete"), _reviewed_row("effects.split_b", "qualification.complete")),
        backlog,
    )
    with pytest.raises(ValueError, match=r"claim meaning changed: set_metadata/effects\.split_b$"):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_one_to_many_with_one_new_claim_absent_from_backlog_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    entry = parse_entry_text(
        _entry_text(_reviewed_row("effects.split_a", "qualification.complete"), _reviewed_row("effects.split_b", "qualification.complete")),
        "set_metadata",
    )
    backlog = _backlog_bytes("effects.split_a")
    owner = PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions"))
    snapshot = RegistrarSnapshot(("set_metadata",), (), (), (), (ToolKind.MUTATION,), (), (), (), (), (), (owner, owner, owner, owner))
    with pytest.raises(BacklogMismatch) as mismatch:
        check_inventory(snapshot, (entry,), parse_backlog_text(backlog.decode("utf-8")))
    assert mismatch.value.missing == frozenset({ClaimRef(ToolId("set_metadata"), "effects.split_b")})
    assert mismatch.value.unexpected == frozenset()
    # The comparator refuses the same input on its own, at the pair that names the claim outside the backlog.
    with pytest.raises(
        ValueError,
        match=r"replacement must pair a removed base claim with an added current claim: "
        r"set_metadata/qualification\.complete -> set_metadata/effects\.split_b$",
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_exact_duplicate_replacement_pair_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    backlog = _backlog_bytes("effects.single")
    entry = _inventoried(_entry_text(_reviewed_row("effects.single", "qualification.complete", "qualification.complete")), backlog)
    with pytest.raises(
        ValueError, match=r"duplicate replacement pair: set_metadata/qualification\.complete -> set_metadata/effects\.single$"
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_duplicate_claim_in_yaml_refused() -> None:
    claim_rows = _REPLACED_ENTRY.split("claims:\n", 1)[1]
    with pytest.raises(ValueError, match="duplicate claim identity"):
        parse_entry_text(_REPLACED_ENTRY + claim_rows, "set_metadata")


def test_g4_duplicate_addition_note_in_yaml_refused() -> None:
    note_rows = _CARRIED_NOTE.split(b"additions:\n", 1)[1]
    with pytest.raises(ValueError, match="duplicate backlog or addition identity"):
        parse_backlog_text((_CARRIED_NOTE + note_rows).decode("utf-8"))


def test_g4_duplicate_backlog_member_in_yaml_refused() -> None:
    outstanding_rows = _BACKLOG.split(b"outstanding:\n", 1)[1].split(b"additions:", 1)[0]
    duplicate = _BACKLOG.replace(b"additions: []", outstanding_rows + b"additions: []")
    with pytest.raises(ValueError, match="duplicate backlog or addition identity"):
        parse_backlog_text(duplicate.decode("utf-8"))


def test_g4_backlog_namespace_mismatch_in_yaml_refused() -> None:
    # The comparator's member key `tool/claim_id` relies on this: a claim cannot sit under another tool.
    mismatched = _BACKLOG.replace(b"      namespace: set_metadata", b"      namespace: list_sources")
    with pytest.raises(ValueError, match="backlog claim namespace differs from tool"):
        parse_backlog_text(mismatched.decode("utf-8"))


def test_g4_retained_base_member_without_base_entry_file_refused(tmp_path: Path) -> None:
    # The tool -> claims relation is keyed by tool: a base member under this tool needs this tool's base entry file.
    repo, _ = _repo(tmp_path)
    _git(repo, "rm", "-q", "config/cicd/composer-tool-contracts/set_metadata.yaml")
    _git(repo, "commit", "-qm", "drop base entry")
    base = _git(repo, "rev-parse", "HEAD")
    entry = _inventoried(_entry_text(_INVENTORY_ROW), _BACKLOG)
    with pytest.raises(ValueError, match="retained base claim has no entry file"):
        compare_named_base(repo, base, _BACKLOG, current_entries=(entry,))


def test_g4_retained_exception_uses_base_witness(tmp_path: Path) -> None:
    text = _REPLACED_ENTRY + _EXCEPTION
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, base_witness=True)
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    comparison = compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))
    assert comparison.bootstrap is False


def test_g4_worktree_only_witness_cannot_validate_base(tmp_path: Path) -> None:
    text = _REPLACED_ENTRY + _EXCEPTION
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text)
    witness = repo / "tests/fixtures/composer_tool_contracts/observed/set_metadata/empty_patch.json"
    witness.parent.mkdir(parents=True)
    witness.write_text("{}", encoding="utf-8")
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    with pytest.raises(ValueError, match="base claim file unreadable"):
        compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))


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
        compare_named_base(repo, base, changed, current_entries=(EntryDocument(ToolId("set_metadata"), (claim,)),))


def test_g4_stale_addition_note(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(
        b"additions: []",
        b"additions:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: qualification.complete\n    reason: already present\n    ruling: reviewed",
    )
    with pytest.raises(ValueError, match="unreviewed backlog additions"):
        compare_named_base(repo, base, changed)


def test_g4_reviewed_addition_exact_scope(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(
        b"additions: []",
        b"  - tool: list_sources\n    claim:\n      namespace: list_sources\n      claim_id: qualification.complete\n"
        b"additions:\n  - tool: list_sources\n    claim:\n      namespace: list_sources\n"
        b"      claim_id: qualification.complete\n    reason: New reviewed inventory obligation.\n    ruling: reviewed",
    )
    comparison = compare_named_base(repo, base, changed)
    assert comparison.added == frozenset({"list_sources/qualification.complete"})


_CARRIED_NOTE = _BACKLOG.replace(
    b"additions: []",
    b"additions:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n"
    b"      claim_id: qualification.complete\n    reason: Original reviewed reason.\n    ruling: reviewed",
)


def test_g4_carried_addition_note_cannot_disappear(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_CARRIED_NOTE)
    with pytest.raises(ValueError, match="carried addition note removed"):
        compare_named_base(repo, base, _BACKLOG)


def test_g4_carried_addition_note_cannot_change_meaning(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_CARRIED_NOTE)
    changed = _CARRIED_NOTE.replace(b"Original reviewed reason.", b"Altered reason.")
    with pytest.raises(ValueError, match="carried addition note changed"):
        compare_named_base(repo, base, changed)


def test_g4_claim_identity_laundering(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    entry = EntryDocument(ToolId("set_metadata"), (InventoryClaim("qualification.complete", "changed meaning"),))
    with pytest.raises(ValueError, match="claim meaning changed"):
        compare_named_base(repo, base, _BACKLOG, current_entries=(entry,))
