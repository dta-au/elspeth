"""Allowlist governance findings report repository-relative paths, as every other rule does.

Every other rule reports a relative file_path. Governance findings (stale, expired, unused, over-budget allowlist
state) used to report the allowlist file's absolute path, so a report carried the local checkout root and the same
finding differed between two trees by that root alone. Each governance entry point is covered: the core one that
ten rules call, the class allowlist one in audit_evidence, and the trust-boundary filter.
"""

from __future__ import annotations

from pathlib import Path

from elspeth_lints.core.allowlist import Allowlist, PerFileRule
from elspeth_lints.core.allowlist_governance import (
    RULE_STALE_ENTRY,
    RULE_UNUSED_RULE,
    allowlist_governance_findings_for_root,
    governance_display_path,
    repo_relative_governance_paths,
)
from elspeth_lints.core.protocols import Finding
from elspeth_lints.rules.audit_evidence.shared import (
    ClassAllowlist,
    ClassAllowlistEntry,
    class_allowlist_governance_findings_for_root,
)
from elspeth_lints.rules.trust_boundary.shared import filter_allowlisted_findings


def _layout(tmp_path: Path) -> tuple[Path, Path]:
    """A repository whose scan root is src/elspeth and whose allowlist lives under config/cicd, as in the real tree."""
    repo = tmp_path / "repo"
    root = repo / "src" / "elspeth"
    allowlist_dir = repo / "config" / "cicd" / "demo"
    root.mkdir(parents=True)
    allowlist_dir.mkdir(parents=True)
    return root, allowlist_dir


def _unused_rule_allowlist() -> Allowlist:
    return Allowlist(
        entries=[],
        per_file_rules=[PerFileRule(pattern="never/*.py", rules=("demo.rule",), reason="fixture", expires=None, source_file="demo.yaml")],
    )


def test_core_governance_reports_the_allowlist_path_relative_to_the_repository(tmp_path: Path) -> None:
    root, allowlist_dir = _layout(tmp_path)
    findings = allowlist_governance_findings_for_root(
        _unused_rule_allowlist(), allowlist_dir, root=root, allowlist_dir_override=allowlist_dir
    )
    assert [finding.rule_id for finding in findings] == [RULE_UNUSED_RULE]
    assert [finding.file_path for finding in findings] == ["config/cicd/demo/demo.yaml"]


def test_class_governance_reports_the_allowlist_path_relative_to_the_repository(tmp_path: Path) -> None:
    root, allowlist_dir = _layout(tmp_path)
    allowlist = ClassAllowlist(
        entries=[ClassAllowlistEntry(key="demo.Key", owner="tests", reason="fixture", task="tests", expires=None, source_file="demo.yaml")]
    )
    findings = class_allowlist_governance_findings_for_root(allowlist, allowlist_dir, root=root, allowlist_dir_override=allowlist_dir)
    assert [finding.rule_id for finding in findings] == [RULE_STALE_ENTRY]
    assert [finding.file_path for finding in findings] == ["config/cicd/demo/demo.yaml"]


def test_trust_boundary_filter_reports_relative_paths_given_the_scan_root(tmp_path: Path) -> None:
    root, allowlist_dir = _layout(tmp_path)
    with_root = filter_allowlisted_findings([], _unused_rule_allowlist(), allowlist_dir=allowlist_dir, root=root)
    assert [finding.file_path for finding in with_root] == ["config/cicd/demo/demo.yaml"]
    # Without a root the filter cannot know the repository, and the path stays as given (the control for the wiring).
    without_root = filter_allowlisted_findings([], _unused_rule_allowlist(), allowlist_dir=allowlist_dir)
    assert [finding.file_path for finding in without_root] == [(allowlist_dir / "demo.yaml").as_posix()]


def _finding(file_path: str) -> Finding:
    return Finding(rule_id=RULE_UNUSED_RULE, file_path=file_path, line=1, column=0, message="m", fingerprint="0" * 16)


def test_helper_leaves_a_path_outside_the_repository_unchanged(tmp_path: Path) -> None:
    root, allowlist_dir = _layout(tmp_path)
    outside = (tmp_path / "elsewhere" / "x.yaml").as_posix()
    assert [f.file_path for f in repo_relative_governance_paths([_finding(outside)], root=root, allowlist_dir=allowlist_dir)] == [outside]


def test_helper_does_not_strip_to_a_filesystem_root_base(tmp_path: Path) -> None:
    # A scan root and an allowlist that share only "/" have no repository in common: nothing is rewritten.
    allowlist_dir = tmp_path / "allowlists"
    allowlist_dir.mkdir()
    path = (allowlist_dir / "demo.yaml").as_posix()
    assert [f.file_path for f in repo_relative_governance_paths([_finding(path)], root=Path("/proc"), allowlist_dir=allowlist_dir)] == [
        path
    ]


def test_an_allowlist_inside_the_scan_root_is_reported_from_the_repository(tmp_path: Path) -> None:
    # A canonical src/elspeth scan root belongs to the repository two levels up, so an allowlist inside it is
    # src/elspeth/..., the location GitHub and SARIF output must name, not a path relative to the scan root.
    root = tmp_path / "repo" / "src" / "elspeth"
    allowlist_dir = root / "policy"
    allowlist_dir.mkdir(parents=True)
    path = governance_display_path(allowlist_dir / "demo.yaml", root=root, allowlist_dir=allowlist_dir)
    assert path == "src/elspeth/policy/demo.yaml"


def test_an_explicit_repo_root_wins_over_the_scan_root(tmp_path: Path) -> None:
    root = tmp_path / "repo" / "pkg"
    allowlist_dir = root / "policy"
    allowlist_dir.mkdir(parents=True)
    target = allowlist_dir / "demo.yaml"
    assert governance_display_path(target, root=root, allowlist_dir=allowlist_dir) == "policy/demo.yaml"
    explicit = governance_display_path(target, root=root, allowlist_dir=allowlist_dir, repo_root=tmp_path / "repo")
    assert explicit == "pkg/policy/demo.yaml"
