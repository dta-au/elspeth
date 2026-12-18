"""Behavior tests for the trust-tier ratchet (``scripts/trust_tier_ratchet.py``).

The comparison is line-insensitive and one-directional: new findings block,
removed ones do not. During a merge the baseline is every parent, keyed by the
per-key maximum.
Most tests exercise the comparison on synthetic findings. The wiring tests
drive ``ratchet()`` against a real git repository (real exports, real
``MERGE_HEAD``) with the lint replaced by a fake that reads findings from a
file in the tree it is given; no test spawns the real lint.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import scripts.trust_tier_ratchet as ttr
from scripts.trust_tier_ratchet import (
    LINTS_SOURCE_ROOT,
    RULE_ID,
    SCAN_ROOT,
    VERIFY_MODE,
    VERIFY_MODE_ENV,
    FindingRecord,
    RatchetError,
    compare_corpora,
    format_report,
    lint_environment,
    normalise_path,
    parse_findings,
)

HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"


def _finding(
    path: str = "web/app.py", rule_id: str = "R5", message: str = "isinstance() used: x", *, line: int = 10, severity: str = "error"
) -> FindingRecord:
    return FindingRecord(path=path, rule_id=rule_id, message=message, line=line, column=4, severity=severity)


def test_ratchet_runs_the_same_rule_and_verify_mode_as_the_previous_entry() -> None:
    """The ratchet reproduces the previous entry's arguments and environment; it adds no key handling."""
    env = lint_environment()

    assert RULE_ID == "trust_tier.tier_model"
    assert SCAN_ROOT == "src/elspeth"
    assert env["PYTHONPATH"] == LINTS_SOURCE_ROOT == "elspeth-lints/src"
    assert env[VERIFY_MODE_ENV] == VERIFY_MODE == "shape-only-when-key-missing"
    assert VERIFY_MODE_ENV == "ELSPETH_JUDGE_METADATA_SIGNATURE_VERIFY_MODE"


def test_identical_corpora_pass() -> None:
    head = [_finding(), _finding(path="core/dag.py", rule_id="R6", message="Exception swallowed", line=40)]
    staged = list(head)

    result = compare_corpora(head, staged)

    assert result.exit_code == 0
    assert (result.head_count, result.staged_count, result.added_count, result.removed_count) == (2, 2, 0, 0)


def test_removed_only_passes_and_reports_the_removal() -> None:
    head = [_finding(), _finding(path="core/dag.py", rule_id="R6", message="Exception swallowed", line=40)]
    staged = [head[0]]

    result = compare_corpora(head, staged)

    assert result.exit_code == 0
    assert (result.head_count, result.staged_count, result.added_count, result.removed_count) == (2, 1, 0, 1)


def test_one_added_finding_fails_and_is_printed_verbatim() -> None:
    head = [_finding()]
    new = _finding(path="plugins/new.py", rule_id="R1", message="getattr() with default on owned type", line=7)
    staged = [*head, new]

    result = compare_corpora(head, staged)
    report = format_report(result, head_sha=HEAD_SHA)

    assert result.exit_code == 1
    assert (result.head_count, result.staged_count, result.added_count, result.removed_count) == (1, 2, 1, 0)
    assert f"+ {new.render()}" in report
    assert new.render() == "plugins/new.py:7:4: R1: getattr() with default on owned type"
    assert "FAIL" in report
    assert HEAD_SHA in report


def test_line_number_only_shift_passes() -> None:
    head = [_finding(line=10), _finding(path="core/dag.py", rule_id="R6", message="Exception swallowed", line=40)]
    staged = [_finding(line=13), _finding(path="core/dag.py", rule_id="R6", message="Exception swallowed", line=52)]

    result = compare_corpora(head, staged)

    assert result.exit_code == 0
    assert (result.added_count, result.removed_count) == (0, 0)


def test_a_second_occurrence_of_an_existing_key_counts_as_added() -> None:
    """Keys form a multiset: a duplicate of a standing finding is still a new finding."""
    head = [_finding(line=10)]
    staged = [_finding(line=10), _finding(line=90)]

    result = compare_corpora(head, staged)
    report = format_report(result, head_sha=HEAD_SHA)

    assert result.exit_code == 1
    assert result.added_count == 1
    assert result.added[0].head_multiplicity == 1
    assert result.added[0].staged_multiplicity == 2
    assert "already present 1x in HEAD, 2x staged" in report
    assert f"+ {_finding(line=90).render()}" in report


