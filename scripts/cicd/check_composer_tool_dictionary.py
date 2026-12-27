"""Check the Composer tool inventory, its observation files and its public page against an explicit base.

This runs no tool and no test. It reads whether each test that a claim names exists. That pytest runs these tests, and that
the approved files show what the tools do today, is shown by tests, which this check requires by name.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.yaml_contracts import (
    PATH_CLAIMS,
    WITNESS_ROOT,
    Backlog,
    EntryDocument,
    InventoryClaim,
    ReviewedClaim,
    SharedDocument,
    SharedQuestion,
    parse_backlog_text,
    parse_entry_text,
)

BACKLOG_PATH = "config/cicd/composer-tool-contract-backlog.yaml"
CHECKER_PATH = "scripts/cicd/check_composer_tool_dictionary.py"
SHARED_PATH = "config/cicd/composer-tool-contracts/shared.yaml"


@dataclass(frozen=True, slots=True)
class Succession:
    """A claim of the base that current claims of the same tool and kind replace."""

    tool: ToolId
    old: ReviewedClaim
    new: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BaseComparison:
    named_ref: str
    base_commit: str
    merge_base: str
    bootstrap: bool
    added: frozenset[str]
    removed: frozenset[str]
    earned: frozenset[str]
    successions: tuple[Succession, ...] = ()


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(("git", "-C", str(repo), *args), capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"git {args[0]} failed with exit {result.returncode}")
    return result.stdout


def _members(backlog: Backlog) -> frozenset[str]:
    return frozenset(f"{member.tool.value}/{member.claim.claim_id}" for member in backlog.outstanding)


def _base_blob(repo: Path, commit: str, path: str) -> bytes | None:
    if path == BACKLOG_PATH:
        subject = "base backlog"
    elif path == CHECKER_PATH:
        subject = "base dictionary checker"
    elif path.startswith(f"{WITNESS_ROOT}/"):
        subject = "base exception witness"
    else:
        subject = "base claim file"
    try:
        listing = _git(repo, "ls-tree", "-z", commit, "--", path)
    except ValueError as exc:
        raise ValueError(f"{subject} unreadable") from exc
    if not listing:
        return None
    try:
        header, found_path = listing.removesuffix(b"\0").split(b"\t", 1)
        mode, object_type, oid = header.decode("ascii").split(" ")
        listed_path = found_path.decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{subject} unreadable") from exc
    if listed_path != path or mode != "100644" or object_type != "blob":
        raise ValueError(f"{subject} is not a regular blob")
    try:
        return _git(repo, "cat-file", "blob", oid)
    except ValueError as exc:
        raise ValueError(f"{subject} unreadable") from exc


def base_witness_reader(repo: Path, commit: str) -> Callable[[ToolId, str], bytes | None]:
    """Read exception witnesses from one verified commit; the parser's shared envelope decoder checks their identities."""

    def read(namespace: ToolId, case: str) -> bytes | None:
        return _base_blob(repo, commit, f"{WITNESS_ROOT}/{namespace.value}/{case}.json")

    return read


