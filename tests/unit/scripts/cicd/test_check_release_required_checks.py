"""Release image publication required-check verifier tests."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from scripts.cicd import check_release_required_checks as verifier
from scripts.cicd.check_release_required_checks import (
    CheckRun,
    CommitStatus,
    RequiredCheckResult,
    RequiredCheckSpec,
    evaluate_required_checks,
    extract_required_checks,
    extract_required_contexts,
)


def test_extract_required_contexts_from_ruleset() -> None:
    """The verifier must use the live ruleset's required-status context list."""
    ruleset = {
        "rules": [
            {"type": "deletion", "parameters": None},
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "CI Success"},
                        {"context": "CodeQL"},
                    ],
                },
            },
        ],
    }

    assert extract_required_contexts(ruleset) == ("CI Success", "CodeQL")


def test_extract_required_checks_preserves_ruleset_integration_ids() -> None:
    """Ruleset app bindings are part of the release-gate security invariant."""
    ruleset = {
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": "CI Success", "integration_id": 15368},
                        {"context": "Future required check"},
                    ],
                },
            },
        ],
    }

    assert extract_required_checks(ruleset) == (
        RequiredCheckSpec(context="CI Success", integration_id=15368),
        RequiredCheckSpec(context="Future required check", integration_id=None),
    )


def test_evaluate_required_checks_rejects_spoofed_evidence_for_app_bound_context() -> None:
    """A same-name status or check from another app must not satisfy an app-bound rule."""
    results = evaluate_required_checks(
        required_contexts=(RequiredCheckSpec(context="CI Success", integration_id=15368),),
        check_runs=[
            CheckRun(
                name="CI Success",
                status="completed",
                conclusion="success",
                html_url="https://example.invalid/spoofed-check",
                app_id=99999,
            ),
        ],
        statuses=[
            CommitStatus(
                context="CI Success",
                state="success",
                target_url="https://example.invalid/spoofed-status",
            )
        ],
    )

    assert results == (
        RequiredCheckResult(
            context="CI Success",
            matched_name=None,
            state="missing",
            url=None,
        ),
    )


def test_evaluate_required_checks_accepts_check_run_from_ruleset_integration() -> None:
    """An app-bound rule is satisfied by a successful check run from the required app."""
    results = evaluate_required_checks(
        required_contexts=(RequiredCheckSpec(context="CI Success", integration_id=15368),),
        check_runs=[
            CheckRun(
                name="CI Success",
                status="completed",
                conclusion="success",
                html_url="https://example.invalid/trusted-check",
                app_id=15368,
            ),
        ],
        statuses=[],
    )

    assert results == (
        RequiredCheckResult(
            context="CI Success",
            matched_name="CI Success",
            state="success",
            url="https://example.invalid/trusted-check",
        ),
    )


def test_evaluate_required_checks_fails_when_required_context_is_missing() -> None:
    """CI Success alone must not authorize image publication."""
    results = evaluate_required_checks(
        required_contexts=(
            "CI Success",
            "CodeQL",
            "Integration Tests",
            "Future required check",
        ),
        check_runs=[
            CheckRun(name="CI Success", status="completed", conclusion="success", html_url="https://example.invalid/ci"),
            CheckRun(name="Analyze Python", status="completed", conclusion="success", html_url="https://example.invalid/codeql"),
        ],
        statuses=[],
    )

    assert results == (
        RequiredCheckResult(
            context="CI Success",
            matched_name="CI Success",
            state="success",
            url="https://example.invalid/ci",
        ),
        RequiredCheckResult(
            context="CodeQL",
            matched_name="Analyze Python",
            state="success",
            url="https://example.invalid/codeql",
        ),
        RequiredCheckResult(
            context="Integration Tests",
            matched_name=None,
            state="missing",
            url=None,
        ),
        RequiredCheckResult(
            context="Future required check",
            matched_name=None,
            state="missing",
            url=None,
        ),
    )


