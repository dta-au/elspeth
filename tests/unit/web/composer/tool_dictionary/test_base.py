"""G4 named-base controls use only disposable synthetic git repositories."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from scripts.cicd.check_composer_tool_dictionary import base_witness_reader, compare_named_base, compare_shared_base

from elspeth.web.composer.tool_dictionary.checker import BacklogMismatch, RegistrarSnapshot, check_inventory
from elspeth.web.composer.tool_dictionary.owners import REGISTRAR_OWNERS, PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    SHARED_EXCEPTION,
    ClaimRef,
    FloorAssessment,
    InventoryVerdict,
    RequirementKind,
    evaluate_inventory,
)
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    Admitted,
    ClaimOwner,
    EntryDocument,
    ExcusedRun,
    Failed,
    FindingBasis,
    ImplementationBasis,
    InventoryClaim,
    OutOfReach,
    Replacement,
    ReviewedClaim,
    SharedQuestion,
    StatedCall,
    StatedError,
    StatedRun,
    parse_backlog_text,
    parse_entry,
    parse_entry_text,
    parse_shared,
)
from elspeth.web.composer.tools.declarations import ToolKind
from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

_BACKLOG = b"schema_version: 1\noutstanding:\n  - tool: set_metadata\n    claim:\n      namespace: set_metadata\n      claim_id: qualification.complete\nadditions: []\n"
_REPLACED_BACKLOG = _BACKLOG.replace(b"qualification.complete", b"effects.empty_patch")
_REPLACED_ENTRY = (
    "schema_version: 1\nnamespace: set_metadata\nclaims:\n"
    "  - id: effects.empty_patch\n    kind: effects\n    basis: {kind: implementation}\n"
    "    rule: Preserve equal content.\n"
    "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n"
    "      qualname: get_tool_definitions\n"
    "    assertion: metadata_empty_patch\n"
    "    replaces:\n      - namespace: set_metadata\n        claim_id: qualification.complete\n"
    "    cases: []\n"
)


def _exception_rows(*variants: str) -> str:
    return (
        "    exceptions:\n      - id: observed_mismatch\n        witness_case: empty_patch\n"
        f"        witness_variants: [{', '.join(variants)}]\n        witness_assertion: mismatch\n"
        "        retirement_assertion: repaired\n        retirement_condition: Verify repaired call.\n"
    )


_EXCEPTION = _exception_rows("direct.default")
_WITNESS_PATH = "tests/fixtures/composer_tool_contracts/observed/set_metadata/empty_patch.json"


def _envelope(*variants: str, tool: str = "set_metadata", case_id: str = "empty_patch") -> bytes:
    """A case-file observation envelope (SCHEMA §5) holding only the identity fields the decoder reads."""
    body = {
        "schema_version": 2,
        "tool": tool,
        "case_id": case_id,
        "observed_on": "0" * 40,
        "variants": [{"variant_id": variant} for variant in variants],
        "blocks": {},
    }
    return json.dumps(body).encode("utf-8")


def _observed_on(value: bytes) -> bytes:
    return _envelope("direct.default").replace(b'"observed_on": "' + b"0" * 40 + b'"', b'"observed_on": ' + value)


def _metadata_snapshot() -> RegistrarSnapshot:
    return RegistrarSnapshot(
        declared=("set_metadata",),
        async_names=(),
        mcp=("set_metadata",),
        planner=(),
        declared_kinds=(("set_metadata", ToolKind.MUTATION),),
        discovery=(),
        web_none=("set_metadata",),
        web_strict=("set_metadata",),
        planner_none=(),
        planner_strict=(),
        owner_refs=REGISTRAR_OWNERS,
        flat=("set_metadata",),
        dispatch_kinds=(("set_metadata", ToolKind.MUTATION),),
        mcp_management=(),
        planner_discovery=(),
        proposal=("set_metadata",),
        not_strict=(),
        data_on_failure=(),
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
    witness: bytes | None = None,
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
    if witness is not None:
        witness_path = repo / _WITNESS_PATH
        witness_path.parent.mkdir(parents=True)
        witness_path.write_bytes(witness)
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
    """A first inventory holds only placeholders. A reviewed claim that replaces one needs a base that holds it."""
    repo, base = _repo(tmp_path, baseline=None, checker=None)
    snapshot = snapshot_live_registrars()
    placeholder = InventoryClaim("qualification.complete", "reviewed")
    opens = dict(snapshot.not_strict)
    first = tuple(EntryDocument(ToolId(name), (placeholder,), opens.get(name, ())) for name in sorted(snapshot.universe))
    rows = "".join(
        f"  - tool: {name}\n    claim:\n      namespace: {name}\n      claim_id: qualification.complete\n"
        for name in sorted(snapshot.universe)
    )
    raw = f"schema_version: 1\noutstanding:\n{rows}additions: []\n".encode()
    records = check_inventory(snapshot, first, parse_backlog_text(raw.decode("utf-8")))
    comparison = compare_named_base(repo, base, raw, current_entries=first)
    assert comparison.bootstrap is True
    assert len(records) == len(first) == 55
    assert comparison.added == frozenset(f"{name}/qualification.complete" for name in snapshot.universe)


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
    snapshot = _metadata_snapshot()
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
        ImplementationBasis(None),
        (ClaimOwner(PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")), None),),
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
        "  - id: effects.new\n    kind: effects\n    basis: {kind: implementation}\n"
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
    snapshot = _metadata_snapshot()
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
        f"  - id: {claim_id}\n    kind: effects\n    basis: {{kind: implementation}}\n    rule: Reviewed {claim_id}.\n"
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
    snapshot = _metadata_snapshot()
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


@pytest.mark.parametrize(
    ("old", "changes", "cause"),
    [
        ("set_metadata/effects.previous", {}, None),
        ("set_metadata/effects.previous", {"kind: effects": "kind: refusal"}, "of its own tool and kind"),
        ("list_sources/effects.previous", {}, "of its own tool and kind"),
        # A tool that is gone keeps no entry. What it still owed goes to another tool.
        ("gone/effects.previous", {}, None),
        ("gone/effects.previous", {"kind: effects": "kind: refusal"}, "of its own tool and kind"),
        # Nobody has reviewed the placeholder yet, so that any kind of claim may take its place.
        ("set_metadata/qualification.complete", {"kind: effects": "kind: refusal"}, None),
    ],
    ids=["same-kind", "other-kind", "other-tool", "tool-gone", "tool-gone-other-kind", "placeholder"],
)
def test_a_claim_takes_the_place_of_one_of_its_own_kind(tmp_path: Path, old: str, changes: dict[str, str], cause: str | None) -> None:
    tool, _, old_id = old.partition("/")
    rows = (_INVENTORY_ROW, _reviewed_row("effects.previous"))
    repo, _ = _repo(tmp_path, baseline=_backlog_bytes("qualification.complete"), entry_text=_entry_text(*rows))
    for name in ("list_sources", "gone"):
        text = _entry_text(_reviewed_row("effects.previous")).replace("namespace: set_metadata", f"namespace: {name}")
        (repo / f"config/cicd/composer-tool-contracts/{name}.yaml").write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "other tools")
    row = _reviewed_row("effects.single", old_id).replace("      - namespace: set_metadata", f"      - namespace: {tool}")
    for before, after in changes.items():
        row = row.replace(before, after)
    kept = rows if tool != "set_metadata" else tuple(text for text in rows if f"id: {old_id}\n" not in text)
    current = parse_entry_text(_entry_text(*kept, row), "set_metadata")
    emptied = "schema_version: 1\nnamespace: list_sources\nclaims: []\n"
    entries = (current, *((parse_entry_text(emptied, "list_sources"),) if tool == "list_sources" else ()))
    backlog = _backlog_bytes(*([] if old_id == "qualification.complete" else ["qualification.complete"]), "effects.single")
    base = _git(repo, "rev-parse", "HEAD")
    if cause is not None:
        with pytest.raises(ValueError, match=cause):
            compare_named_base(repo, base, backlog, current_entries=entries)
        return
    found = compare_named_base(repo, base, backlog, current_entries=entries).successions
    # A replaced review is handed on, so that its proof can be compared. A placeholder has none, and a tool that is gone owes none.
    compared = old == "set_metadata/effects.previous"
    assert [(item.tool.value, item.old.id, item.new) for item in found] == (
        [("set_metadata", "effects.previous", ("effects.single",))] if compared else []
    )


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
    # The second target is retained in the backlog but absent from its base entry.
    repo, base = _repo(tmp_path, baseline=_backlog_bytes("qualification.complete", "effects.split_b"))
    backlog = _backlog_bytes("effects.split_a", "effects.split_b")
    entry = _inventoried(
        _entry_text(_reviewed_row("effects.split_a", "qualification.complete"), _reviewed_row("effects.split_b", "qualification.complete")),
        backlog,
    )
    with pytest.raises(ValueError, match=r"^retained claim absent from base entry: set_metadata/effects\.split_b$"):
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
    snapshot = _metadata_snapshot()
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


_DUPLICATE_PAIR = r"duplicate replacement pair: set_metadata/qualification\.complete -> set_metadata/effects\.single$"


@pytest.mark.parametrize("baseline", [None, _BACKLOG], ids=["empty", "backlog-without-checker"])
def test_g4_replacement_requires_non_bootstrap_base(tmp_path: Path, baseline: bytes | None) -> None:
    repo, base = _repo(tmp_path, baseline=baseline, checker=None)
    backlog = _backlog_bytes("effects.single")
    entry = _inventoried(_entry_text(_reviewed_row("effects.single", "qualification.complete")), backlog)
    with pytest.raises(
        ValueError,
        match=r"^replacement has no dictionary base: set_metadata/qualification\.complete -> set_metadata/effects\.single$",
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_duplicate_replacement_refused_on_bootstrap(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=None, checker=None)
    backlog = _backlog_bytes("effects.single")
    path = repo / "config/cicd/composer-tool-contracts/set_metadata.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(_entry_text(_reviewed_row("effects.single", "qualification.complete", "qualification.complete")), encoding="utf-8")
    with pytest.raises(ValueError, match="^" + _DUPLICATE_PAIR):
        entry = parse_entry(path)
        check_inventory(_metadata_snapshot(), (entry,), parse_backlog_text(backlog.decode("utf-8")))
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_duplicate_replacement_refused_in_base_blob(tmp_path: Path) -> None:
    backlog = _backlog_bytes("effects.single")
    duplicate = _entry_text(_reviewed_row("effects.single", "qualification.complete", "effects.previous", "qualification.complete"))
    repo, base = _repo(tmp_path, baseline=backlog, entry_text=duplicate)
    valid = _entry_text(_reviewed_row("effects.single", "qualification.complete", "effects.previous"))
    (repo / "config/cicd/composer-tool-contracts/set_metadata.yaml").write_text(valid, encoding="utf-8")
    entry = _inventoried(valid, backlog)
    with pytest.raises(ValueError, match="^base claim file unreadable: " + _DUPLICATE_PAIR):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_same_old_claim_id_in_different_namespaces_is_distinct() -> None:
    row = _reviewed_row("effects.single", "qualification.complete", "qualification.complete")
    entry = parse_entry_text(_entry_text(row.replace("namespace: set_metadata", "namespace: list_sources", 1)), "set_metadata")
    claim = entry.claims[0]
    assert isinstance(claim, ReviewedClaim)
    assert [item.old.namespace for item in claim.replaces] == [ToolId("list_sources"), ToolId("set_metadata")]


def test_g4_exact_duplicate_replacement_pair_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    backlog = _backlog_bytes("effects.single")
    entry = _inventoried(_entry_text(_reviewed_row("effects.single", "qualification.complete")), backlog)
    claim = entry.claims[0]
    assert isinstance(claim, ReviewedClaim)
    # Exercise the comparator's own check independently of YAML admission.
    duplicate = replace(entry, claims=(replace(claim, replaces=claim.replaces * 2),))
    with pytest.raises(ValueError, match="^" + _DUPLICATE_PAIR):
        compare_named_base(repo, base, backlog, current_entries=(duplicate,))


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


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"      namespace: set_metadata", b"      namespace: list_sources"),
        (b"tool: set_metadata\n    claim:\n      namespace: set_metadata", b"tool: shared\n    claim:\n      namespace: shared"),
    ],
    ids=["other-tool", "shared-namespace"],
)
def test_g4_backlog_namespace_mismatch_in_yaml_refused(old: bytes, new: bytes) -> None:
    # The comparator's member key `tool/claim_id` relies on this: a claim cannot sit under another tool. The string key
    # also renders the shared namespace and a tool named "shared" alike, so a shared claim must never be a member.
    mismatched = _BACKLOG.replace(old, new)
    assert mismatched != _BACKLOG
    with pytest.raises(ValueError, match="backlog claim namespace differs from tool"):
        parse_backlog_text(mismatched.decode("utf-8"))


def test_g4_retained_base_member_absent_from_base_entry_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, entry_text="schema_version: 1\nnamespace: set_metadata\nclaims: []\n")
    entry = _inventoried(_entry_text(_INVENTORY_ROW), _BACKLOG)
    with pytest.raises(ValueError, match=r"^retained claim absent from base entry: set_metadata/qualification\.complete$"):
        compare_named_base(repo, base, _BACKLOG, current_entries=(entry,))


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
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=_envelope("direct.default"))
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    comparison = compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))
    assert comparison.bootstrap is False


def test_g4_worktree_only_witness_cannot_validate_base(tmp_path: Path) -> None:
    text = _REPLACED_ENTRY + _EXCEPTION
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text)
    witness = repo / _WITNESS_PATH
    witness.parent.mkdir(parents=True)
    witness.write_bytes(_envelope("direct.default"))
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    with pytest.raises(ValueError, match="base claim file unreadable: exception witness observation missing"):
        compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))


# Witness identity is (tool, case, variant) (SCHEMA §5). Every control runs on BOTH readers. For the merge-base blob
# reader the worktree file is overwritten with a decoy envelope holding every requested variant, so a reader that looked
# at the worktree, or skipped the decoder, would pass where the committed blob must not.
_READERS = ("filesystem", "blob")
_MISSING_STRICT = r"missing witness variants: set_metadata/empty_patch: web\.openai_strict$"


def _witness_entry(tmp_path: Path, reader: str, witness: bytes, *requested: str) -> tuple[Path, str, EntryDocument]:
    text = _REPLACED_ENTRY + _exception_rows(*requested)
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=witness)
    if reader == "filesystem":
        return repo, base, parse_entry_text(text, "set_metadata", source_root=repo)
    (repo / _WITNESS_PATH).write_bytes(_envelope(*requested))
    return repo, base, parse_entry_text(text, "set_metadata", witness_reader=base_witness_reader(repo, base))


def _assert_run_completes_outstanding(repo: Path, base: str, entry: EntryDocument) -> None:
    """A captured witness alone does not qualify an inventory claim."""
    snapshot = _metadata_snapshot()
    (record,) = check_inventory(snapshot, (entry,), parse_backlog_text(_REPLACED_BACKLOG.decode("utf-8")))
    verdict = evaluate_inventory(record, None)
    assert verdict.verdict is InventoryVerdict.INVENTORY_ONLY
    assert ClaimRef(ToolId("set_metadata"), "effects.empty_patch") in verdict.outstanding
    comparison = compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(entry,))
    assert comparison.bootstrap is False
    assert comparison.added == comparison.removed == frozenset()


@pytest.mark.parametrize("reader", _READERS)
def test_g4_witness_keeps_the_concrete_response_carrier(tmp_path: Path, reader: str) -> None:
    witness = _envelope("direct.default").replace(b'"variant_id"', b'"carrier": "direct", "variant_id"')
    repo, base, entry = _witness_entry(tmp_path, reader, witness, "direct.default")
    _assert_run_completes_outstanding(repo, base, entry)


@pytest.mark.parametrize("reader", _READERS)
def test_g4_witness_requested_variant_present(tmp_path: Path, reader: str) -> None:
    repo, base, entry = _witness_entry(tmp_path, reader, _envelope("direct.default", "web.openai_strict"), "web.openai_strict")
    claim = entry.claims[0]
    assert isinstance(claim, ReviewedClaim)
    assert claim.exceptions[0].witness_variants == ("web.openai_strict",)
    _assert_run_completes_outstanding(repo, base, entry)


@pytest.mark.parametrize("reader", _READERS)
def test_g4_witness_wrong_variant(tmp_path: Path, reader: str) -> None:
    with pytest.raises(ValueError, match="^" + _MISSING_STRICT):
        _witness_entry(tmp_path, reader, _envelope("direct.default"), "web.openai_strict")


@pytest.mark.parametrize("reader", _READERS)
def test_g4_witness_missing_one_of_many_requested_variants(tmp_path: Path, reader: str) -> None:
    witness = _envelope("direct.default", "web.none")
    with pytest.raises(ValueError, match="^" + _MISSING_STRICT):
        _witness_entry(tmp_path, reader, witness, "direct.default", "web.openai_strict", "web.none")


@pytest.mark.parametrize("reader", _READERS)
def test_g4_witness_names_all_missing_variants_in_request_order(tmp_path: Path, reader: str) -> None:
    with pytest.raises(ValueError, match=r"^missing witness variants: set_metadata/empty_patch: web\.openai_strict, web\.none$"):
        _witness_entry(tmp_path, reader, _envelope("direct.default"), "web.openai_strict", "direct.default", "web.none")


@pytest.mark.parametrize("reader", _READERS)
@pytest.mark.parametrize(
    ("witness", "cause"),
    [
        (_envelope("direct.default", "direct.default"), r"duplicate witness variant identity: set_metadata/empty_patch$"),
        (b"not-json", r"exception witness is not an observation envelope: set_metadata/empty_patch"),
        (b"{}", r"exception witness is not an observation envelope: set_metadata/empty_patch"),
        (_envelope("direct.default", tool="list_sources"), r"exception witness envelope identity differs from its path"),
        (_envelope("direct.default", case_id="other_case"), r"exception witness envelope identity differs from its path"),
        (_envelope("direct.default").replace(b'"schema_version": 2', b'"schema_version": 1'), r"empty_patch: unsupported schema version$"),
        (_envelope(), r"empty_patch: no variants$"),
        (
            _envelope("direct.default").replace(b'{"variant_id": "direct.default"}', b'{"path": "direct"}'),
            r"empty_patch: unexpected or missing",
        ),
        (_envelope("direct.default").replace(b'"observed_on"', b'"extra": 1, "observed_on"'), r"empty_patch: unexpected or missing"),
        (_envelope("direct.default").replace(b'"variant_id"', b'"extra": 1, "variant_id"'), r"empty_patch: unexpected or missing"),
        (_envelope("direct.default").replace(b'"tool"', b'"case_id": "empty_patch", "tool"'), r"empty_patch: duplicate JSON object key$"),
        (_envelope("direct.default").replace(b'"variant_id"', b'"steps": [NaN], "variant_id"'), r"empty_patch: non-JSON constant NaN$"),
        (_observed_on(b"7"), r"empty_patch: expected nonempty"),
        (_observed_on(b'"synthetic"'), r"empty_patch: observed_on is not a commit$"),
        (_observed_on(b'"528B9BF543A860D594908CC1DA1CD4021959C846"'), r"empty_patch: observed_on is not a commit$"),
        (_observed_on(b'"528b9bf543"'), r"empty_patch: observed_on is not a commit$"),
        (_envelope("direct.default").replace(b'"observed_on": ', b'"seen_on": '), r"empty_patch: unexpected or missing"),
    ],
    ids=[
        "duplicate-variant",
        "non-json",
        "empty-object",
        "tool-mismatch",
        "case-mismatch",
        "schema-version",
        "no-variants",
        "variant-without-id",
        "unknown-envelope-key",
        "unknown-variant-key",
        "duplicate-json-key",
        "nan-constant",
        "observed-on-not-string",
        "observed-on-a-word",
        "observed-on-capitals",
        "observed-on-shortened",
        "observed-on-nothing",
    ],
)
def test_g4_schema_forbidden_witness_refused(tmp_path: Path, reader: str, witness: bytes, cause: str) -> None:
    with pytest.raises(ValueError, match=cause):
        _witness_entry(tmp_path, reader, witness, "direct.default")


@pytest.mark.parametrize("reader", _READERS)
def test_g4_duplicate_requested_witness_variant_refused(tmp_path: Path, reader: str) -> None:
    # Requested identities are unique too (SCHEMA §3 construction invariants), so each one has exactly one outcome.
    with pytest.raises(ValueError, match=r"duplicate requested witness variant: set_metadata/empty_patch$"):
        _witness_entry(tmp_path, reader, _envelope("direct.default", "web.none"), "web.none", "web.none")


_ADMITTED = "        calls:\n          - {sends: '{}', outcome: admitted}\n"


def _stated_case(case: str, *variants: str) -> str:
    return f"  - id: {case}\n    recipe: observe_case\n    runs:\n" + "".join(
        f"      - variants: [{variant}]\n{_ADMITTED}" for variant in variants
    )


def _with_cases(stated: str, cited: str) -> str:
    """The entry with these cases at its head, and with this list of citations in its one claim."""
    return _REPLACED_ENTRY.replace("claims:\n", f"cases:\n{stated}claims:\n", 1).replace("    cases: []\n", f"    cases:\n{cited}")


@pytest.mark.parametrize("reader", _READERS)
@pytest.mark.parametrize(
    ("cited", "stated", "exception_id", "variant", "cause"),
    [
        ("other", "other", "second", "web.none", None),
        ("patch", "other", "second", "web.none", "duplicate case id: set_metadata/effects.empty_patch: patch"),
        ("other", "patch", "second", "web.none", "duplicate case id: set_metadata"),
        ("other", "other", "observed_mismatch", "web.none", "duplicate exception id: set_metadata/effects.empty_patch: observed_mismatch"),
        ("other", "other", "second", "direct.default", "duplicate run: patch/direct.default"),
    ],
    ids=["distinct", "duplicate-citation", "duplicate-case", "duplicate-exception", "duplicate-run"],
)
def test_g4_claim_identities(
    tmp_path: Path, reader: str, cited: str, stated: str, exception_id: str, variant: str, cause: str | None
) -> None:
    exceptions = _EXCEPTION + _exception_rows("web.none").removeprefix("    exceptions:\n").replace("observed_mismatch", exception_id)
    cases = _stated_case("patch", "direct.default", variant) + _stated_case(stated, "web.none")
    text = _with_cases(cases, f"      - id: patch\n      - id: {cited}\n") + exceptions
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=_envelope("direct.default", "web.none"))
    read = base_witness_reader(repo, base) if reader == "blob" else None
    if cause is not None:
        with pytest.raises(ValueError) as exc:
            parse_entry_text(text, "set_metadata", source_root=repo, witness_reader=read)
        assert str(exc.value) == cause
        return
    entry = parse_entry_text(text, "set_metadata", source_root=repo, witness_reader=read)
    claim = entry.claims[0]
    assert isinstance(claim, ReviewedClaim)
    assert [case.id for case in claim.cases] == ["patch", "other"]
    assert [exception.id for exception in claim.exceptions] == ["observed_mismatch", "second"]
    assert [run.variant_id for run in claim.cases[0].runs] == ["direct.default", "web.none"]


_CITED = "      - id: patch\n"
_EXCUSED = "        silent:\n          - {variants: [direct.default], reason: It has no wire.}\n"


@pytest.mark.parametrize(
    ("stated", "cited", "cause"),
    [
        (_stated_case("patch", "direct.default"), _CITED, None),
        (_stated_case("patch", "direct.default"), _CITED + _EXCUSED, None),
        (_stated_case("patch", "direct.default"), "      - id: other\n", "does not state: other"),
        (_stated_case("patch", "direct.default") + _stated_case("other", "web.none"), _CITED, r"no claim cites the case: .*\['other'\]"),
        (_stated_case("patch", "web.none"), _CITED + _EXCUSED, "excuse for a run that is not in the case"),
        (_stated_case("patch", "direct.default"), _CITED + _EXCUSED + _EXCUSED.partition("\n")[2], "or that has one already"),
        (_stated_case("patch", "direct.default"), _CITED + _EXCUSED.replace("It has no wire.", "' '"), "expected nonempty"),
        (_stated_case("patch", "direct.default").replace("admitted", "refused"), _CITED, "refused with a code"),
        (_stated_case("patch", "direct.default").replace("admitted", "admitted, code: x"), _CITED, "refused with a code"),
        (_stated_case("patch", "direct.default").replace("admitted", "unknown"), _CITED, "refused with a code"),
        *[
            (_stated_case("patch", "direct.default").replace("admitted", told), _CITED, cause)
            for told, cause in (
                ("failed", "failed with errors"),
                ("failed, errors: []", "failed with errors"),
                ("failed, code: x", "failed with errors"),
                ("failed, code: x, errors: [{code: x}]", "failed with errors"),
                ("admitted, errors: [{code: x}]", "failed with errors"),
                ("refused, code: x, errors: [{code: x}]", "failed with errors"),
                ("failed, errors: [{code: x, text: Gone.}]", "a text if it has no code"),
                ("failed, errors: [{}]", "a text if it has no code"),
                ("failed, errors: [{text: ' '}]", "expected nonempty"),
            )
        ],
        (_stated_case("patch", "direct.default").replace(", outcome: admitted", ""), _CITED, "unexpected or missing"),
        (_stated_case("patch", "direct.default").replace("'{}'", "'{'"), _CITED, "Expecting property name"),
        (
            _stated_case("patch", "direct.default").replace("          - {sends: '{}', outcome: admitted}\n", "          []\n"),
            _CITED,
            "without a call",
        ),
        (_stated_case("patch", ""), _CITED, "names no run"),
        (_stated_case("patch").replace("runs:", "runs: []"), _CITED, "a case without a run"),
    ],
    ids=[
        "stated",
        "excused",
        "unknown",
        "unused",
        "excuse-for-no-run",
        "excused-twice",
        "excuse-without-a-reason",
        "refused-without-a-code",
        "admitted-with-a-code",
        "unknown-outcome",
        "failed-without-errors",
        "failed-with-no-error",
        "failed-with-a-code",
        "failed-with-a-code-and-errors",
        "admitted-with-errors",
        "refused-with-errors",
        "code-and-text",
        "error-that-says-nothing",
        "blank-text",
        "no-outcome",
        "no-json",
        "no-call",
        "no-variant",
        "no-run",
    ],
)
def test_a_case_states_what_each_run_sends_and_what_comes_of_it(stated: str, cited: str, cause: str | None) -> None:
    text = _with_cases(stated, cited)
    if cause is not None:
        with pytest.raises(ValueError, match=cause):
            parse_entry_text(text, "set_metadata")
        return
    (claim,) = parse_entry_text(text, "set_metadata").claims
    assert isinstance(claim, ReviewedClaim)
    (case,) = claim.cases
    assert case.runs == (StatedRun("direct.default", (StatedCall("{}", Admitted()),)),)
    assert case.excused == ((ExcusedRun("direct.default", "It has no wire."),) if cited != _CITED else ())


def test_a_failed_call_states_every_error_in_its_order() -> None:
    told = "failed, errors: [{text: Gone.}, {code: no_source_configured}]"
    text = _with_cases(_stated_case("patch", "direct.default").replace("admitted", told), _CITED)
    (claim,) = parse_entry_text(text, "set_metadata").claims
    assert isinstance(claim, ReviewedClaim)
    errors = (StatedError(None, "Gone."), StatedError("no_source_configured", None))
    assert claim.cases[0].runs == (StatedRun("direct.default", (StatedCall("{}", Failed(errors)),)),)


@pytest.mark.parametrize(
    ("rows", "cause"),
    [
        ("[{paths: [web, planner], reason: It needs no session.}]", None),
        ("[]", "named once, with its reason"),
        ("[{paths: [], reason: It needs no session.}]", "named once, with its reason"),
        ("[{paths: [web, web], reason: It needs no session.}]", "named once, with its reason"),
        ("[{paths: [web], reason: ' '}]", "expected nonempty"),
        ("[{paths: [web]}]", "unexpected or missing"),
    ],
    ids=["named", "none", "no-path", "twice", "blank-reason", "no-reason"],
)
def test_a_claim_names_the_paths_out_of_its_reach(rows: str, cause: str | None) -> None:
    text = _with_cases(_stated_case("patch", "direct.default"), _CITED) + f"    out_of_reach: {rows}\n"
    if cause is not None:
        with pytest.raises(ValueError, match=cause):
            parse_entry_text(text, "set_metadata")
        return
    (claim,) = parse_entry_text(text, "set_metadata").claims
    assert isinstance(claim, ReviewedClaim)
    assert claim.out_of_reach == tuple(OutOfReach(path, "It needs no session.") for path in ("web", "planner"))
    with pytest.raises(ValueError, match="names its paths by its selector"):
        parse_entry_text(_SHARED_CLAIM + f"    out_of_reach: {rows}\n", "shared")


@pytest.mark.parametrize(
    ("rows", "good"),
    [
        ("[/properties/a, /properties/b]", True),
        ("[]", False),
        ("[/properties/b, /properties/a]", False),
        ("[/properties/a, /properties/a]", False),
        ("[options]", False),
        ("[' ']", False),
        ("true", False),
    ],
    ids=["paths", "none", "unordered", "twice", "no-pointer", "blank", "no-list"],
)
def test_a_tool_without_the_strict_form_names_its_open_objects(rows: str, good: bool) -> None:
    head, _, rest = _entry_text(_INVENTORY_ROW).partition("claims:")
    text = f"{head}not_strict_because_open: {rows}\nclaims:{rest}"
    if good:
        assert parse_entry_text(text, "set_metadata").not_strict_because_open == ("/properties/a", "/properties/b")
        with pytest.raises(ValueError, match="names its open objects once each and in order: shared"):
            parse_entry_text(f"{_SHARED_CLAIM}not_strict_because_open: {rows}\n", "shared")
        return
    with pytest.raises(ValueError):
        parse_entry_text(text, "set_metadata")


_SHARED_CLAIM = (
    "schema_version: 1\nnamespace: shared\nclaims:\n"
    "  - id: framing.q1b_i\n    kind: evidence\n    ruling: reviewed\n    rule: Identifiable framing.\n"
    "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n      qualname: get_tool_definitions\n"
    "    assertion: identifiable_framing\n    applies:\n      selector: web_planner_framing\n"
)


def test_g4_shared_claim_replacement_refused(tmp_path: Path) -> None:
    shared = tmp_path / "config/cicd/composer-tool-contracts/shared.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text(
        _SHARED_CLAIM + "    replaces:\n      - namespace: set_metadata\n        claim_id: qualification.complete\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"^shared claim cannot replace a backlog member: framing\.q1b_i$"):
        parse_shared(shared)


_SHARED_SUCCESSOR = _SHARED_CLAIM.replace("framing.q1b_i", "framing.answered")
_TURN_TEST = "tests/unit/web/composer/test_tool_offer.py::test_loop_runs_a_tool_its_request_offered"
_SHARED_TURN = (
    _SHARED_CLAIM.replace("framing.q1b_i", "turn.offered")
    .replace("web_planner_framing", "web_turn")
    .replace("assertion: identifiable_framing", f"assertion: {_TURN_TEST}")
    .partition("claims:\n")[2]
)
_SHARED_TURN_ALONE = "schema_version: 1\nnamespace: shared\nclaims:\n" + _SHARED_TURN
_SHARED_REPLACES = "    replaces:\n      - namespace: shared\n        claim_id: framing.q1b_i\n"


@pytest.mark.parametrize(
    ("current", "message"),
    [
        (_SHARED_CLAIM, None),
        (_SHARED_CLAIM.replace("Identifiable framing.", "Any framing."), "shared claim meaning changed"),
        ("schema_version: 1\nnamespace: shared\nclaims: []\n", "shared claims removed without a replacement"),
        (_SHARED_CLAIM + _SHARED_SUCCESSOR.partition("claims:\n")[2], "new shared claim must replace a removed one: framing.answered"),
        (_SHARED_CLAIM + _SHARED_TURN, None),
        (_SHARED_CLAIM + _SHARED_TURN.replace("web_turn", "planner_turn"), None),
        (_SHARED_TURN_ALONE, "shared claims removed without a replacement"),
        (_SHARED_TURN_ALONE + _SHARED_REPLACES, "shared claim cannot replace a claim of another kind: turn.offered"),
        (_SHARED_CLAIM + _SHARED_TURN + _SHARED_REPLACES, "new shared claim must replace a removed one: turn.offered"),
        (_SHARED_TURN_ALONE.replace("turn.offered", "framing.q1b_i"), "shared claim meaning changed"),
        (_SHARED_SUCCESSOR, "new shared claim must replace a removed one: framing.answered"),
        (_SHARED_SUCCESSOR + _SHARED_REPLACES, None),
        (
            _SHARED_CLAIM + _SHARED_SUCCESSOR.partition("claims:\n")[2] + _SHARED_REPLACES,
            "new shared claim must replace a removed one: framing.answered",
        ),
    ],
    ids=[
        "same",
        "reworded",
        "deleted",
        "second",
        "turn",
        "planner-turn",
        "turn-instead",
        "turn-replaces",
        "turn-replaces-beside",
        "turn-same-name",
        "renamed",
        "replaced",
        "replaced-but-kept",
    ],
)
def test_g4_shared_claims_are_held_to_the_base(tmp_path: Path, current: str, message: str | None) -> None:
    _hold_to_base(tmp_path, _SHARED_CLAIM, current, message)


@pytest.mark.parametrize(
    ("current", "message"),
    [
        (
            _SHARED_CLAIM
            + _SHARED_TURN.replace("turn.offered", "turn.answered")
            + _SHARED_REPLACES.replace("framing.q1b_i", "turn.offered"),
            None,
        ),
        (_SHARED_CLAIM + _SHARED_TURN.replace("turn.offered", "turn.answered"), "shared claims removed without a replacement"),
        (
            _SHARED_TURN_ALONE + _SHARED_TURN.replace("turn.offered", "turn.answered") + _SHARED_REPLACES,
            "shared claim cannot replace a claim of another kind: turn.answered",
        ),
        (
            _SHARED_CLAIM
            + _SHARED_TURN.replace("turn.offered", "turn.answered").replace("web_turn", "planner_turn")
            + _SHARED_REPLACES.replace("framing.q1b_i", "turn.offered"),
            "shared claim cannot replace a claim of another kind: turn.answered",
        ),
    ],
    ids=["replaced", "added-instead", "takes-the-framing", "moves-to-the-planner"],
)
def test_g4_a_claim_about_a_whole_answer_succeeds_only_its_own_kind(tmp_path: Path, current: str, message: str | None) -> None:
    _hold_to_base(tmp_path, _SHARED_CLAIM + _SHARED_TURN, current, message)


_QUESTION = (
    "  - id: turn.last_request\n    kind: teaching\n    basis:\n      kind: finding\n      question: What does the last request offer?\n"
    "    rule: The Web sends one more request.\n"
    "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n      qualname: get_tool_definitions\n"
    "    applies:\n      selector: web_turn\n"
)
_BECAUSE = "      because: A run showed something else.\n    rule:"


def _question(name: str = "turn.last_request", *, old: str | None = None, because: bool = False, selector: str = "web_turn") -> str:
    text = _QUESTION.replace("turn.last_request", name).replace("web_turn", selector)
    text = text.replace("    rule:", _BECAUSE) if because else text
    return text if old is None else text + _SHARED_REPLACES.replace("framing.q1b_i", old)


_SETTLED = _SHARED_TURN + _SHARED_REPLACES.replace("framing.q1b_i", "turn.last_request")


def test_a_shared_question_names_no_assertion_and_is_no_claim(tmp_path: Path) -> None:
    path = tmp_path / "config/cicd/composer-tool-contracts/shared.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(_SHARED_CLAIM + _question() + _question("mcp.records", selector="mcp_session"), encoding="utf-8")
    document = parse_shared(path)
    assert [claim.id for claim in document.claims] == ["framing.q1b_i"]
    assert [(question.id, question.applies.value) for question in document.questions] == [
        ("turn.last_request", "web_turn"),
        ("mcp.records", "mcp_session"),
    ]
    assert type(document.questions[0]) is SharedQuestion
    assert document.questions[0].basis == FindingBasis("What does the last request offer?")


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        *[
            (_question() + f"    {part}\n", "names no assertion and no run: turn.last_request")
            for part in (f"assertion: {_TURN_TEST}", "cases: [{id: read}]", "exceptions: []", "constraints: []", "out_of_reach: []")
        ],
        (_question() + "    ruling: reviewed\n", "requires rule, assertion"),
        (_question() + f"    ruling: reviewed\n    assertion: {_TURN_TEST}\n", "must name its ruling and nothing else"),
        (_question(because=True), "why it takes the place of a claim, and names none"),
        (_question(selector="web_planner_framing"), "is about a path: turn.last_request"),
        (_question().partition("    applies:")[0], "is about a path: turn.last_request"),
        (
            _question().replace("kind: finding\n      question: What does the last request offer?", "kind: implementation"),
            "Only an open question has a basis: turn.last_request",
        ),
        (_SHARED_TURN.replace(f"    assertion: {_TURN_TEST}\n", ""), "requires rule, assertion"),
        (_question() + _question(), "duplicate claim identity"),
    ],
    ids=[
        "assertion",
        "cases",
        "exceptions",
        "constraints",
        "out-of-reach",
        "ruling",
        "ruling-and-assertion",
        "because-of-nothing",
        "framing",
        "no-selector",
        "settled-by-a-basis",
        "claim-without-an-assertion",
        "twice",
    ],
)
def test_a_shared_question_with_another_form_is_refused(text: str, cause: str) -> None:
    with pytest.raises(ValueError, match=cause):
        parse_entry_text(_SHARED_CLAIM + text, "shared")


@pytest.mark.parametrize(
    ("before", "current", "message"),
    [
        ("", _question(), None),
        (_question(), _question(), None),
        (_question(), _SETTLED, None),
        (_question(), _question("turn.asked_again", old="turn.last_request", because=True), None),
        (_question(), _question("turn.asked_again", old="turn.last_request"), "does not say why"),
        (_SHARED_TURN, _question("turn.offer_open", old="turn.offered", because=True), None),
        (
            _question("turn.offer_open", old="gone.before", because=True),
            _question("turn.asked_again", old="turn.offer_open", because=True),
            None,
        ),
        (_question(), "", "removed without a replacement"),
        (_question(), _question().replace("one more", "no more"), "shared claim meaning changed"),
        (_question(), _question().replace("What does the last request offer?", "Is it right?"), "shared claim meaning changed"),
        (_question(), _SHARED_TURN, "removed without a replacement"),
        (_question(), _SHARED_TURN.replace("turn.offered", "turn.last_request"), "shared claim meaning changed"),
        (_SHARED_TURN, _question("turn.offered"), "shared claim meaning changed"),
        (_question(), _question() + _SETTLED, "must replace a removed one: turn.offered"),
        (_question(), _SETTLED.replace("web_turn", "planner_turn"), "claim of another kind: turn.offered"),
        (_question(), _question("mcp.open", old="turn.last_request", selector="mcp_session"), "claim of another kind: mcp.open"),
        (_SHARED_TURN, _question("turn.offer_open", old="turn.offered"), "does not say why"),
        (
            _question("turn.offer_open", old="gone.before", because=True),
            _question("turn.asked_again", old="turn.offer_open"),
            "does not say why",
        ),
        (
            _question() + _question("turn.second"),
            _question("turn.both", old="turn.last_request") + "      - namespace: shared\n        claim_id: turn.second\n",
            "takes the place of one other alone: turn.both",
        ),
    ],
    ids=[
        "asked",
        "kept",
        "settled",
        "asked-again",
        "asked-again-without-a-reason",
        "taken-back",
        "taken-back-and-asked-again",
        "dropped",
        "rule-reworded",
        "question-reworded",
        "claim-beside-instead",
        "claim-of-the-same-name",
        "question-of-the-same-name",
        "settled-but-kept",
        "settled-for-another-path",
        "asked-of-another-path",
        "taken-back-without-a-reason",
        "reason-dropped",
        "two-lost-in-one",
    ],
)
def test_an_open_shared_question_is_held_to_the_base(tmp_path: Path, before: str, current: str, message: str | None) -> None:
    _hold_to_base(tmp_path, _SHARED_CLAIM + before, _SHARED_CLAIM + current, message)


def _hold_to_base(tmp_path: Path, before: str, current: str, message: str | None) -> None:
    repo, _ = _repo(tmp_path)
    path = repo / "config/cicd/composer-tool-contracts/shared.yaml"
    path.write_text(before, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "shared")
    base = _git(repo, "rev-parse", "HEAD")
    path.write_text(current, encoding="utf-8")
    if message is None:
        compare_shared_base(repo, base, parse_shared(path))
        return
    with pytest.raises(ValueError, match=message):
        compare_shared_base(repo, base, parse_shared(path))


@pytest.mark.parametrize("selector", ["web_turn", "planner_turn", "mcp_session", "every_path", "graph_mutations"])
@pytest.mark.parametrize("change", ["no-test", "with-case"])
def test_g4_a_claim_about_a_whole_answer_is_held_by_a_named_test(change: str, selector: str) -> None:
    text = _SHARED_CLAIM + _SHARED_TURN.replace("web_turn", selector)
    assert len(parse_entry_text(text, "shared").claims) == 2
    if change == "no-test":
        text = text.replace(_TURN_TEST, "offered_calls_run")
    else:
        text += "    cases:\n      - id: read\n"
    said = "a claim about a path is held by a named test" if change == "no-test" else "a shared claim is held by a named test"
    with pytest.raises(ValueError, match=rf"^{said}, not by a tool's runs: turn\.offered$"):
        parse_entry_text(text, "shared")


def test_g4_tool_claim_cannot_replace_a_shared_claim() -> None:
    row = _reviewed_row("effects.single", "framing.q1b_i").replace("namespace: set_metadata", "namespace: shared")
    with pytest.raises(ValueError, match=r"^tool claim cannot replace a shared claim: set_metadata/effects\.single$"):
        parse_entry_text(_entry_text(row), "set_metadata")


@pytest.mark.parametrize("with_exception", [False, True], ids=["no-exception", "exception"])
def test_g4_shared_claim_exception_refused(tmp_path: Path, with_exception: bool) -> None:
    # Observation identity is (tool, case, variant); "shared" is not a tool, and this grammar's exception names no
    # per-observation tool. A well-formed envelope under observed/shared/ must not stand in for a real tool's witness.
    shared = tmp_path / "config/cicd/composer-tool-contracts/shared.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text(_SHARED_CLAIM + (_exception_rows("web.none") if with_exception else ""), encoding="utf-8")
    witness = tmp_path / "tests/fixtures/composer_tool_contracts/observed/shared/empty_patch.json"
    witness.parent.mkdir(parents=True)
    witness.write_bytes(_envelope("web.none", tool="shared"))
    if not with_exception:
        assert [claim.id for claim in parse_shared(shared).claims] == ["framing.q1b_i"]
        return
    with pytest.raises(ValueError, match=r"shared claim exception has no tool for its witness observation: framing\.q1b_i$"):
        parse_shared(shared)


def test_g4_malformed_base_witness_refused_by_comparator(tmp_path: Path) -> None:
    text = _REPLACED_ENTRY + _EXCEPTION
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=b"{}")
    (repo / _WITNESS_PATH).write_bytes(_envelope("direct.default"))
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    with pytest.raises(ValueError, match=r"base claim file unreadable: exception witness is not an observation envelope"):
        compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))


@pytest.mark.parametrize("base_lacks", [True, False], ids=["base-witness-lacks-variant", "current-witness-lacks-variant"])
def test_g4_missing_variant_refused_on_affected_side(tmp_path: Path, base_lacks: bool) -> None:
    text = _REPLACED_ENTRY + _exception_rows("web.openai_strict")
    narrow, wide = _envelope("direct.default"), _envelope("direct.default", "web.openai_strict")
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=narrow if base_lacks else wide)
    (repo / _WITNESS_PATH).write_bytes(wide if base_lacks else narrow)
    if not base_lacks:
        with pytest.raises(ValueError, match="^" + _MISSING_STRICT):
            parse_entry_text(text, "set_metadata", source_root=repo)
        return
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    with pytest.raises(ValueError, match="^base claim file unreadable: " + _MISSING_STRICT):
        compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))


def test_g4_witness_difference_is_not_a_claim_meaning_change(tmp_path: Path) -> None:
    text = _REPLACED_ENTRY + _EXCEPTION
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=text, witness=_envelope("direct.default"))
    (repo / _WITNESS_PATH).write_bytes(_envelope("direct.default", "web.openai_strict"))
    current = parse_entry_text(text, "set_metadata", source_root=repo)
    comparison = compare_named_base(repo, base, _REPLACED_BACKLOG, current_entries=(current,))
    assert comparison.added == comparison.removed == frozenset()


@pytest.mark.parametrize(
    ("body", "cause"),
    [
        (_envelope("web.openai_strict", tool="list_sources"), None),
        (_envelope("direct.default", tool="list_sources"), r"missing witness variants: list_sources/empty_patch: web\.openai_strict$"),
        (b"{}", "exception witness is not an observation envelope"),
    ],
    ids=["base-witness-present", "base-witness-lacks-variant", "base-witness-malformed"],
)
def test_g4_cross_tool_replacement_reads_old_entry_witness_from_base(tmp_path: Path, body: bytes, cause: str | None) -> None:
    # The old claim lives in another tool's base entry, which only the replacement check parses (the second blob call
    # site); its exception witness must go through the same merge-base reader and decoder.
    old_entry = (
        "schema_version: 1\nnamespace: list_sources\nclaims:\n"
        "  - id: effects.old_other\n    kind: effects\n    basis: {kind: implementation}\n    rule: Old other.\n"
        "    implementation_owner:\n      module: elspeth.web.composer.tools._dispatch\n      qualname: get_tool_definitions\n"
        "    assertion: old_other\n    cases: []\n"
        "    exceptions:\n      - id: observed_mismatch\n        witness_case: empty_patch\n"
        "        witness_variants: [web.openai_strict]\n        witness_assertion: mismatch\n"
        "        retirement_assertion: repaired\n        retirement_condition: Verify repaired call.\n"
    )
    base_backlog = (
        b"schema_version: 1\noutstanding:\n  - tool: list_sources\n    claim:\n      namespace: list_sources\n"
        b"      claim_id: effects.old_other\nadditions: []\n"
    )
    # The base backlog owes nothing for set_metadata, so its base entry holds no claim either.
    repo, _ = _repo(tmp_path, baseline=base_backlog, entry_text="schema_version: 1\nnamespace: set_metadata\nclaims: []\n")
    (repo / "config/cicd/composer-tool-contracts/list_sources.yaml").write_text(old_entry, encoding="utf-8")
    witness = repo / "tests/fixtures/composer_tool_contracts/observed/list_sources/empty_patch.json"
    witness.parent.mkdir(parents=True)
    witness.write_bytes(body)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base with another tool's old claim")
    base = _git(repo, "rev-parse", "HEAD")
    current_row = _reviewed_row("effects.new").replace(
        "    cases: []\n", "    replaces:\n      - namespace: list_sources\n        claim_id: effects.old_other\n    cases: []\n"
    )
    backlog = _backlog_bytes("effects.new")
    entry = _inventoried(_entry_text(current_row), backlog)
    if cause is not None:
        with pytest.raises(ValueError, match="^replacement base entry unreadable: " + cause):
            compare_named_base(repo, base, backlog, current_entries=(entry,))
        return
    comparison = compare_named_base(repo, base, backlog, current_entries=(entry,))
    assert comparison.added == frozenset({"set_metadata/effects.new"})
    assert comparison.removed == frozenset({"list_sources/effects.old_other"})


@pytest.mark.parametrize("missing_last", [True, False], ids=["entry-missing-last", "entry-missing-first"])
def test_g4_replacement_old_in_base_backlog_but_not_base_entry_refused(tmp_path: Path, missing_last: bool) -> None:
    # The base backlog lists effects.previous but the base entry omits it: the pair passes membership and must fail
    # at the base-entry claim check.
    repo, base = _repo(tmp_path, baseline=_backlog_bytes("qualification.complete", "effects.previous"))
    olds = ("qualification.complete", "effects.previous") if missing_last else ("effects.previous", "qualification.complete")
    backlog = _backlog_bytes("effects.merged")
    entry = _inventoried(_entry_text(_reviewed_row("effects.merged", *olds)), backlog)
    with pytest.raises(
        ValueError, match=r"replacement old claim absent from base entry: set_metadata/effects\.previous -> set_metadata/effects\.merged$"
    ):
        compare_named_base(repo, base, backlog, current_entries=(entry,))


def test_g4_replacement_requires_old_base_identity(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    changed = _BACKLOG.replace(b"qualification.complete", b"effects.empty_patch")
    claim = ReviewedClaim(
        "effects.empty_patch",
        RequirementKind.EFFECTS,
        "Preserve equal content.",
        ImplementationBasis(None),
        (ClaimOwner(PythonOwnerRef(SymbolRef("elspeth.web.composer.tools._dispatch", "get_tool_definitions")), None),),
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


_REPLACED_CLAIM = "set_metadata/effects.empty_patch"
_EMPTY_BACKLOG = b"schema_version: 1\noutstanding: []\nadditions: []\n"


def test_g4_claim_earned_in_place_leaves_the_backlog(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, baseline=_REPLACED_BACKLOG, entry_text=_REPLACED_ENTRY)
    entry = parse_entry_text(_REPLACED_ENTRY, "set_metadata")
    with pytest.raises(ValueError, match="backlog members changed"):
        compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(entry,))
    comparison = compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(entry,), discharged=frozenset({_REPLACED_CLAIM}))
    assert comparison.removed == comparison.earned == frozenset({_REPLACED_CLAIM})
    assert comparison.added == frozenset()


def test_g4_placeholder_leaves_only_through_a_replacement_that_is_owed_or_earned(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    entry = parse_entry_text(_REPLACED_ENTRY, "set_metadata")
    with pytest.raises(ValueError, match="replacement must pair"):
        compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(entry,))
    comparison = compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(entry,), discharged=frozenset({_REPLACED_CLAIM}))
    assert comparison.removed == frozenset({"set_metadata/qualification.complete"})
    assert comparison.earned == frozenset({_REPLACED_CLAIM})


def test_g4_one_earned_replacement_cannot_carry_an_unproved_sibling_out(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    old = "qualification.complete"
    entry = parse_entry_text(_entry_text(_reviewed_row("effects.one", old), _reviewed_row("effects.two", old)), "set_metadata")
    one = frozenset({"set_metadata/effects.one"})
    with pytest.raises(ValueError, match=r"replacement must pair.*effects\.two"):
        compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(entry,), discharged=one)
    comparison = compare_named_base(repo, base, _backlog_bytes("effects.two"), current_entries=(entry,), discharged=one)
    assert comparison.earned == one and comparison.added == frozenset({"set_metadata/effects.two"})


def _earned_base(tmp_path: Path) -> tuple[Path, str]:
    """A base with two reviewed claims. The backlog names only the second, so the first is earned."""
    return _repo(
        tmp_path,
        baseline=_backlog_bytes("effects.owed"),
        entry_text=_entry_text(_reviewed_row("effects.earned"), _reviewed_row("effects.owed")),
    )


def _entry(*rows: str) -> EntryDocument:
    return parse_entry_text(_entry_text(*rows), "set_metadata")


def test_g4_earned_claim_cannot_be_deleted(tmp_path: Path) -> None:
    repo, base = _earned_base(tmp_path)
    earned, owed = _reviewed_row("effects.earned"), _reviewed_row("effects.owed")
    proof = frozenset({"set_metadata/effects.earned"})
    kept = compare_named_base(repo, base, _backlog_bytes("effects.owed"), current_entries=(_entry(earned, owed),), discharged=proof)
    assert kept.added == kept.removed == kept.earned == frozenset()
    with pytest.raises(ValueError, match=r"^base claims removed without a replacement: \['set_metadata/effects\.earned'\]$"):
        compare_named_base(repo, base, _backlog_bytes("effects.owed"), current_entries=(_entry(owed),))
    # An inventory placeholder states no rule, so it is not a replacement.
    with pytest.raises(ValueError, match="base claims removed without a replacement"):
        compare_named_base(repo, base, _backlog_bytes("effects.owed"), current_entries=(_entry(_INVENTORY_ROW, owed),))


def test_g4_earned_claim_can_be_corrected_by_a_named_replacement(tmp_path: Path) -> None:
    repo, base = _earned_base(tmp_path)
    corrected, owed = _reviewed_row("effects.corrected", "effects.earned"), _reviewed_row("effects.owed")
    entry, name = _entry(corrected, owed), "set_metadata/effects.corrected"
    still_owed = compare_named_base(repo, base, _backlog_bytes("effects.corrected", "effects.owed"), current_entries=(entry,))
    assert still_owed.added == frozenset({name}) and still_owed.removed == still_owed.earned == frozenset()
    proven = compare_named_base(repo, base, _backlog_bytes("effects.owed"), current_entries=(entry,), discharged=frozenset({name}))
    assert proven.earned == frozenset({name}) and proven.added == proven.removed == frozenset()
    # Neither owed nor earned: the correction would leave no trace.
    with pytest.raises(ValueError, match=r"replacement must pair.*effects\.earned -> set_metadata/effects\.corrected$"):
        compare_named_base(repo, base, _backlog_bytes("effects.owed"), current_entries=(entry,))


def test_g4_invalid_replacement_of_an_earned_claim_is_refused(tmp_path: Path) -> None:
    repo, base = _earned_base(tmp_path)
    earned, owed = _reviewed_row("effects.earned"), _reviewed_row("effects.owed")
    backlog = _backlog_bytes("effects.corrected", "effects.owed")
    with pytest.raises(ValueError, match="expected nonempty YAML string"):
        _entry(_reviewed_row("effects.corrected", "effects.earned").replace("rule: Reviewed effects.corrected.", "rule: ' '"), owed)
    with pytest.raises(ValueError, match=r"replacement must pair.*effects\.unknown -> set_metadata/effects\.corrected$"):
        compare_named_base(
            repo, base, backlog, current_entries=(_entry(earned, _reviewed_row("effects.corrected", "effects.unknown"), owed),)
        )
    # The old claim must be gone. Two rules for one name would leave open which of them holds.
    with pytest.raises(ValueError, match=r"replacement must pair.*effects\.earned -> set_metadata/effects\.corrected$"):
        compare_named_base(
            repo, base, backlog, current_entries=(_entry(earned, _reviewed_row("effects.corrected", "effects.earned"), owed),)
        )
    # A claim that the base already has cannot take over the earned one.
    with pytest.raises(ValueError, match="claim meaning changed"):
        compare_named_base(
            repo, base, _backlog_bytes("effects.owed"), current_entries=(_entry(_reviewed_row("effects.owed", "effects.earned")),)
        )


@pytest.mark.parametrize("identity", ["set_metadata/no.such_claim", "set_metadata/qualification.complete"])
def test_g4_discharge_must_name_a_current_reviewed_claim(tmp_path: Path, identity: str) -> None:
    repo, base = _repo(tmp_path)
    placeholder = parse_entry_text(_entry_text(_INVENTORY_ROW), "set_metadata")
    with pytest.raises(ValueError, match="discharged claim is not a current reviewed claim"):
        compare_named_base(repo, base, _EMPTY_BACKLOG, current_entries=(placeholder,), discharged=frozenset({identity}))


def test_g4_backlog_equals_what_the_proof_still_owes() -> None:
    snapshot = _metadata_snapshot()
    entry = parse_entry_text(_REPLACED_ENTRY, "set_metadata")
    owed, empty = parse_backlog_text(_REPLACED_BACKLOG.decode()), parse_backlog_text(_EMPTY_BACKLOG.decode())
    claims = (ClaimRef(ToolId("set_metadata"), "effects.empty_patch"),)
    complete = FloorAssessment(ToolId("set_metadata"), claims, (SHARED_EXCEPTION,), (), (), False, False)
    check_inventory(snapshot, (entry,), owed)
    check_inventory(snapshot, (entry,), empty, (complete,))
    for backlog, assessments in ((empty, ()), (owed, (complete,)), (empty, (replace(complete, outstanding=claims),))):
        with pytest.raises(BacklogMismatch):
            check_inventory(snapshot, (entry,), backlog, assessments)
    with pytest.raises(ValueError, match="duplicate or unknown assessment"):
        check_inventory(snapshot, (entry,), empty, (complete, complete))
    with pytest.raises(ValueError, match="duplicate or unknown assessment"):
        check_inventory(snapshot, (entry,), owed, (replace(complete, tool=ToolId("other")),))