def test_note_severity_findings_never_gate_but_are_counted() -> None:
    """Mirror the CLI: only non-note severities fail, so a new ``@trust_boundary`` suppression note passes."""
    head = [_finding()]
    staged = [*head, _finding(path="core/x.py", rule_id="R_TB_SUPPRESSED", message="@trust_boundary suppressed R5", severity="note")]

    result = compare_corpora(head, staged)

    assert result.exit_code == 0
    assert (result.head_notes, result.staged_notes, result.added_count) == (0, 1, 0)


def test_passing_report_says_ok_and_carries_the_counts() -> None:
    result = compare_corpora([_finding()], [_finding()])

    report = format_report(result, head_sha=HEAD_SHA)

    assert report.startswith(f"trust-tier ratchet: working tree vs HEAD {HEAD_SHA}\n")
    assert "head 1, staged 1, added 0, removed 0" in report
    assert report.rstrip().endswith("OK: the staged tree adds no trust-tier finding relative to HEAD.")


def test_parse_findings_reads_the_cli_json_shape_and_relativises_absolute_paths(tmp_path: Path) -> None:
    tree_root = tmp_path / "tree"
    tree_root.mkdir()
    payload = (
        "["
        '{"column": 2, "file_path": "web/app.py", "fingerprint": "abc", "line": 5, "message": "m", "rule_id": "R5", '
        '"severity": "error", "suggestion": null},'
        f'{{"column": 0, "file_path": "{tree_root}/elspeth-lints/src/rule.py", "fingerprint": "def", "line": 0, '
        '"message": "Stale map entry", "rule_id": "trust_tier.tier_model", "severity": "error", "suggestion": null}'
        "]"
    )

    findings = parse_findings(payload, tree_root=tree_root)

    assert findings == [
        FindingRecord(path="web/app.py", rule_id="R5", message="m", line=5, column=2, severity="error"),
        FindingRecord(
            path="elspeth-lints/src/rule.py", rule_id="trust_tier.tier_model", message="Stale map entry", line=0, column=0, severity="error"
        ),
    ]


def test_absolute_path_outside_the_tree_is_left_alone(tmp_path: Path) -> None:
    assert normalise_path("/somewhere/else/x.py", tree_root=tmp_path) == "/somewhere/else/x.py"
    assert normalise_path("web/app.py", tree_root=tmp_path) == "web/app.py"


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        '{"file_path": "x"}',
        "[1]",
        '[{"column": 2, "file_path": "x", "line": 5, "message": "m", "rule_id": "R5"}]',
        '[{"column": 2, "file_path": 3, "line": 5, "message": "m", "rule_id": "R5", "severity": "error"}]',
        '[{"column": "2", "file_path": "x", "line": 5, "message": "m", "rule_id": "R5", "severity": "error"}]',
    ],
)
def test_parse_findings_refuses_malformed_documents(payload: str, tmp_path: Path) -> None:
    with pytest.raises(RatchetError):
        parse_findings(payload, tree_root=tmp_path)


def test_non_merge_reports_keep_their_exact_bytes() -> None:
    """Without a merge the report is byte-for-byte the format the hook has always printed."""
    passing = format_report(compare_corpora([_finding()], [_finding()]), head_sha=HEAD_SHA)
    new = _finding(path="plugins/new.py", rule_id="R1", message="getattr() with default on owned type", line=7)
    failing = format_report(compare_corpora([_finding(line=10)], [_finding(line=10), _finding(line=90), new]), head_sha=HEAD_SHA)

    assert passing == (
        f"trust-tier ratchet: working tree vs HEAD {HEAD_SHA}\n"
        "  gating findings: head 1, staged 1, added 0, removed 0\n"
        "  note findings (never gate): head 0, staged 0\n"
        "OK: the staged tree adds no trust-tier finding relative to HEAD.\n"
    )
    assert failing == (
        f"trust-tier ratchet: working tree vs HEAD {HEAD_SHA}\n"
        "  gating findings: head 1, staged 3, added 2, removed 0\n"
        "  note findings (never gate): head 0, staged 0\n"
        "FAIL: the staged tree adds 2 trust-tier finding(s) relative to HEAD:\n"
        "+ plugins/new.py:7:4: R1: getattr() with default on owned type\n"
        "  (key already present 1x in HEAD, 2x staged)\n"
        "+ web/app.py:10:4: R5: isinstance() used: x\n"
        "+ web/app.py:90:4: R5: isinstance() used: x\n"
        "Remove the new finding or, for an honest Tier-3 boundary, stage it for the judge; never hand-edit an allowlist signature.\n"
    )