def test_evaluate_required_checks_accepts_all_successful_required_contexts() -> None:
    """Publication can proceed only when every required context has succeeded."""
    results = evaluate_required_checks(
        required_contexts=(
            "CI Success",
            "CodeQL",
            "Integration Tests",
            "Future required check",
        ),
        check_runs=[
            CheckRun(name="CI Success", status="completed", conclusion="success", html_url=None),
            CheckRun(name="Analyze Python", status="completed", conclusion="success", html_url=None),
            CheckRun(name="Integration Tests", status="completed", conclusion="success", html_url=None),
            CheckRun(name="Future required check", status="completed", conclusion="success", html_url=None),
        ],
        statuses=[],
    )

    assert all(result.state == "success" for result in results)


def test_evaluate_required_checks_uses_latest_matching_check_run() -> None:
    """An older success must not mask a newer failed run for the same context."""
    results = evaluate_required_checks(
        required_contexts=("CI Success",),
        check_runs=[
            CheckRun(
                name="CI Success",
                status="completed",
                conclusion="success",
                html_url="https://example.invalid/old",
                completed_at="2026-06-01T00:00:00Z",
            ),
            CheckRun(
                name="CI Success",
                status="completed",
                conclusion="failure",
                html_url="https://example.invalid/new",
                completed_at="2026-06-02T00:00:00Z",
            ),
        ],
        statuses=[],
    )

    assert results == (
        RequiredCheckResult(
            context="CI Success",
            matched_name="CI Success",
            state="failure",
            url="https://example.invalid/new",
        ),
    )


REPO = "dta-au/elspeth"
IMAGE_SHA = "a" * 40
IMAGE_CHECKS_PATH = f"/repos/{REPO}/commits/{IMAGE_SHA}/check-runs"
REQUIRED_CHECKS = {
    "CI Success": "CI Success",
    "CodeQL": "Analyze Python",
    "Future required check": "Future required check",
}


class FakeGitHub:
    """API-shaped data at the network seam; all production proof code runs."""

    def __init__(self) -> None:
        self.resources: dict[str, Any] = {
            f"/repos/{REPO}/rulesets": [{"id": 7, "name": "main", "target": "branch", "enforcement": "active"}],
            f"/repos/{REPO}/rulesets/7": {
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": context} for context in REQUIRED_CHECKS]},
                    }
                ]
            },
            f"/repos/{REPO}/commits/{IMAGE_SHA}/status": {"statuses": []},
        }
        self.checks = [self.check(name) for name in REQUIRED_CHECKS.values()]
        self.pages: list[dict[str, Any]] = [{"check_runs": self.checks}]
        self.calls: list[str] = []

    @staticmethod
    def check(name: str) -> dict[str, Any]:
        return {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "head_sha": IMAGE_SHA,
            "app": {"id": 15368},
            "html_url": "https://example.invalid/check",
            "started_at": "2026-10-04T17:37:00Z",
            "completed_at": "2026-10-04T17:38:00Z",
        }

    def json(self, path: str, *, token: str) -> Any:
        self.calls.append(path)
        return deepcopy(self.resources[path])

    def json_pages(self, path: str, *, token: str, params: Any) -> tuple[Any, ...]:
        self.calls.append(path)
        assert path == IMAGE_CHECKS_PATH
        assert params["per_page"] == "100"
        pages = deepcopy(self.pages)
        total = sum(len(page["check_runs"]) for page in pages)
        for page in pages:
            page.setdefault("total_count", total)
        return tuple(pages)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    api = FakeGitHub()
    monkeypatch.setenv("GH_TOKEN", "fixture")
    monkeypatch.setattr(verifier, "_github_api_json", api.json)
    monkeypatch.setattr(verifier, "_github_api_json_pages", api.json_pages)
    return api


@pytest.mark.parametrize("state", ["failure", "queued", "in_progress", "skipped", "cancelled"])
def test_cli_refuses_non_successful_exact_image_evidence(github: FakeGitHub, state: str, capsys: pytest.CaptureFixture[str]) -> None:
    github.checks[0]["status"] = state if state in {"queued", "in_progress"} else "completed"
    github.checks[0]["conclusion"] = None if state in {"queued", "in_progress"} else state

    assert verifier.main(["--repo", REPO, "--sha", IMAGE_SHA]) == 1
    output = capsys.readouterr()
    assert f"CI Success: {state}" in output.out
    assert "refusing to publish image" in output.err


