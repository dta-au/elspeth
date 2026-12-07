"""G4 named-base inventory check; requires an explicit integration base."""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from elspeth.web.composer.tool_dictionary.yaml_contracts import Backlog, EntryDocument, ReviewedClaim, parse_backlog_text, parse_entry_text

BACKLOG_PATH = "config/cicd/composer-tool-contract-backlog.yaml"


@dataclass(frozen=True, slots=True)
class BaseComparison:
    named_ref: str
    base_commit: str
    merge_base: str
    bootstrap: bool
    added: frozenset[str]
    removed: frozenset[str]


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(("git", "-C", str(repo), *args), capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"git {args[0]} failed with exit {result.returncode}")
    return result.stdout


def _members(backlog: Backlog) -> frozenset[str]:
    return frozenset(f"{member.tool.value}/{member.claim.claim_id}" for member in backlog.outstanding)


def _base_blob(repo: Path, commit: str, path: str) -> bytes | None:
    listing = _git(repo, "ls-tree", "-z", commit, "--", path)
    if not listing:
        return None
    header, found_path = listing.removesuffix(b"\0").split(b"\t", 1)
    mode, object_type, oid = header.decode("ascii").split(" ")
    if found_path.decode("utf-8") != path or mode != "100644" or object_type != "blob":
        raise ValueError("base backlog is not a regular blob" if path == BACKLOG_PATH else "base claim file is not a regular blob")
    return _git(repo, "cat-file", "blob", oid)


def compare_named_base(
    repo: Path,
    named_ref: str,
    current_bytes: bytes,
    *,
    bootstrap: bool,
    current_entries: tuple[EntryDocument, ...] = (),
) -> BaseComparison:
    """Read an exact regular blob at the unique merge base, then diff identities."""
    if not named_ref or named_ref.startswith("-"):
        raise ValueError("base ref unavailable")
    try:
        base_commit = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{named_ref}^{{commit}}").decode().strip()
    except ValueError as exc:
        raise ValueError("base ref unavailable") from exc
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    bases = _git(repo, "merge-base", "--all", head, base_commit).decode().splitlines()
    if len(bases) != 1:
        raise ValueError("base history has no unique merge base")
    merge_base = bases[0]
    raw = _base_blob(repo, merge_base, BACKLOG_PATH)
    if raw is None:
        if not bootstrap:
            raise ValueError("base backlog absent; explicit bootstrap required")
        return BaseComparison(
            named_ref, base_commit, merge_base, True, _members(parse_backlog_text(current_bytes.decode("utf-8"))), frozenset()
        )
    if bootstrap:
        raise ValueError("bootstrap requested but base contains backlog")
    try:
        previous = parse_backlog_text(raw.decode("utf-8"))
        current = parse_backlog_text(current_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
        raise ValueError("base backlog unreadable or current backlog invalid") from exc
    old_members, new_members = _members(previous), _members(current)
    added, removed = new_members - old_members, old_members - new_members
    for entry in current_entries:
        base_path = f"config/cicd/composer-tool-contracts/{entry.namespace.value}.yaml"
        old_entry_raw = _base_blob(repo, merge_base, base_path)
        if old_entry_raw is None:
            if any(member.startswith(f"{entry.namespace.value}/") for member in old_members):
                raise ValueError("retained base claim has no entry file")
            continue
        try:
            old_entry = parse_entry_text(old_entry_raw.decode("utf-8"), entry.namespace.value)
        except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            raise ValueError("base claim file unreadable") from exc
        old_claims = {claim.id: claim for claim in old_entry.claims}
        for claim in entry.claims:
            previous_claim = old_claims.get(claim.id)
            if previous_claim is not None and previous_claim != claim:
                raise ValueError(f"claim meaning changed: {entry.namespace.value}/{claim.id}")
    replacements = {
        f"{replacement.old.namespace.value}/{replacement.old.claim_id}": f"{entry.namespace.value}/{claim.id}"
        for entry in current_entries
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim)
        for replacement in claim.replaces
    }
    valid_replacements: set[str] = set()
    for old, new in replacements.items():
        if old not in removed or new not in added:
            raise ValueError("replacement must pair a removed base claim with an added current claim")
        old_tool, _ = old.split("/", 1)
        old_path = f"config/cicd/composer-tool-contracts/{old_tool}.yaml"
        old_raw = _base_blob(repo, merge_base, old_path)
        if old_raw is None:
            raise ValueError("replacement old claim has no base entry")
        try:
            old_entry = parse_entry_text(old_raw.decode("utf-8"), old_tool)
        except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            raise ValueError("replacement base entry unreadable") from exc
        if old not in {f"{old_tool}/{claim.id}" for claim in old_entry.claims}:
            raise ValueError("replacement old claim absent from base entry")
        valid_replacements.add(new)
    old_notes = {f"{note.tool.value}/{note.claim.claim_id}": note for note in previous.additions}
    new_notes = {f"{note.tool.value}/{note.claim.claim_id}": note for note in current.additions}
    if old_notes.keys() - new_notes.keys():
        raise ValueError("carried addition note removed")
    if any(old_notes[identity] != new_notes[identity] for identity in old_notes.keys() & new_notes.keys()):
        raise ValueError("carried addition note changed")
    additions = set(new_notes)
    if removed - set(replacements):
        raise ValueError(f"backlog members changed: added {sorted(added)}; removed {sorted(removed)}")
    if additions - old_notes.keys() != added - valid_replacements:
        raise ValueError(f"unreviewed backlog additions: {sorted(added - valid_replacements)}")
    if added - valid_replacements - additions:
        raise ValueError(f"backlog members changed: added {sorted(added)}; removed {sorted(removed)}")
    return BaseComparison(named_ref, base_commit, merge_base, False, added, removed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dictionary-base", required=True)
    parser.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()
    sys.path.insert(0, str(root))
    from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

    from elspeth.web.composer.tool_dictionary.checker import check_inventory
    from elspeth.web.composer.tool_dictionary.yaml_contracts import parse_backlog, parse_entry, parse_shared

    entries_dir = root / "config/cicd/composer-tool-contracts"
    try:
        current_path = root / BACKLOG_PATH
        current = parse_backlog(current_path)
        parse_shared(entries_dir / "shared.yaml")
        entries = tuple(parse_entry(path) for path in sorted(entries_dir.glob("*.yaml")) if path.name != "shared.yaml")
        records = check_inventory(snapshot_live_registrars(), entries, current)
        comparison = compare_named_base(
            root, args.dictionary_base, current_path.read_bytes(), bootstrap=args.bootstrap, current_entries=entries
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"dictionary G4 failed: {exc}", file=sys.stderr)
        return 1
    print(f"named_ref={comparison.named_ref} resolved={comparison.base_commit} merge_base={comparison.merge_base}")
    print(f"inventory_only={len(records)} bootstrap={comparison.bootstrap} added={len(comparison.added)} removed={len(comparison.removed)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