# --- merge baseline: pure comparison ------------------------------------------------------------

MERGE_SHA_1 = "1111111111111111111111111111111111111111"
MERGE_SHA_2 = "2222222222222222222222222222222222222222"
_A = _finding(message="a")
_B = _finding(message="b")
_C = _finding(message="c")


def test_merge_baseline_is_the_per_key_maximum_over_the_parents() -> None:
    head = [_A, _A]
    merge_parents = [(MERGE_SHA_1, [_A, _B])]

    within = compare_corpora(head, [_A, _A, _B], merge_parents=merge_parents)
    beyond = compare_corpora(head, [_A, _A, _A, _B], merge_parents=merge_parents)

    assert within.exit_code == 0
    assert within.baseline_count == 3
    assert beyond.exit_code == 1
    assert [(entry.occurrences[0].message, entry.head_multiplicity, entry.staged_multiplicity) for entry in beyond.added] == [("a", 2, 3)]


def test_merge_key_present_only_in_the_second_merge_parent_passes() -> None:
    head = [_A]
    staged = [_A, _C]

    result = compare_corpora(head, staged, merge_parents=[(MERGE_SHA_1, [_A]), (MERGE_SHA_2, [_A, _C])])

    assert result.exit_code == 0
    assert [(parent.sha, parent.gating_count) for parent in result.merge_parents] == [(MERGE_SHA_1, 1), (MERGE_SHA_2, 2)]
    # Control: against HEAD alone the same key is added.
    assert compare_corpora(head, staged).exit_code == 1


def test_merge_key_present_in_no_parent_fails() -> None:
    result = compare_corpora([_A], [_A, _B, _C], merge_parents=[(MERGE_SHA_1, [_B])])

    assert result.exit_code == 1
    assert [(entry.occurrences[0].message, entry.head_multiplicity) for entry in result.added] == [("c", 0)]


def test_merge_key_once_in_each_parent_but_twice_staged_fails() -> None:
    """The baseline is the maximum over the parents, not their sum."""
    result = compare_corpora([_A], [_A, _A], merge_parents=[(MERGE_SHA_1, [_A])])

    assert result.exit_code == 1
    assert result.added_count == 1
    assert (result.added[0].head_multiplicity, result.added[0].staged_multiplicity) == (1, 2)


def test_merge_report_names_every_parent_and_the_baseline_rule() -> None:
    result = compare_corpora([_A], [_A, _B, _C], merge_parents=[(MERGE_SHA_1, [_B]), (MERGE_SHA_2, [])])

    report = format_report(result, head_sha=HEAD_SHA)

    assert report.startswith(
        f"trust-tier ratchet: working tree vs HEAD {HEAD_SHA} and MERGE_HEAD {MERGE_SHA_1}, MERGE_HEAD {MERGE_SHA_2}; "
        "baseline is the per-key maximum over the parents\n"
    )
    assert f"  parent HEAD {HEAD_SHA}: gating 1, note 0\n" in report
    assert f"  parent MERGE_HEAD {MERGE_SHA_1}: gating 1, note 0\n" in report
    assert f"  parent MERGE_HEAD {MERGE_SHA_2}: gating 0, note 0\n" in report
    assert "  gating findings: baseline 2, staged 3, added 1, removed 0\n" in report
    assert "FAIL: the staged tree adds 1 trust-tier finding(s) relative to every merge parent:\n" in report
    assert f"+ {_C.render()}\n" in report
    assert f"+ {_B.render()}" not in report


# --- merge baseline: wiring through ratchet() over a real git repository ------------------------

