#!/usr/bin/env python3
"""Pre-commit ratchet for the trust-tier (``trust_tier.tier_model``) lint corpus.

``elspeth-lints check`` is deliberately fail-closed: it exits 1 whenever the
standing finding corpus is non-empty, and that corpus stays non-empty until the
operator signs the package (AGENTS.md, "Operator signature verification"). Used directly
as a pre-commit entry it therefore refuses every commit that touches its
trigger paths, including commits that strictly shrink the corpus. This script
is the hook's entry instead. It runs the same rule with the same arguments and
environment twice -- over the tree pre-commit is about to commit and over
``git archive HEAD`` (plus once per merged parent during a merge, below) -- and
fails only when the commit would ADD a failing finding that HEAD does not
already carry. The CLI remains available for operator verification; CI does
not run the signed trust-tier check.

Findings are compared as a multiset of line-insensitive keys
``(path, rule id, message)``. Line and column numbers move under unrelated
edits and never count as new; a second occurrence of an identical key does.
Only findings the CLI would fail on take part (every severity except ``note``):
the ``R_TB_SUPPRESSED`` notes that record each ``@trust_boundary`` suppression
appear in the counts but never gate.

The HEAD run extracts ``git archive HEAD`` into a temporary directory and puts
that copy's ``elspeth-lints/src`` on ``PYTHONPATH``, so it sees HEAD's rule
code, HEAD's ``src/elspeth`` and HEAD's allowlists together; the import path is
verified before the rule runs.

While a merge is in progress (the repository has a ``MERGE_HEAD``, located with
``git rev-parse --git-path MERGE_HEAD`` so linked worktrees work), HEAD is only
the first parent, and a finding the merged branch already carries is not new.
The baseline is then every parent: HEAD plus each commit listed in
``MERGE_HEAD`` (more than one for an octopus merge). Each parent is exported
and scanned on its own exactly as HEAD is, and a key counts as added only when
the working tree carries it more times than EVERY parent does: the baseline is
the per-key maximum over the parents, never their sum. A ``MERGE_HEAD`` that is
empty or lists anything but full object ids of existing commits stops the
ratchet without a verdict; it never falls back to HEAD alone.

The working-tree side is whatever is on disk:
the repo-local dispatcher runs pre-commit without stashing, so unstaged edits
are visible here exactly as they are to every sibling whole-repo hook.

Project tooling, not product: no signatures and no key handling. The verify
mode is pinned to ``shape-only-when-key-missing`` for both runs, exactly as the
previous hook entry pinned it, and the operator's HMAC key, when present in the
shell, reaches the rule untouched.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

RULE_ID = "trust_tier.tier_model"
SCAN_ROOT = "src/elspeth"
LINTS_SOURCE_ROOT = "elspeth-lints/src"
VERIFY_MODE_ENV = "ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE"
VERIFY_MODE = "shape-only-when-key-missing"
NON_GATING_SEVERITY = "note"
# A full object id: SHA-1 (40 hex digits) or SHA-256 (64) repositories.
FULL_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

FindingKey = tuple[str, str, str]


class RatchetError(Exception):
    """The ratchet could not produce a verdict (usage or environment failure)."""


@dataclass(frozen=True, slots=True)
class FindingRecord:
    """One lint finding as the ratchet sees it: tree-relative path, no signature fields."""

    path: str
    rule_id: str
    message: str
    line: int
    column: int
    severity: str

    @property
    def key(self) -> FindingKey:
        """Line-insensitive identity: an unrelated edit that shifts lines keeps the key."""
        return (self.path, self.rule_id, self.message)

    @property
    def gates(self) -> bool:
        """Mirror the CLI's exit rule: every severity except ``note`` fails the gate."""
        return self.severity != NON_GATING_SEVERITY

    def render(self) -> str:
        """Same shape as the CLI's text emitter, so an added line is recognisable."""
        return f"{self.path}:{self.line}:{self.column}: {self.rule_id}: {self.message}"


@dataclass(frozen=True, slots=True)
class AddedKey:
    """A key whose staged multiplicity exceeds the baseline's, with every staged occurrence.

    ``head_multiplicity`` is the baseline's multiplicity: HEAD's, or during a
    merge the maximum over the parents.
    """

    head_multiplicity: int
    staged_multiplicity: int
    occurrences: tuple[FindingRecord, ...]


@dataclass(frozen=True, slots=True)
class MergeParentCount:
    """Corpus size of one ``MERGE_HEAD`` parent, scanned from its own export."""

    sha: str
    gating_count: int
    note_count: int