def compare_named_base(
    repo: Path,
    named_ref: str,
    current_bytes: bytes,
    *,
    current_entries: tuple[EntryDocument, ...] = (),
    discharged: frozenset[str] = frozenset(),
) -> BaseComparison:
    """Derive bootstrap from the checker's absence at the unique merge base.

    ``discharged`` names the current reviewed claims whose proof the caller computed as
    complete. Only such a claim may leave the backlog without a successor that is still owed.
    Every claim of a base entry must still be in the current entry, or be replaced by name. That
    holds for an earned claim too, which the backlog no longer names. ``check_inventory`` holds
    the entries to the live tools, so a whole entry can only go when its tool does.
    """
    reviewed = {
        f"{entry.namespace.value}/{claim.id}" for entry in current_entries for claim in entry.claims if isinstance(claim, ReviewedClaim)
    }
    if discharged - reviewed:
        raise ValueError(f"discharged claim is not a current reviewed claim: {sorted(discharged - reviewed)}")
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
    checker = _base_blob(repo, merge_base, CHECKER_PATH)
    replacements = tuple(
        (f"{replacement.old.namespace.value}/{replacement.old.claim_id}", f"{entry.namespace.value}/{claim.id}")
        for entry in current_entries
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim)
        for replacement in claim.replaces
    )
    if checker is None:
        if replacements:
            old, new = replacements[0]
            raise ValueError(f"replacement has no dictionary base: {old} -> {new}")
        return BaseComparison(
            named_ref, base_commit, merge_base, True, _members(parse_backlog_text(current_bytes.decode("utf-8"))), frozenset(), discharged
        )
    raw = _base_blob(repo, merge_base, BACKLOG_PATH)
    if raw is None:
        raise ValueError("base has the dictionary checker but no backlog")
    try:
        previous = parse_backlog_text(raw.decode("utf-8"))
        current = parse_backlog_text(current_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
        raise ValueError("base backlog unreadable or current backlog invalid") from exc
    old_members, new_members = _members(previous), _members(current)
    added, removed = new_members - old_members, old_members - new_members
    current_claims = {f"{entry.namespace.value}/{claim.id}" for entry in current_entries for claim in entry.claims}
    base_claims: set[str] = set()
    retained = old_members & new_members
    carried_replacements: set[tuple[str, str]] = set()
    read_base_witness = base_witness_reader(repo, merge_base)
    for entry in current_entries:
        base_path = f"config/cicd/composer-tool-contracts/{entry.namespace.value}.yaml"
        old_entry_raw = _base_blob(repo, merge_base, base_path)
        if old_entry_raw is None:
            if any(member.startswith(f"{entry.namespace.value}/") for member in old_members):
                raise ValueError("retained base claim has no entry file")
            continue
        try:
            old_entry = parse_entry_text(old_entry_raw.decode("utf-8"), entry.namespace.value, witness_reader=read_base_witness)
        except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            raise ValueError(f"base claim file unreadable: {exc}") from exc
        old_claims = {claim.id: claim for claim in old_entry.claims}
        base_claims.update(f"{entry.namespace.value}/{claim_id}" for claim_id in old_claims)
        for claim in entry.claims:
            previous_claim = old_claims.get(claim.id)
            identity = f"{entry.namespace.value}/{claim.id}"
            if previous_claim is None and identity in retained:
                raise ValueError(f"retained claim absent from base entry: {identity}")
            if previous_claim is not None and previous_claim != claim:
                raise ValueError(f"claim meaning changed: {identity}")
            if isinstance(previous_claim, ReviewedClaim):
                carried_replacements.update(
                    (f"{replacement.old.namespace.value}/{replacement.old.claim_id}", identity) for replacement in previous_claim.replaces
                )
    # A relation is the whole (old, new) pair: one old may split into several new claims and one new claim may merge
    # several old ones, so only an exact repeated pair is a duplicate.
    seen_replacements: set[tuple[str, str]] = set()
    for old, new in replacements:
        if (old, new) in seen_replacements:
            raise ValueError(f"duplicate replacement pair: {old} -> {new}")
        seen_replacements.add((old, new))
    valid_replacements: set[str] = set()
    replaced_old: set[str] = set()
    kinds = {
        f"{entry.namespace.value}/{claim.id}": claim.kind
        for entry in current_entries
        for claim in entry.claims
        if isinstance(claim, ReviewedClaim)
    }
    current_tools = {entry.namespace.value for entry in current_entries}
    reviewed_old: dict[str, ReviewedClaim] = {}
    successors: dict[str, list[str]] = {}
    for old, new in replacements:
        if (old, new) in carried_replacements:
            continue
        unpaired = f"replacement must pair a removed base claim with an added current claim: {old} -> {new}"
        if old in current_claims | new_members or new not in added | (discharged - base_claims):
            raise ValueError(unpaired)
        old_tool, _ = old.split("/", 1)
        old_path = f"config/cicd/composer-tool-contracts/{old_tool}.yaml"
        old_raw = _base_blob(repo, merge_base, old_path)
        if old_raw is None:
            raise ValueError("replacement old claim has no base entry")
        try:
            old_entry = parse_entry_text(old_raw.decode("utf-8"), old_tool, witness_reader=read_base_witness)
        except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            raise ValueError(f"replacement base entry unreadable: {exc}") from exc
        found = {f"{old_tool}/{claim.id}": claim for claim in old_entry.claims}
        if old not in found:
            if old in removed:
                raise ValueError(f"replacement old claim absent from base entry: {old} -> {new}")
            raise ValueError(unpaired)
        old_claim = found[old]
        if isinstance(old_claim, ReviewedClaim):
            # The placeholder of an unreviewed tool says nothing that a successor could weaken.
            new_tool, _, new_id = new.partition("/")
            if kinds[new] is not old_claim.kind or (new_tool != old_tool and old_tool in current_tools):
                raise ValueError(f"a claim can only take the place of one of its own tool and kind: {old} -> {new}")
            if new_tool == old_tool:
                # The obligations of a tool that is gone went with it, so that only its open claims find another place.
                reviewed_old[old] = old_claim
                successors.setdefault(old, []).append(new_id)
        valid_replacements.add(new)
        replaced_old.add(old)
    old_notes = {f"{note.tool.value}/{note.claim.claim_id}": note for note in previous.additions}
    new_notes = {f"{note.tool.value}/{note.claim.claim_id}": note for note in current.additions}
    if old_notes.keys() - new_notes.keys():
        raise ValueError("carried addition note removed")
    if any(old_notes[identity] != new_notes[identity] for identity in old_notes.keys() & new_notes.keys()):
        raise ValueError("carried addition note changed")
    additions = set(new_notes)
    if removed - replaced_old - discharged:
        raise ValueError(f"backlog members changed: added {sorted(added)}; removed {sorted(removed)}")
    lost = base_claims - current_claims - replaced_old
    if lost:
        raise ValueError(f"base claims removed without a replacement: {sorted(lost)}")
    if additions - old_notes.keys() != added - valid_replacements:
        raise ValueError(f"unreviewed backlog additions: {sorted(added - valid_replacements)}")
    if added - valid_replacements - additions:
        raise ValueError(f"backlog members changed: added {sorted(added)}; removed {sorted(removed)}")
    successions = tuple(
        Succession(ToolId(old.partition("/")[0]), reviewed_old[old], tuple(names)) for old, names in sorted(successors.items())
    )
    return BaseComparison(named_ref, base_commit, merge_base, False, added, removed, discharged - (base_claims - old_members), successions)


def compare_shared_base(repo: Path, merge_base: str, current: SharedDocument) -> None:
    """Hold the shared claims and questions to the base. They speak for every tool, and no backlog names them.

    Each keeps its meaning. To correct or retire one, give the new rule its own name and let it name the old one of the
    same kind that it replaces. A claim or question about a path may be new, because it can hold no difference between
    paths and only adds a demand. Any other shared claim needs such a predecessor.

    So an open question leaves only through a claim or a question that takes its place. A question takes the place of one
    predecessor alone, so that no question is lost in another. It says why it replaces that claim or question.
    """
    raw = _base_blob(repo, merge_base, SHARED_PATH)
    if raw is None:
        return
    try:
        document = parse_entry_text(raw.decode("utf-8"), "shared")
    except (UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"base shared claim file unreadable: {exc}") from exc
    before = {claim.id: claim for claim in document.claims}
    kinds = {claim.id: None if isinstance(claim, InventoryClaim) else claim.applies for claim in document.claims}
    after: dict[str, ReviewedClaim | SharedQuestion] = {claim.id: claim for claim in current.claims}
    after |= {question.id: question for question in current.questions}
    if len(after) != len(current.claims) + len(current.questions):
        raise ValueError("duplicate shared claim identity")
    changed = sorted(name for name in before.keys() & after.keys() if before[name] != after[name])
    if changed:
        raise ValueError(f"shared claim meaning changed: {changed}")
    replaced: set[str] = set()
    for name in sorted(after.keys() - before.keys()):
        new = after[name]
        old = {replacement.old.claim_id for replacement in new.replaces}
        if not old and new.applies in PATH_CLAIMS:
            continue
        if not old or not old <= before.keys() - after.keys():
            raise ValueError(f"new shared claim must replace a removed one: {name}")
        if any(kinds[lost] is not new.applies for lost in old):
            raise ValueError(f"shared claim cannot replace a claim of another kind: {name}")
        if isinstance(new, SharedQuestion):
            if len(old) != 1:
                raise ValueError(f"an open question takes the place of one other alone: {name}")
            if new.basis.because is None:
                raise ValueError(f"an open question does not say why it takes the place of a claim: {name}")
        replaced |= old
    lost = before.keys() - after.keys() - replaced
    if lost:
        raise ValueError(f"shared claims removed without a replacement: {sorted(lost)}")


def completeness(verified: int, tools: int, shared_questions: int, out_of_reach: int, not_sent: int) -> str:
    """A tool answers for its own claims. The dictionary also answers for its paths.

    ``out_of_reach`` counts what rests on a named test and on no recorded call: each path on which a tool is said never to fail.
    ``not_sent`` counts duties owed elsewhere because no model sends a stored call at acceptance.
    """
    complete = verified == tools and not shared_questions
    return f"shared_questions={shared_questions} out_of_reach={out_of_reach} not_sent={not_sent} complete={'yes' if complete else 'no'}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dictionary-base", required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--write-page", action="store_true", help="write the generated tool list instead of comparing it")
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()
    sys.path.insert(0, str(root))
    from tests.unit.web.composer.tool_dictionary.binder import assess_entries, check_succession, runs_of_replaced_claim
    from tests.unit.web.composer.tool_dictionary.capture import audit_observations
    from tests.unit.web.composer.tool_dictionary.evidence import approved_runs
    from tests.unit.web.composer.tool_dictionary.facts import plain_json_count
    from tests.unit.web.composer.tool_dictionary.snapshot import snapshot_live_registrars

    from elspeth.web.composer.tool_dictionary.checker import check_inventory
    from elspeth.web.composer.tool_dictionary.records import InventoryVerdict, evaluate_inventory
    from elspeth.web.composer.tool_dictionary.yaml_contracts import parse_backlog, parse_entry, parse_shared
    from scripts.cicd.composer_tool_page import PAGE_PATH, open_questions, paths_out_of_reach, render_block, with_block

    entries_dir = root / "config/cicd/composer-tool-contracts"
    try:
        current_path = root / BACKLOG_PATH
        current = parse_backlog(current_path)
        shared = parse_shared(entries_dir / "shared.yaml")
        entries = tuple(parse_entry(path) for path in sorted(entries_dir.glob("*.yaml")) if path.name != "shared.yaml")
        observations = audit_observations(root, entries)
        snapshot = snapshot_live_registrars()
        assessments = assess_entries(root, snapshot, entries, shared)
        records = check_inventory(snapshot, entries, current, assessments)
        proofs = {assessment.tool: assessment for assessment in assessments}
        verdicts = tuple(evaluate_inventory(record, proofs[record.tool] if record.tool in proofs else None) for record in records)
        discharged = frozenset(
            f"{record.tool.value}/{claim.claim_id}"
            for record, verdict in zip(records, verdicts, strict=True)
            for claim in record.claims
            if claim not in verdict.outstanding
        )
        comparison = compare_named_base(
            root, args.dictionary_base, current_path.read_bytes(), current_entries=entries, discharged=discharged
        )
        compare_shared_base(root, comparison.merge_base, shared)
        read_base = base_witness_reader(root, comparison.merge_base)
        by_tool = {entry.namespace: entry for entry in entries}
        for item in comparison.successions:
            recorded: dict[str, bytes] = {}
            for case in item.old.cases:
                raw = read_base(item.tool, case.id)
                if raw is None:
                    raise ValueError(f"replaced claim has no base observation: {item.tool.value}/{case.id}")
                recorded[case.id] = raw
            record = next(record for record in records if record.tool == item.tool)
            claims = by_tool[item.tool].claims
            heirs = tuple(claim for claim in claims if isinstance(claim, ReviewedClaim) and claim.id in item.new)
            runs = approved_runs(root, item.tool)
            check_succession(snapshot, record, item.old, runs_of_replaced_claim(item.tool, item.old, recorded, runs), heirs, runs)
        beyond = paths_out_of_reach(entries)
        page = (root / PAGE_PATH).read_text(encoding="utf-8")
        unsent = {item.tool: len(item.unsent) for item in assessments if item.unsent}
        for record in records:
            count = plain_json_count(record.tool.value)
            print(f"tool={record.tool.value} plain_json={count if count is not None else 'not-measured'}")
        generated = with_block(page, render_block(records, verdicts, open_questions(entries), shared.questions, beyond, unsent))
        if args.write_page:
            (root / PAGE_PATH).write_text(generated, encoding="utf-8")
        elif generated != page:
            raise ValueError(f"{PAGE_PATH} differs from the live tools; run this command again with --write-page")
    except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError) as exc:
        print(f"Composer tool dictionary check failed: {exc}", file=sys.stderr)
        return 1
    print(f"named_ref={comparison.named_ref} resolved={comparison.base_commit} merge_base={comparison.merge_base}")
    counts = {kind: sum(verdict.verdict is kind for verdict in verdicts) for kind in InventoryVerdict}
    print(
        f"tools={len(verdicts)} verified={counts[InventoryVerdict.VERIFIED]} divergent={counts[InventoryVerdict.DIVERGENT]} "
        f"inventory_only={counts[InventoryVerdict.INVENTORY_ONLY]}"
    )
    print(completeness(counts[InventoryVerdict.VERIFIED], len(verdicts), len(shared.questions), len(beyond), sum(unsent.values())))
    print(
        f"observations={len(observations)} bootstrap={comparison.bootstrap} "
        f"added={len(comparison.added)} removed={len(comparison.removed)} earned={len(comparison.earned)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