FINDINGS_FILE = "src/elspeth/findings.txt"
FINDING_PATH = "src/elspeth/app.py"


def _fake_tier_model_check(tree_root: Path, *, python: str) -> tuple[list[FindingRecord], str]:
    """Stand-in for the lint: one gating finding per line of the findings file in the tree it is given."""
    messages = (tree_root / FINDINGS_FILE).read_text(encoding="utf-8").splitlines()
    return [
        FindingRecord(path=FINDING_PATH, rule_id=RULE_ID, message=message, line=line, column=0, severity="error")
        for line, message in enumerate(messages, start=1)
    ], ""


def _skip_import_check(tree_root: Path, *, python: str) -> Path:
    return tree_root / LINTS_SOURCE_ROOT


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if check and completed.returncode != 0:
        pytest.fail(f"git {' '.join(args)} exited {completed.returncode}:\n{completed.stdout}{completed.stderr}")
    return completed


def _sha(repo: Path, revision: str = "HEAD") -> str:
    return _git(repo, "rev-parse", revision).stdout.strip()


def _write_findings(tree: Path, messages: list[str]) -> None:
    findings = tree / FINDINGS_FILE
    findings.parent.mkdir(parents=True, exist_ok=True)
    findings.write_text("".join(f"{message}\n" for message in messages), encoding="utf-8")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _sha(repo)


def _merge_head_path(repo: Path) -> Path:
    located = Path(_git(repo, "rev-parse", "--git-path", "MERGE_HEAD").stdout.rstrip("\n"))
    return located if located.is_absolute() else repo / located


def _in_merge(repo: Path) -> bool:
    return _git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0