@dataclass(frozen=True, slots=True)
class RatchetResult:
    """Outcome of comparing the staged corpus against the baseline.

    Without a merge the baseline is HEAD's corpus. During a merge
    ``head_count``/``head_notes`` still describe HEAD (the first parent),
    ``merge_parents`` describes each ``MERGE_HEAD`` parent, ``baseline_count``
    is the size of the per-key maximum over all parents, and ``removed_count``
    counts baseline occurrences the staged tree no longer carries.
    """

    head_count: int
    staged_count: int
    head_notes: int
    staged_notes: int
    added: tuple[AddedKey, ...]
    removed_count: int
    baseline_count: int
    merge_parents: tuple[MergeParentCount, ...] = ()

    @property
    def added_count(self) -> int:
        return sum(entry.staged_multiplicity - entry.head_multiplicity for entry in self.added)

    @property
    def exit_code(self) -> int:
        return 1 if self.added else 0


def _gating(findings: Sequence[FindingRecord]) -> list[FindingRecord]:
    return [finding for finding in findings if finding.gates]


def compare_corpora(
    head: Sequence[FindingRecord],
    staged: Sequence[FindingRecord],
    *,
    merge_parents: Sequence[tuple[str, Sequence[FindingRecord]]] = (),
) -> RatchetResult:
    """Staged gating findings must be a sub-multiset of the baseline; anything in surplus is added.

    The baseline is HEAD's gating corpus or, when ``merge_parents`` lists the
    ``MERGE_HEAD`` parents as ``(sha, findings)``, the per-key maximum over HEAD
    and every one of them: a key is added only when the staged tree carries it
    more times than every parent does.
    """
    head_gating = _gating(head)
    staged_gating = _gating(staged)
    baseline = Counter(finding.key for finding in head_gating)
    parent_counts: list[MergeParentCount] = []
    for sha, findings in merge_parents:
        parent_gating = _gating(findings)
        baseline |= Counter(finding.key for finding in parent_gating)
        parent_counts.append(MergeParentCount(sha=sha, gating_count=len(parent_gating), note_count=len(findings) - len(parent_gating)))
    staged_keys = Counter(finding.key for finding in staged_gating)
    surplus = staged_keys - baseline
    deficit = baseline - staged_keys
    added = tuple(
        AddedKey(
            head_multiplicity=baseline[key],
            staged_multiplicity=staged_keys[key],
            occurrences=tuple(finding for finding in staged_gating if finding.key == key),
        )
        for key in sorted(surplus)
    )
    return RatchetResult(
        head_count=len(head_gating),
        staged_count=len(staged_gating),
        head_notes=len(head) - len(head_gating),
        staged_notes=len(staged) - len(staged_gating),
        added=added,
        removed_count=sum(deficit.values()),
        baseline_count=sum(baseline.values()),
        merge_parents=tuple(parent_counts),
    )


ADVICE_LINE = "Remove the new finding or, for an honest Tier-3 boundary, stage it for the judge; never hand-edit an allowlist signature."


def _format_merge_report(result: RatchetResult, *, head_sha: str) -> str:
    """The merge verdict: names every parent and says the baseline is their per-key maximum."""
    merge_names = ", ".join(f"MERGE_HEAD {parent.sha}" for parent in result.merge_parents)
    lines = [
        f"trust-tier ratchet: working tree vs HEAD {head_sha} and {merge_names}; baseline is the per-key maximum over the parents",
        f"  parent HEAD {head_sha}: gating {result.head_count}, note {result.head_notes}",
        *(f"  parent MERGE_HEAD {parent.sha}: gating {parent.gating_count}, note {parent.note_count}" for parent in result.merge_parents),
        (
            f"  gating findings: baseline {result.baseline_count}, staged {result.staged_count}, "
            f"added {result.added_count}, removed {result.removed_count}"
        ),
        f"  note findings (never gate): staged {result.staged_notes}",
    ]
    if not result.added:
        lines.append("OK: the staged tree adds no trust-tier finding relative to the merge parents.")
        return "\n".join(lines) + "\n"
    lines.append(f"FAIL: the staged tree adds {result.added_count} trust-tier finding(s) relative to every merge parent:")
    for entry in result.added:
        if entry.head_multiplicity:
            lines.append(f"  (key already present {entry.head_multiplicity}x in the parent baseline, {entry.staged_multiplicity}x staged)")
        lines.extend(f"+ {finding.render()}" for finding in entry.occurrences)
    lines.append(ADVICE_LINE)
    return "\n".join(lines) + "\n"