@pytest.mark.parametrize("status", ["queued", "in_progress", "success", "invalid"])
def test_contradictory_check_success_cannot_pass(github: FakeGitHub, status: str, capsys: pytest.CaptureFixture[str]) -> None:
    github.checks[0]["status"] = status
    github.checks[0]["conclusion"] = "success"

    assert verifier.main(["--repo", REPO, "--sha", IMAGE_SHA]) == 1
    assert "refusing to publish image" in capsys.readouterr().err


def test_proof_uses_all_exact_image_check_pages(github: FakeGitHub) -> None:
    github.pages = [{"check_runs": github.checks[:1]}, {"check_runs": github.checks[1:]}]

    assert verifier.main(["--repo", REPO, "--sha", IMAGE_SHA]) == 0


def test_missing_pages_cannot_hide_newer_refusal(github: FakeGitHub) -> None:
    github.pages[0]["total_count"] = len(github.checks) + 1

    with pytest.raises(ValueError, match="pagination is incomplete"):
        verifier.main(["--repo", REPO, "--sha", IMAGE_SHA])


def test_changed_page_count_invalidates_proof(github: FakeGitHub) -> None:
    github.pages = [
        {"total_count": len(github.checks), "check_runs": github.checks[:1]},
        {"total_count": len(github.checks) + 1, "check_runs": github.checks[1:]},
    ]

    with pytest.raises(ValueError, match="count changed during pagination"):
        verifier.main(["--repo", REPO, "--sha", IMAGE_SHA])


def test_old_late_completion_cannot_mask_a_newer_pending_check() -> None:
    results = evaluate_required_checks(
        required_contexts=("CI Success",),
        check_runs=[
            CheckRun("CI Success", "completed", "success", None, started_at="2026-10-04T17:00:00Z", completed_at="2026-10-04T17:20:00Z"),
            CheckRun("CI Success", "in_progress", None, None, started_at="2026-10-04T17:10:00Z"),
        ],
        statuses=(),
    )
    assert results[0].state == "in_progress"


def test_timestamp_free_queued_direct_check_cannot_hide_behind_success() -> None:
    results = evaluate_required_checks(
        required_contexts=("CI Success",),
        check_runs=[
            CheckRun("CI Success", "completed", "success", None, started_at="2026-10-04T17:00:00Z", completed_at="2026-10-04T17:20:00Z"),
            CheckRun("CI Success", "queued", None, None),
        ],
        statuses=(),
    )
    assert results[0].state == "queued"


@pytest.mark.parametrize("context", REQUIRED_CHECKS)
def test_cli_refuses_missing_exact_image_evidence(github: FakeGitHub, context: str, capsys: pytest.CaptureFixture[str]) -> None:
    github.checks[:] = [check for check in github.checks if check["name"] != REQUIRED_CHECKS[context]]

    assert verifier.main(["--repo", REPO, "--sha", IMAGE_SHA]) == 1
    output = capsys.readouterr()
    assert f"{context}: missing" in output.out
    assert "refusing to publish image" in output.err


def test_cli_accepts_all_required_contexts_on_exact_image_sha(github: FakeGitHub, capsys: pytest.CaptureFixture[str]) -> None:
    assert verifier.main(["--repo", REPO, "--sha", IMAGE_SHA]) == 0
    assert github.calls == [
        f"/repos/{REPO}/rulesets",
        f"/repos/{REPO}/rulesets/7",
        IMAGE_CHECKS_PATH,
        f"/repos/{REPO}/commits/{IMAGE_SHA}/status",
    ]
    assert f"All ruleset-required checks succeeded for {IMAGE_SHA}" in capsys.readouterr().out


@pytest.mark.parametrize("ref", ["main", "v0.8.2", IMAGE_SHA[:7]])
def test_cli_rejects_moving_or_abbreviated_commit_refs(github: FakeGitHub, ref: str) -> None:
    assert verifier.main(["--repo", REPO, "--sha", ref]) == 2
    assert github.calls == []