def _added_messages(result: ttr.RatchetResult) -> list[str]:
    return [finding.message for entry in result.added for finding in entry.occurrences]


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real repository with one base commit carrying the finding ``standing``; only the lint is faked."""
    # Every inherited GIT_* variable goes (GIT_DIR, GIT_COMMON_DIR, GIT_INDEX_FILE, GIT_CONFIG_PARAMETERS, ...):
    # under a git hook or `git -c`, any of them could point this repository's commits at another one.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_MERGE_AUTOEDIT", "no")
    monkeypatch.setattr(ttr, "verify_lints_import_path", _skip_import_check)
    monkeypatch.setattr(ttr, "run_tier_model_check", _fake_tier_model_check)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(repo, "config", key, value)
    _write_findings(repo, ["standing"])
    (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
    _commit_all(repo, "base")
    return repo


def _start_conflicted_merge(repo: Path, *, line_findings: list[str]) -> str:
    """Merge a ``line`` branch into the current branch so that it stops on a conflict, then resolve it in the tree.

    Both sides edit ``conflict.txt``; only the line side edits the findings file,
    so the findings auto-merge to the line's version. The merge is not committed.
    Returns the line's sha.
    """
    _git(repo, "checkout", "-q", "-b", "line")
    _write_findings(repo, line_findings)
    (repo / "conflict.txt").write_text("line\n", encoding="utf-8")
    line_sha = _commit_all(repo, "line")
    _git(repo, "checkout", "-q", "-")
    (repo / "conflict.txt").write_text("lane\n", encoding="utf-8")
    _commit_all(repo, "lane")

    merge = _git(repo, "merge", "line", check=False)

    assert merge.returncode != 0, "the merge must stop on the conflict"
    assert _sha(repo, "MERGE_HEAD") == line_sha
    (repo / "conflict.txt").write_text("resolved\n", encoding="utf-8")
    _git(repo, "add", "conflict.txt")
    return line_sha


def test_wiring_conflicted_merge_finding_carried_only_by_merge_head_passes(git_repo: Path) -> None:
    """Merging the integration line into a lane must not refuse a finding that came in on the line."""
    line_sha = _start_conflicted_merge(git_repo, line_findings=["standing", "from-the-line"])

    outcome = ttr.ratchet(git_repo, python=sys.executable)
    result = outcome[0]

    assert result.exit_code == 0, _added_messages(result)
    assert result.added == ()
    assert (result.head_count, result.staged_count) == (1, 2)
    report = format_report(result, head_sha=outcome[1])
    assert f"MERGE_HEAD {line_sha}" in report
    assert "baseline is the per-key maximum over the parents" in report


def test_wiring_conflicted_merge_finding_in_neither_parent_is_refused(git_repo: Path) -> None:
    _start_conflicted_merge(git_repo, line_findings=["standing", "from-the-line"])
    _write_findings(git_repo, ["standing", "from-the-line", "brand-new"])

    result = ttr.ratchet(git_repo, python=sys.executable)[0]

    assert result.exit_code == 1
    assert _added_messages(result) == ["brand-new"]


def test_wiring_without_merge_a_finding_head_lacks_is_refused(git_repo: Path) -> None:
    _write_findings(git_repo, ["standing", "new-in-tree"])
    assert not _in_merge(git_repo)

    result, head_sha = ttr.ratchet(git_repo, python=sys.executable)

    assert result.exit_code == 1
    assert _added_messages(result) == ["new-in-tree"]
    assert head_sha == _sha(git_repo)
    assert format_report(result, head_sha=head_sha).startswith(f"trust-tier ratchet: working tree vs HEAD {head_sha}\n")


def test_wiring_octopus_merge_finding_carried_only_by_the_second_merge_head_passes(git_repo: Path) -> None:
    _git(git_repo, "checkout", "-q", "-b", "b1")
    (git_repo / "b1.txt").write_text("b1\n", encoding="utf-8")
    b1 = _commit_all(git_repo, "b1")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "checkout", "-q", "-b", "b2")
    _write_findings(git_repo, ["standing", "from-b2"])
    b2 = _commit_all(git_repo, "b2")
    _git(git_repo, "checkout", "-q", "main")
    (git_repo / "lane.txt").write_text("lane\n", encoding="utf-8")
    _commit_all(git_repo, "lane")

    _git(git_repo, "merge", "--no-commit", "--no-ff", "b1", "b2")

    assert _merge_head_path(git_repo).read_text(encoding="utf-8") == f"{b1}\n{b2}\n"
    result = ttr.ratchet(git_repo, python=sys.executable)[0]
    assert result.exit_code == 0, _added_messages(result)
    assert [(parent.sha, parent.gating_count) for parent in result.merge_parents] == [(b1, 1), (b2, 2)]
    assert (result.head_count, result.staged_count) == (1, 2)


def test_wiring_conflicted_merge_in_a_linked_worktree_reads_its_own_merge_head(git_repo: Path, tmp_path: Path) -> None:
    """A linked worktree's MERGE_HEAD lives under the main git dir, not under ``<worktree>/.git``."""
    worktree = tmp_path / "linked"
    _git(git_repo, "worktree", "add", "-q", "-b", "lane", str(worktree))
    line_sha = _start_conflicted_merge(worktree, line_findings=["standing", "from-the-line"])
    merge_head = _merge_head_path(worktree)
    assert merge_head.is_absolute()
    assert merge_head.resolve().is_relative_to((git_repo / ".git" / "worktrees").resolve())
    assert not _in_merge(git_repo)

    result = ttr.ratchet(worktree, python=sys.executable)[0]

    assert result.exit_code == 0, _added_messages(result)
    assert [parent.sha for parent in result.merge_parents] == [line_sha]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty"),
        pytest.param("\n", id="blank-line"),
        pytest.param("not-a-sha\n", id="not-hex"),
        pytest.param("{head}\nnot-a-sha\n", id="second-line-bad"),
        pytest.param("{short}\n", id="abbreviated"),
        pytest.param("0000000000000000000000000000000000000000\n", id="no-such-object"),
        pytest.param("{tree}\n", id="not-a-commit"),
    ],
)
def test_wiring_malformed_merge_head_stops_without_a_verdict(git_repo: Path, content: str, capsys: pytest.CaptureFixture[str]) -> None:
    """A present MERGE_HEAD that names no usable parent fails closed; it never falls back to HEAD alone."""
    head = _sha(git_repo)
    _merge_head_path(git_repo).write_text(content.format(head=head, short=head[:12], tree=_sha(git_repo, "HEAD^{tree}")), encoding="utf-8")

    assert ttr.main(["--repo-root", str(git_repo)]) == 2
    assert "MERGE_HEAD" in capsys.readouterr().err
    with pytest.raises(RatchetError):
        ttr.ratchet(git_repo, python=sys.executable)