def format_report(result: RatchetResult, *, head_sha: str) -> str:
    """Human-readable verdict: counts first, then every added finding verbatim."""
    if result.merge_parents:
        return _format_merge_report(result, head_sha=head_sha)
    lines = [
        f"trust-tier ratchet: working tree vs HEAD {head_sha}",
        (
            f"  gating findings: head {result.head_count}, staged {result.staged_count}, "
            f"added {result.added_count}, removed {result.removed_count}"
        ),
        f"  note findings (never gate): head {result.head_notes}, staged {result.staged_notes}",
    ]
    if not result.added:
        lines.append("OK: the staged tree adds no trust-tier finding relative to HEAD.")
        return "\n".join(lines) + "\n"
    lines.append(f"FAIL: the staged tree adds {result.added_count} trust-tier finding(s) relative to HEAD:")
    for entry in result.added:
        if entry.head_multiplicity:
            lines.append(f"  (key already present {entry.head_multiplicity}x in HEAD, {entry.staged_multiplicity}x staged)")
        lines.extend(f"+ {finding.render()}" for finding in entry.occurrences)
    lines.append(ADVICE_LINE)
    return "\n".join(lines) + "\n"


def normalise_path(raw: str, *, tree_root: Path) -> str:
    """Make an absolute path under ``tree_root`` tree-relative; leave relative paths as emitted."""
    if not os.path.isabs(raw):
        return raw
    resolved = Path(os.path.realpath(raw))
    root = Path(os.path.realpath(tree_root))
    if resolved.is_relative_to(root):
        return resolved.relative_to(root).as_posix()
    return raw


def _field(record: dict[str, object], name: str) -> object:
    if name not in record:
        raise RatchetError(f"lint JSON finding lacks the {name!r} field: {record!r}")
    return record[name]


def _string_field(record: dict[str, object], name: str) -> str:
    value = _field(record, name)
    if not isinstance(value, str):
        raise RatchetError(f"lint JSON finding field {name!r} is not a string: {value!r}")
    return value


def _int_field(record: dict[str, object], name: str) -> int:
    value = _field(record, name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RatchetError(f"lint JSON finding field {name!r} is not an integer: {value!r}")
    return value


def parse_findings(payload: str, *, tree_root: Path) -> list[FindingRecord]:
    """Parse the CLI's ``--format json`` document into owned records."""
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RatchetError(f"lint output is not JSON: {exc}") from exc
    if not isinstance(document, list):
        raise RatchetError(f"lint JSON document is not a list: {type(document).__name__}")
    findings: list[FindingRecord] = []
    for record in document:
        if not isinstance(record, dict):
            raise RatchetError(f"lint JSON finding is not an object: {record!r}")
        findings.append(
            FindingRecord(
                path=normalise_path(_string_field(record, "file_path"), tree_root=tree_root),
                rule_id=_string_field(record, "rule_id"),
                message=_string_field(record, "message"),
                line=_int_field(record, "line"),
                column=_int_field(record, "column"),
                severity=_string_field(record, "severity"),
            )
        )
    return findings


def lint_environment() -> dict[str, str]:
    """The previous hook entry's environment: relative lints path, pinned verify mode, nothing else touched."""
    env = dict(os.environ)
    env["PYTHONPATH"] = LINTS_SOURCE_ROOT
    env[VERIFY_MODE_ENV] = VERIFY_MODE
    return env


def verify_lints_import_path(tree_root: Path, *, python: str) -> Path:
    """Prove the rule code the run will import lives inside ``tree_root``."""
    probe = subprocess.run(
        [python, "-c", "import os, elspeth_lints; print(os.path.realpath(elspeth_lints.__file__))"],
        cwd=tree_root,
        env=lint_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        raise RatchetError(f"could not import elspeth_lints from {tree_root}:\n{probe.stderr}")
    imported = Path(probe.stdout.strip())
    expected = Path(os.path.realpath(tree_root)) / LINTS_SOURCE_ROOT
    if not imported.is_relative_to(expected):
        raise RatchetError(f"elspeth_lints imported from {imported}, expected a module under {expected}")
    return imported


def run_tier_model_check(tree_root: Path, *, python: str) -> tuple[list[FindingRecord], str]:
    """Run the rule exactly as the previous hook entry did; return findings and the run's stderr."""
    completed = subprocess.run(
        [python, "-m", "elspeth_lints.core.cli", "check", "--rules", RULE_ID, "--root", SCAN_ROOT, "--format", "json"],
        cwd=tree_root,
        env=lint_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode not in (0, 1):
        raise RatchetError(f"elspeth-lints check exited {completed.returncode} in {tree_root}:\n{completed.stderr}")
    return parse_findings(completed.stdout, tree_root=tree_root), completed.stderr


def export_revision(repo_root: Path, revision: str, destination: Path) -> str:
    """Extract ``git archive <revision>`` into ``destination``; return the sha the revision names."""
    resolved = subprocess.run(["git", "-C", str(repo_root), "rev-parse", revision], capture_output=True, text=True, check=False)
    if resolved.returncode != 0:
        raise RatchetError(f"git rev-parse {revision} failed in {repo_root}:\n{resolved.stderr}")
    sha = resolved.stdout.strip()
    archive = subprocess.run(["git", "-C", str(repo_root), "archive", "--format=tar", sha], capture_output=True, check=False)
    if archive.returncode != 0:
        raise RatchetError(f"git archive {revision} failed in {repo_root}:\n{archive.stderr.decode(errors='replace')}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(destination, filter="data")
    return sha


def export_head(repo_root: Path, destination: Path) -> str:
    """Extract ``git archive HEAD`` into ``destination``; return HEAD's sha."""
    return export_revision(repo_root, "HEAD", destination)


def merge_head_shas(repo_root: Path) -> tuple[str, ...]:
    """The commits ``MERGE_HEAD`` lists, or ``()`` when no merge is in progress.

    The file is located with ``git rev-parse --git-path`` so a linked worktree's
    own git dir is used. A present file that is empty, unreadable or lists
    anything but full object ids of existing commits raises ``RatchetError``:
    the ratchet never falls back to HEAD alone while a merge is in progress.
    """
    located = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-path", "MERGE_HEAD"], capture_output=True, text=True, check=False
    )
    if located.returncode != 0:
        raise RatchetError(f"git rev-parse --git-path MERGE_HEAD failed in {repo_root}:\n{located.stderr}")
    merge_head = Path(located.stdout.rstrip("\n"))
    if not merge_head.is_absolute():
        merge_head = repo_root / merge_head
    try:
        content = merge_head.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as exc:
        raise RatchetError(f"cannot read {merge_head}: {exc}") from exc
    shas = tuple(content.splitlines())
    if not shas:
        raise RatchetError(f"{merge_head} is empty; cannot establish the merge baseline")
    for sha in shas:
        if FULL_OBJECT_ID.fullmatch(sha) is None:
            raise RatchetError(f"{merge_head} lists {sha!r}, which is not a full object id")
        verified = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if verified.returncode != 0 or verified.stdout.strip() != sha:
            raise RatchetError(f"{merge_head} lists {sha}, which is not a commit in {repo_root}")
    return shas


def _scan_revision(repo_root: Path, revision: str, tree: Path, *, python: str) -> tuple[str, list[FindingRecord]]:
    """Export one revision into ``tree`` and run the rule over it with its own rule code, src and allowlists."""
    tree.mkdir()
    sha = export_revision(repo_root, revision, tree)
    verify_lints_import_path(tree, python=python)
    findings, _stderr = run_tier_model_check(tree, python=python)
    return sha, findings


def _repo_root_from_cwd() -> Path:
    toplevel = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if toplevel.returncode != 0:
        raise RatchetError(f"not inside a git repository:\n{toplevel.stderr}")
    return Path(toplevel.stdout.strip())


def ratchet(repo_root: Path, *, python: str) -> tuple[RatchetResult, str]:
    """Scan the baseline and the working tree and compare; returns the result and HEAD's sha.

    The baseline is HEAD, plus every ``MERGE_HEAD`` parent while a merge is in progress.
    """
    merge_shas = merge_head_shas(repo_root)
    with tempfile.TemporaryDirectory(prefix="trust-tier-ratchet-head-") as scratch:
        head_sha, head_findings = _scan_revision(repo_root, "HEAD", Path(scratch) / "head", python=python)
        merge_parents = [
            _scan_revision(repo_root, sha, Path(scratch) / f"merge-head-{index}", python=python)
            for index, sha in enumerate(merge_shas, start=1)
        ]
    verify_lints_import_path(repo_root, python=python)
    staged_findings, staged_stderr = run_tier_model_check(repo_root, python=python)
    sys.stderr.write(staged_stderr)
    return compare_corpora(head_findings, staged_findings, merge_parents=merge_parents), head_sha


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail only when the staged tree adds a trust-tier finding HEAD (during a merge: every parent) does not have."
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Repository root (default: git rev-parse --show-toplevel)")
    parser.add_argument("--python", default=sys.executable, help="Interpreter for both lint runs (default: this one)")
    args = parser.parse_args(argv)
    try:
        repo_root = args.repo_root if args.repo_root is not None else _repo_root_from_cwd()
        result, head_sha = ratchet(repo_root, python=args.python)
    except RatchetError as exc:
        sys.stderr.write(f"trust-tier ratchet: {exc}\n")
        return 2
    sys.stdout.write(format_report(result, head_sha=head_sha))
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
