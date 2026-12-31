"""The required aggregate reflects deliberate release qualification and producer results."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterator
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.cicd.test_workflow_runner_isolation import _context, _events, _expression, _interpolate
from tests.unit.cicd.workflow_sources import EXECUTABLE_WORKFLOWS, ROOT

ADVISORY_PRODUCERS = {"codeql.yaml": "analyze", "enforce-allowlist-judge-gates.yaml": "check-override-rate"}
REQUIRED_PRODUCERS = {
    "Integration Tests": "integration",
    "Combined coverage": "coverage",
    "Testcontainer (PostgreSQL contention proofs)": "testcontainer",
    "Static analysis": "static-analysis",
    "State-engine catalog and selector validation": "state-engine-validation",
    "Isolated lean profile install": "lean-install",
}
PR_ACTIONS = {"opened", "reopened", "synchronize", "edited", "labeled", "ready_for_review"}
FORK_GUARD = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository"
CHECKOUT_REF = "${{ github.event.pull_request.head.sha || github.sha }}"
RELEASE_REF = "release/0.8.21"
RELEASE_LABEL = "ci:run-release"
PR_REF = "refs/pull/123/merge"
DEPENDABOT = "dependabot[bot]"
DEPENDABOT_HEAD = "dependabot/pip/x"
NO_OP_MESSAGE = f"Release CI not triggered: add the {RELEASE_LABEL} label or mark ready for review."
RECORD_QUALIFICATION = "Record release qualification"
LEAN_INSTALLER = ROOT / "scripts/cicd/check_lean_install.sh"
LEAN_WHEEL = "${wheel[0]}[${install_extras// /,}]"


def _workflow(filename: str = "ci.yaml") -> dict[str, Any]:
    return yaml.safe_load((EXECUTABLE_WORKFLOWS / filename).read_text(encoding="utf-8"))


def _pr(
    action: str,
    *,
    head: str = RELEASE_REF,
    base: str = "main",
    label: str = "",
    fork: bool = False,
    author: str = "developer",
    actor: str | None = None,
    triggering_actor: str | None = None,
    draft: bool = False,
) -> dict[str, Any]:
    context = _context("pull_request", ref=PR_REF, head=head, base=base, action=action, label=label, fork=fork)
    github = context["github"]
    github["actor"] = author if actor is None else actor
    if triggering_actor is not None:
        github["triggering_actor"] = triggering_actor
    github["event"]["pull_request"].update(base={"sha": "b" * 40}, user={"login": author}, draft=draft)
    return context


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in job["steps"] if step["name"] == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


def _evaluate_env(step: dict[str, Any], context: dict[str, Any]) -> dict[str, str]:
    env = os.environ.copy()
    for name, expression in step["env"].items():
        value = _expression(expression, context)
        env[name] = str(value).lower() if isinstance(value, bool) else value
    return env


def _run(script: str, env: dict[str, str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, check=False)


def _gate_outputs(job: dict[str, Any], event: dict[str, Any], output: Path) -> dict[str, str]:
    select = _step(job, "Select CI jobs")
    names = ("run_full", "integration_skip_allowed", "run_lean_install")
    assert job["outputs"] == {name: f"${{{{ steps.{select['id']}.outputs.{name} }}}}" for name in names}
    env = _evaluate_env(select, event)
    env["GITHUB_OUTPUT"] = str(output)
    result = _run(select["run"], env)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = output.read_text(encoding="utf-8").splitlines()
    outputs = dict(line.split("=", 1) for line in lines)
    assert len(outputs) == len(lines) and outputs.keys() == job["outputs"].keys()
    assert set(outputs.values()) <= {"true", "false"}
    return outputs


def _expression_body(condition: str) -> str:
    condition = condition.strip()
    assert condition.startswith("${{") and condition.endswith("}}"), condition
    return " ".join(condition[3:-2].split())


def _gate_context(context: dict[str, Any], **outputs: str) -> dict[str, Any]:
    return {**context, "needs": {"release-gate": {"outputs": outputs}}}


def _checkout_jobs() -> Iterator[tuple[str, dict[str, Any]]]:
    for name, job in _workflow()["jobs"].items():
        if name in {"release-gate", "integration", "ci-success"}:
            continue
        if "uses" in job:
            assert job["uses"] == "./.github/workflows/landscape-long-run.yml", name
            for called_name, called_job in _workflow("landscape-long-run.yml")["jobs"].items():
                yield f"{name}/{called_name}", called_job
        else:
            yield name, job
    for filename, name in ADVISORY_PRODUCERS.items():
        yield f"{filename}/{name}", _workflow(filename)["jobs"][name]


def _run_results(job: dict[str, Any], context: dict[str, Any], results: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert _expression(job["if"], context) is True, "ci-success must run for this event"
    step = _step(job, "Check all jobs passed")
    script = step["run"]
    expressions = re.findall(r"\$\{\{\s*needs\.([a-z0-9-]+)\.result\s*\}\}", script)
    assert len(expressions) == len(set(expressions)) and set(expressions) == set(job["needs"]) == set(results)
    script = _interpolate(script, {"needs": {name: {"result": status} for name, status in results.items()}})
    return _run(script, _evaluate_env(step, context))


def test_ci_success_depends_on_every_required_and_heavy_producer() -> None:
    jobs = _workflow()["jobs"]
    assert next(iter(jobs)) == "release-gate"
    aggregate = jobs["ci-success"]
    # always() keeps a failed or cancelled producer reportable; the rest of the
    # condition is the release gate's own draft hold, kept identical to it.
    gate_hold = _expression_body(jobs["release-gate"]["if"])
    assert gate_hold.startswith("!(") and _expression_body(aggregate["if"]) == f"always() && {gate_hold}"
    assert set(aggregate["needs"]) == set(jobs) - {"ci-success"}
    for check_name, name in {**REQUIRED_PRODUCERS, "CI Success": "ci-success"}.items():
        # GitHub adds the matrix values to the name and leaves an expression as it is
        # when the job is skipped. Either way the branch rule would wait for ever.
        assert [key for key, job in jobs.items() if job["name"] == check_name] == [name]
        assert "strategy" not in jobs[name]


def _scalars(value: Any, location: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _scalars(item, f"{location}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _scalars(item, f"{location}[{index}]")
    else:
        yield location, str(value)


def test_integration_job_does_not_reference_actions_secrets() -> None:
    workflow = _workflow()
    # Workflow-level env reaches every job, so it is scanned with the whole Integration job:
    # run scripts, container, services, env, with and every other field.
    scanned = {"workflow env": workflow.get("env", {}), **{name: workflow["jobs"][name] for name in ("integration", "integration-shard")}}
    secret_reference = re.compile(r"\$\{\{[^}]*?(?<![\w.])secrets\b", re.IGNORECASE)
    for root, value in scanned.items():
        for location, text in _scalars(value, root):
            assert not secret_reference.search(text), f"{location} must not reference Actions secrets"


def test_gate_and_aggregate_run_inline_without_checkout_or_fetch() -> None:
    jobs = _workflow()["jobs"]
    for name in ("release-gate", "integration", "ci-success"):
        job = jobs[name]
        assert "uses" not in job and job["steps"]
        for step in job["steps"]:
            assert "if" not in step, f"{name}: {step['name']} must run unconditionally"
            assert "uses" not in step and "run" in step
            assert not re.search(r"\b(?:git\s+(?:checkout|clone|fetch|pull|switch)|gh\s+(?:pr\s+checkout|repo\s+clone))\b", step["run"])
    reject = _step(jobs["ci-success"], "Reject fork pull requests")
    for fork in (True, False):
        result = _run(reject["run"], _evaluate_env(reject, _pr("opened", fork=fork)))
        assert result.returncode == int(fork), result.stdout + result.stderr


@pytest.mark.parametrize(
    ("event", "pr_head_sha", "expected_sha"),
    [
        pytest.param("pull_request", "a" * 40, "a" * 40, id="pull-request"),
        pytest.param("push", "", "c" * 40, id="push"),
    ],
)
def test_gated_checkouts_use_the_event_commit(event: str, pr_head_sha: str, expected_sha: str) -> None:
    context = _pr("ready_for_review") if event == "pull_request" else _context("push")
    github = context["github"]
    github["sha"] = "c" * 40
    # GitHub resolves the absent PR head SHA on a push to an empty string.
    github["event"]["pull_request"]["head"]["sha"] = pr_head_sha
    for name, job in _checkout_jobs():
        checkouts = [step for step in job["steps"] if step.get("uses", "").partition("@")[0] == "actions/checkout"]
        assert checkouts, f"{name} must have a checkout step"
        for index, checkout in enumerate(checkouts, start=1):
            ref = checkout.get("with", {}).get("ref")
            assert ref == CHECKOUT_REF, f"{name} checkout {index} must set ref to {CHECKOUT_REF}"
            assert _expression(ref, context) == expected_sha, f"{name} checkout {index} resolved the wrong SHA for {event}"


def test_pr_census_compares_against_merge_base(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=CI Census Test", "-c", "user.email=census@example.invalid", "-c", "commit.gpgsign=false", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "--quiet", "--initial-branch=base", "--template=")
    probe = tmp_path / "src/elspeth/web/composer/probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("from typing import Any\n\ndef existing(value: dict[str, Any]) -> None: ...\n", encoding="utf-8")
    git("add", str(probe))
    git("commit", "--quiet", "-m", "Common ancestor with existing census occurrence")
    ancestor = git("rev-parse", "HEAD")

    git("rm", "--quiet", str(probe))
    git("commit", "--quiet", "-m", "Remove the occurrence on the base branch")
    base_tip = git("rev-parse", "HEAD")

    git("switch", "--quiet", "--create", "pr-head", ancestor)
    git("commit", "--quiet", "--allow-empty", "-m", "PR head retains the occurrence")

    uv = tmp_path / "uv"
    uv.write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        '[[ "$#" == 5 && "$1" == run && "$2" == python && "$3" == scripts/check_contracts.py && "$4" == --census-base ]]\n'
        'printf "%s\\n" "$5"\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)

    step = _step(_workflow()["jobs"]["static-analysis"], "Enforce contract alignment")
    context = _pr("ready_for_review")
    context["github"]["event"]["pull_request"]["base"]["sha"] = base_tip
    env = _evaluate_env(step, context)
    env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_REF=PR_REF, PATH=f"{tmp_path}{os.pathsep}{env.get('PATH', os.defpath)}")

    result = _run(step["run"], env, cwd=tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == ancestor, "The census must receive the common ancestor of the PR head and base tip"


@pytest.mark.parametrize(
    ("event", "before", "expected"),
    (("pull_request", "", "b" * 40), ("push", "c" * 40, "c" * 40), ("push", "0" * 40, "refs/remotes/origin/main")),
)
def test_dictionary_step_uses_the_event_base(tmp_path: Path, event: str, before: str, expected: str) -> None:
    job = _workflow()["jobs"]["static-analysis"]
    assert _step(job, "Checkout code")["with"]["fetch-depth"] == 0
    step = _step(job, "Check composer tool dictionary")
    context = _pr("synchronize") if event == "pull_request" else _context("push", ref="refs/heads/RC1")
    if event == "push":
        # The local expression evaluator needs the empty value GitHub
        # supplies for an absent property on a push event.
        context["github"]["event"]["pull_request"]["base"] = {"sha": ""}
    context["github"]["event"]["before"] = before
    env = _evaluate_env(step, context)
    uv = tmp_path / "uv"
    uv.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    uv.chmod(0o755)
    env.update(GITHUB_EVENT_NAME=event, PATH=f"{tmp_path}{os.pathsep}{env['PATH']}")
    result = _run(step["run"], env, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "run",
        "python",
        "-m",
        "scripts.cicd.check_composer_tool_dictionary",
        "--dictionary-base",
        expected,
    ]


def test_head_checkout_jobs_keep_the_fork_guard() -> None:
    outputs = {"run_full": "true", "integration_skip_allowed": "false", "run_lean_install": "true"}
    same_repo = _gate_context(_pr("ready_for_review"), **outputs)
    fork = _gate_context(_pr("ready_for_review", fork=True), **outputs)
    for name, job in _checkout_jobs():
        condition = job.get("if", "success()")
        assert FORK_GUARD in condition, f"{name} must keep the fork guard"
        assert _expression(condition, same_repo) is True, name
        assert _expression(condition, fork) is False, name


def test_shard_evidence_uses_the_checkout_commit() -> None:
    for filename in ("ci.yaml", "landscape-long-run.yml"):
        assert _workflow(filename)["env"].get("CI_CHECKOUT_SHA") == CHECKOUT_REF, filename


@pytest.mark.parametrize("filename", ("ci.yaml", *ADVISORY_PRODUCERS))
def test_release_workflows_keep_pr_updates_without_filtering_paths_or_running_release_pushes(filename: str) -> None:
    events = _events(_workflow(filename))
    assert "workflow_dispatch" not in events
    assert set(events["push"]["branches"]) == {"main", "master", "RC*"}
    assert set(events["pull_request"]["branches"]) == {"main", "master", "RC*", "release/**"}
    assert set(events["pull_request"]["types"]) == PR_ACTIONS, filename
    assert not {"paths", "paths-ignore"} & events["pull_request"].keys()


RELEASE_EVENT_ADMISSION = [
    pytest.param(_pr("opened"), False, False, False, id="release-opened"),
    pytest.param(_pr("synchronize"), False, False, False, id="release-update"),
    pytest.param(_pr("edited"), False, False, False, id="release-edited"),
    pytest.param(_pr("reopened"), False, False, False, id="release-reopened"),
    pytest.param(_pr("labeled", label="documentation"), False, False, False, id="other-label"),
    pytest.param(_pr("labeled", label=RELEASE_LABEL), True, True, True, id="release-label"),
    pytest.param(_pr("opened", head="Release/x"), False, False, False, id="mixed-case-release-head"),
    pytest.param(_pr("opened", base="MAIN"), False, False, False, id="mixed-case-main-base"),
    pytest.param(_pr("labeled", label="CI:Run-Release"), True, True, True, id="mixed-case-release-label"),
    pytest.param(_pr("ready_for_review"), True, True, True, id="release-ready"),
    pytest.param(_pr("opened", head="feature"), True, True, False, id="feature-pr"),
    pytest.param(_pr("labeled", head="feature", label=RELEASE_LABEL), True, True, False, id="feature-release-label"),
    pytest.param(_pr("edited", head="feature"), True, True, False, id="feature-edited"),
    pytest.param(_pr("synchronize", head="dependabot/package", base=RELEASE_REF), True, False, False, id="release-base-pr"),
    pytest.param(_pr("opened", base="master"), True, True, False, id="release-head-other-base"),
    pytest.param(_pr("edited", base="master"), True, True, False, id="release-head-edited-other-base"),
    pytest.param(_pr("ready_for_review", fork=True), False, False, False, id="fork"),
    pytest.param(_context("push"), True, True, True, id="main-push"),
    pytest.param(_context("push", ref="refs/heads/master"), True, True, True, id="master-push"),
    pytest.param(_context("push", ref="refs/heads/RC1"), True, True, True, id="rc-push"),
]


@pytest.mark.parametrize(("event", "run_full", "run_integration", "run_lean_install"), RELEASE_EVENT_ADMISSION)
def test_release_gate_and_producers_follow_event_admission(
    event: dict[str, Any], run_full: bool, run_integration: bool, run_lean_install: bool, tmp_path: Path
) -> None:
    jobs = _workflow()["jobs"]
    gate = jobs["release-gate"]
    assert "needs" not in gate and _expression(gate["if"], event) is True
    assert _expression(jobs["ci-success"]["if"], event) is True
    outputs = _gate_outputs(gate, event, tmp_path / "output")
    assert outputs["run_full"] == str(run_full).lower()
    assert outputs["run_lean_install"] == str(run_lean_install).lower()
    expected_jobs = {"integration-shard": run_integration, "integration": run_integration, "lean-install": run_lean_install}
    for name, job in jobs.items():
        if name in {"ci-success", "release-gate"}:
            continue
        assert "release-gate" in job.get("needs", []), f"{name} must declare release-gate in needs"
        assert FORK_GUARD in job["if"], name
        assert _expression(job["if"], _gate_context(event, **outputs)) is expected_jobs.get(name, run_full), name
        assert not _expression(
            job["if"], _gate_context(event, run_full="false", integration_skip_allowed="false", run_lean_install="true")
        ), name
        fork = _gate_context(_pr("ready_for_review", fork=True), run_full="true", integration_skip_allowed="false", run_lean_install="true")
        assert not _expression(job["if"], fork), name
    for filename, name in ADVISORY_PRODUCERS.items():
        assert _expression(_workflow(filename)["jobs"][name]["if"], event) is run_full, name
    judge = _workflow("enforce-allowlist-judge-gates.yaml")["jobs"]["judge-gates-success"]
    github = event["github"]
    fork_pr = (
        github["event_name"] == "pull_request" and github["event"]["pull_request"]["head"]["repo"]["full_name"] != github["repository"]
    )
    statuses = ("success", "failure", "cancelled", "skipped", "timed_out") if run_full else ("skipped",)
    for status in statuses:
        context = {**event, "needs": {"check-override-rate": {"result": status}}}
        assert _expression(judge["if"], context) is (status != "skipped" or fork_pr), status
    if event["github"]["event_name"] == "pull_request" and run_full:
        census = _step(jobs["static-analysis"], "Enforce contract alignment")
        assert _evaluate_env(census, event)["CENSUS_BASE"] == "b" * 40


def _started_jobs(jobs: dict[str, Any], event: dict[str, Any], tmp_path: Path) -> set[str]:
    """Jobs GitHub starts for the event; a skipped job takes no runner.

    A condition without a status function also requires every needed job to
    have run; always(), cancelled() and failure() remove that requirement.
    """
    needs: dict[str, Any] = {}
    started: set[str] = set()
    for name, job in jobs.items():
        dependencies = job.get("needs", [])
        dependencies = [dependencies] if isinstance(dependencies, str) else dependencies
        assert set(dependencies) <= needs.keys(), f"{name} needs a job declared after it"
        condition = job.get("if", "success()")
        runs = _expression(condition, {**event, "needs": needs}) is True
        if not re.search(r"\b(?:always|cancelled|failure)\(\)", condition):
            runs = runs and set(dependencies) <= started
        outputs = dict.fromkeys(job.get("outputs", {}), "")
        if runs:
            started.add(name)
            if name == "release-gate":
                outputs = _gate_outputs(job, event, tmp_path / "output")
        needs[name] = {"result": "success" if runs else "skipped", "outputs": outputs}
    return started


DRAFT_RELEASE_HOLDS = [
    pytest.param(_pr("opened", draft=True), id="draft-release-opened"),
    pytest.param(_pr("synchronize", draft=True), id="draft-release-push"),
    pytest.param(_pr("edited", draft=True), id="draft-release-edited"),
    pytest.param(_pr("reopened", draft=True), id="draft-release-reopened"),
    pytest.param(_pr("labeled", label="documentation", draft=True), id="draft-release-other-label"),
    pytest.param(_pr("synchronize", head="Release/x", draft=True), id="draft-mixed-case-release-push"),
]


@pytest.fixture
def curl_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    curl = tmp_path / "curl"
    curl.write_text('#!/usr/bin/env bash\nset -eu\nprintf "%s\\n" curl "$@" >> curl-requests\n', encoding="utf-8")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    return tmp_path / "curl-requests"


@pytest.mark.parametrize("run_full", [pytest.param("false", id="false"), pytest.param("", id="empty")])
def test_release_qualification_refuses_without_full_ci(run_full: str, tmp_path: Path, curl_requests: Path) -> None:
    record = _step(_workflow()["jobs"]["ci-success"], RECORD_QUALIFICATION)
    env = {
        **os.environ,
        "RUN_FULL": run_full,
        "GH_TOKEN": "qualification-test-token",
        "CI_CHECKOUT_SHA": "a" * 40,
        "GITHUB_REPOSITORY": "dta-au/elspeth",
        "GITHUB_SERVER_URL": "https://github.example.test",
        "GITHUB_RUN_ID": "12345",
    }
    result = _run(record["run"], env, cwd=tmp_path)
    assert result.returncode != 0, result.stdout + result.stderr
    assert not curl_requests.exists()


@pytest.mark.parametrize("producer_result", ["success", "failure"])
@pytest.mark.parametrize(
    ("event", "expected_qualified"),
    [
        *(pytest.param(row.values[0], row.values[1], id=row.id) for row in RELEASE_EVENT_ADMISSION),
        pytest.param(_pr("synchronize", head=DEPENDABOT_HEAD, author=DEPENDABOT), True, id="dependabot-synchronize"),
        *(pytest.param(row.values[0], False, id=row.id) for row in DRAFT_RELEASE_HOLDS),
    ],
)
def test_release_qualification_posts_exactly_when_ci_success_passes(
    event: dict[str, Any], expected_qualified: bool, producer_result: str, tmp_path: Path, curl_requests: Path
) -> None:
    event = deepcopy(event)
    github = event["github"]
    github.update(sha="c" * 40, token="qualification-test-token")
    # Actions resolves the absent pull-request SHA on pushes to an empty string.
    head_sha = "a" * 40 if github["event_name"] == "pull_request" else ""
    github["event"]["pull_request"]["head"]["sha"] = head_sha

    workflow = _workflow()
    jobs = workflow["jobs"]
    aggregate = jobs["ci-success"]
    started = _started_jobs(jobs, event, tmp_path)
    ci_success_ok = False
    if "ci-success" in started:
        outputs = _gate_outputs(jobs["release-gate"], event, tmp_path / "gate-output")
        context = _gate_context(event, **outputs)
        results = {name: "success" if name in started else "skipped" for name in aggregate["needs"]}
        if "testcontainer" in started:
            results["testcontainer"] = producer_result

        reject = _step(aggregate, "Reject fork pull requests")
        fork_result = _run(reject["run"], _evaluate_env(reject, context))
        check_result = _run_results(aggregate, context, results)
        ci_success_ok = fork_result.returncode == 0 and check_result.returncode == 0

        record = _step(aggregate, RECORD_QUALIFICATION)
        env = _evaluate_env({"env": {"CI_CHECKOUT_SHA": workflow["env"]["CI_CHECKOUT_SHA"], **record["env"]}}, context)
        env.update(
            GITHUB_REPOSITORY=github["repository"],
            GITHUB_SERVER_URL="https://github.example.test",
            GITHUB_RUN_ID="12345",
            GITHUB_SHA=github["sha"],
        )

        # Bash -e models the implicit success() on this step using the two
        # preceding steps' actual exit codes.
        script = f"(exit {fork_result.returncode})\n(exit {check_result.returncode})\n{record['run']}"
        result = _run(script, env, cwd=tmp_path)
        assert (result.returncode == 0) is ci_success_ok, result.stdout + result.stderr

    args = curl_requests.read_text(encoding="utf-8").splitlines() if curl_requests.exists() else []
    request_count = args.count("curl")
    posted = request_count == 1
    assert request_count <= 1, args
    assert posted == ci_success_ok
    # The admission table supplies independent positive and negative controls.
    assert ci_success_ok is (expected_qualified and producer_result == "success")
    if posted:
        assert args[-1] == f"https://api.github.com/repos/{github['repository']}/statuses/{head_sha or github['sha']}"
        assert args[args.index("--request") + 1] == "POST"
        headers = {value for option, value in pairwise(args) if option == "--header"}
        assert {
            "Authorization: Bearer qualification-test-token",
            "Accept: application/vnd.github+json",
            "X-GitHub-Api-Version: 2022-11-28",
            "Content-Type: application/json",
        } <= headers
        payload = json.loads(args[args.index("--data") + 1])
        assert payload["state"] == "success"
        assert payload["context"] == "release-qualified"
        assert payload["description"]
        assert payload["target_url"] == "https://github.example.test/dta-au/elspeth/actions/runs/12345"


def test_release_qualification_is_last_and_only_ci_success_can_write_statuses() -> None:
    workflow = _workflow()
    aggregate = workflow["jobs"]["ci-success"]
    check = _step(aggregate, "Check all jobs passed")
    record = _step(aggregate, RECORD_QUALIFICATION)
    assert aggregate["steps"][-1] is record
    assert aggregate["steps"].index(check) < aggregate["steps"].index(record)
    assert "if" not in record
    assert "${{" not in record["run"]
    assert "CI_CHECKOUT_SHA" not in aggregate.get("env", {})
    assert record["env"] == {"RUN_FULL": check["env"]["RUN_FULL"], "GH_TOKEN": "${{ github.token }}"}
    assert aggregate.get("permissions") == {"statuses": "write"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["release-gate"]["permissions"] == {}
    for filename in ("ci.yaml", *ADVISORY_PRODUCERS):
        candidate = _workflow(filename)
        for name, scope in [(filename, candidate), *candidate["jobs"].items()]:
            if (filename, name) != ("ci.yaml", "ci-success"):
                permissions = scope.get("permissions", {})
                assert permissions not in ("read-all", "write-all") and "statuses" not in permissions, (filename, name)


@pytest.mark.parametrize("event", DRAFT_RELEASE_HOLDS)
@pytest.mark.parametrize("filename", ("ci.yaml", *ADVISORY_PRODUCERS))
def test_a_draft_release_update_starts_no_job(filename: str, event: dict[str, Any], tmp_path: Path) -> None:
    assert _started_jobs(_workflow(filename)["jobs"], event, tmp_path) == set()


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_pr("labeled", label=RELEASE_LABEL, draft=True), id="draft-release-label"),
        pytest.param(_pr("labeled", label="CI:Run-Release", draft=True), id="draft-mixed-case-release-label"),
        pytest.param(_pr("ready_for_review", draft=True), id="draft-flag-on-ready-for-review"),
        pytest.param(_pr("ready_for_review"), id="release-ready"),
        pytest.param(_pr("synchronize"), id="non-draft-release-push"),
        pytest.param(_pr("opened"), id="non-draft-release-opened"),
        pytest.param(_pr("synchronize", base="master", draft=True), id="draft-release-push-other-base"),
        pytest.param(_pr("synchronize", head="feature", draft=True), id="draft-feature-push"),
        pytest.param(_pr("synchronize", head=DEPENDABOT_HEAD, author=DEPENDABOT, draft=True), id="draft-dependabot-push"),
        pytest.param(_pr("synchronize", fork=True, draft=True), id="draft-fork-release-push"),
        pytest.param(_context("push"), id="main-push"),
        pytest.param(_context("push", ref="refs/heads/RC1"), id="rc-push"),
    ],
)
def test_only_a_draft_release_update_is_held(event: dict[str, Any], tmp_path: Path) -> None:
    # Everything else reaches the gate and the aggregate as before; which
    # producers run is the admission table's business.
    assert {"release-gate", "ci-success"} <= _started_jobs(_workflow()["jobs"], event, tmp_path)


def test_lean_install_runs_the_shared_script_without_a_matrix_or_uv_cache() -> None:
    job = _workflow()["jobs"]["lean-install"]
    assert "strategy" not in job
    assert job["timeout-minutes"] == 40
    setup_uv = _step(job, "Install uv")["with"]
    assert setup_uv == {"version": "${{ env.UV_VERSION }}", "checksum": "${{ env.UV_SHA256 }}", "enable-cache": False}
    check = _step(job, "Check isolated lean profile install")
    assert check["run"] == 'bash scripts/cicd/check_lean_install.sh "$RUNNER_TEMP/lean-venv"'
    assert "if" not in check and "continue-on-error" not in check


def _lean_shell_function_command(script: str, name: str) -> list[str]:
    commands = re.findall(rf"(?m)^{name}\(\) \{{\n    ([^\n]+)\n\}}$", script.replace("\\\n", " "))
    assert len(commands) == 1, (name, commands)
    return shlex.split(commands[0], comments=True)


def _assert_lean_interpreter_path_resolves_symlinks(script: str) -> None:
    resolutions = re.findall(r"(?m)^    python_on_path=\$\(([^\n]+)\)$", script)
    assert len(resolutions) == 1, resolutions
    command = shlex.split(resolutions[0], comments=True)
    assert command == ["realpath", "--", "$python_on_path"], command


def test_lean_installer_resolves_interpreter_symlinks_for_uv_path() -> None:
    _assert_lean_interpreter_path_resolves_symlinks(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_uv_isolated(script: str) -> None:
    command = _lean_shell_function_command(script, "run_uv")
    assert command[:2] == ["env", "-i"], command
    assert command[-2:] == ["$uv_bin", "$@"], command
    assert "UV_PYTHON_PREFERENCE=only-system" in command[2:-2], command


def test_lean_installer_uv_uses_an_explicit_environment() -> None:
    _assert_lean_uv_isolated(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_uv_calls_use_wrapper(script: str) -> None:
    calls = re.findall(r'(?m)^[ \t]*(?:build_python=\$\()?((?:run_uv|uv|"\$uv_bin") [^\n]+)', script.replace("\\\n", " "))
    commands = [shlex.split(call, comments=True) for call in calls]
    assert all(command[0] == "run_uv" for command in commands), commands
    operations = [command[1:3] if command[1] in {"python", "pip"} else command[1:2] for command in commands]
    assert operations == [["python", "find"], ["venv"], ["pip", "install"], ["build"], ["export"], ["pip", "sync"], ["pip", "install"]]


def test_lean_installer_routes_every_uv_operation_through_the_wrapper() -> None:
    _assert_lean_uv_calls_use_wrapper(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_uv_pip_flags(script: str, verb: str, artifact: str, flags: tuple[str, ...]) -> None:
    commands = []
    for line in script.replace("\\\n", " ").splitlines():
        if artifact in line:
            tokens = shlex.split(line, comments=True)
            if verb in tokens and artifact in tokens:
                commands.append(tokens)
    assert len(commands) == 1, (verb, artifact, commands)
    (command,) = commands
    assert command[:3] == ["run_uv", "pip", verb], command
    assert {"--no-config", *flags} <= set(command), command


@pytest.mark.parametrize(
    ("verb", "artifact", "flags"),
    [
        pytest.param("install", "$venv/parser-requirements.txt", ("--require-hashes",), id="parser-bootstrap"),
        pytest.param("sync", "$venv/requirements.txt", ("--require-hashes",), id="hashed-closure"),
        pytest.param("install", LEAN_WHEEL, ("--offline", "--no-index"), id="offline-wheel"),
    ],
)
def test_lean_installer_uv_pip_uses_required_flags(verb: str, artifact: str, flags: tuple[str, ...]) -> None:
    _assert_lean_uv_pip_flags(LEAN_INSTALLER.read_text(encoding="utf-8"), verb, artifact, flags)


def _assert_lean_inventory_brackets_wheel_admission(script: str) -> None:
    commands = []
    for line in script.replace("\\\n", " ").splitlines():
        if line.startswith("check_distribution_inventory ") or (line.startswith("run_uv pip install ") and LEAN_WHEEL in line):
            commands.append(shlex.split(line, comments=True))
    assert len(commands) == 3, commands
    record, admit, verify = commands
    assert record == ["check_distribution_inventory", "record", "$run_dir/distributions.json"], record
    assert admit[:3] == ["run_uv", "pip", "install"] and LEAN_WHEEL in admit, admit
    assert verify == ["check_distribution_inventory", "verify", "$run_dir/distributions.json"], verify


def test_lean_installer_checks_inventory_before_and_after_wheel_admission() -> None:
    _assert_lean_inventory_brackets_wheel_admission(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_inventory_uses_clean_environment(script: str) -> None:
    commands = re.findall(r"(?m)^check_distribution_inventory\(\) \{\n    ([^\n]+)$", script)
    assert len(commands) == 1, commands
    command = shlex.split(commands[0], comments=True)
    assert command[:2] == ["clean", "$python"], command


def test_lean_installer_runs_inventory_in_clean_environment() -> None:
    _assert_lean_inventory_uses_clean_environment(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_claim_has_cleanup_trap(script: str) -> None:
    trap = script.find("""\ntrap 'if "$owned"; then rm -rf -- "$venv" || exit 1; fi' EXIT\n""")
    claim = script.find("\n(trap '' HUP INT TERM; exec mkdir -m 700 -- \"$venv\")\n")
    assert 0 <= trap < claim, "Arm the cleanup trap before claiming the venv path"
    ownership = script.find("\nowned=true\n")
    signal_rearm = script.find("\ntrap 'exit 129' HUP\n")
    assert claim < ownership < signal_rearm, "Record ownership after claiming the venv path and before restoring signal exits"


def test_lean_installer_arms_cleanup_before_claiming_the_venv() -> None:
    _assert_lean_claim_has_cleanup_trap(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_cli_help_disables_dotenv(script: str, label: str, command: tuple[str, ...]) -> None:
    probes = [shlex.split(line, comments=True) for line in script.splitlines() if line.startswith(f"probe '{label}' ")]
    assert probes == [["probe", label, "$venv/bin/elspeth", "--no-dotenv", *command, "--help"]], probes


@pytest.mark.parametrize(
    ("label", "command"),
    [pytest.param("elspeth --help", (), id="root-help"), pytest.param("elspeth web --help", ("web",), id="web-help")],
)
def test_lean_installer_cli_help_disables_dotenv(label: str, command: tuple[str, ...]) -> None:
    _assert_lean_cli_help_disables_dotenv(LEAN_INSTALLER.read_text(encoding="utf-8"), label, command)


def _assert_lean_probes_disable_litellm_dotenv(script: str) -> None:
    command = _lean_shell_function_command(script, "clean")
    assert command[:2] == ["env", "-i"] and command[-1] == "$@", command
    assert "LITELLM_MODE=PRODUCTION" in command[2:-1], command


def test_lean_installer_probes_disable_litellm_dotenv() -> None:
    _assert_lean_probes_disable_litellm_dotenv(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_probe_uses_clean_environment(script: str) -> None:
    bodies = re.findall(r"(?ms)^probe\(\) \{\n(.*?)^\}$", script)
    assert len(bodies) == 1, bodies
    commands = re.findall(r"(?m)^    if (.+); then$", bodies[0])
    assert len(commands) == 1, commands
    command = shlex.split(commands[0], comments=True)
    assert command[:2] == ["clean", "$@"], command


def test_lean_installer_runs_probes_in_clean_environment() -> None:
    _assert_lean_probe_uses_clean_environment(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _assert_lean_startup_probe_disables_dotenv(script: str) -> None:
    probes = re.findall(r"""(?ms)^probe 'web command startup' "\$python" -IB - <<'PY'\n(.*?)^PY$""", script)
    assert len(probes) == 1, probes
    assert '    app(["--no-dotenv", "web", "--auth", "local"], standalone_mode=False)' in probes[0].splitlines(), probes[0]
    assert "serve.assert_called_once()" in probes[0].splitlines(), probes[0]


def test_lean_installer_cli_startup_disables_dotenv() -> None:
    _assert_lean_startup_probe_disables_dotenv(LEAN_INSTALLER.read_text(encoding="utf-8"))


def _read_lean_extras(workflow_path: Path) -> subprocess.CompletedProcess[str]:
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
    return subprocess.run(
        ["bash", "scripts/cicd/check_lean_install.sh", "--read-extras", str(workflow_path)],
        cwd=ROOT,
        env={**os.environ, "PATH": path},
        capture_output=True,
        text=True,
        check=False,
    )


def test_lean_extras_reader_reads_the_image_verification_step() -> None:
    result = _read_lean_extras(EXECUTABLE_WORKFLOWS / "build-push.yaml")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "webui llm aws postgres"


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("remove-assignment", "Expected exactly one INSTALL_EXTRAS= line in step 'Verify lean PostgreSQL image contract', found 0"),
        ("duplicate-assignment", "Expected exactly one INSTALL_EXTRAS= line in step 'Verify lean PostgreSQL image contract', found 2"),
        ("rename-step", "Expected exactly one step named 'Verify lean PostgreSQL image contract', found 0"),
    ],
)
def test_lean_extras_reader_fails_closed_on_image_workflow_changes(mutation: str, message: str, tmp_path: Path) -> None:
    workflow = _workflow("build-push.yaml")
    step = _step(workflow["jobs"]["build-push"], "Verify lean PostgreSQL image contract")
    if mutation == "rename-step":
        step["name"] += " (renamed)"
    else:
        (assignment,) = (line for line in step["run"].splitlines(keepends=True) if line.startswith("INSTALL_EXTRAS="))
        replacement = assignment * 2 if mutation == "duplicate-assignment" else ""
        step["run"] = step["run"].replace(assignment, replacement, 1)
    workflow_copy = tmp_path / "build-push.yaml"
    workflow_copy.write_text(yaml.safe_dump(workflow, sort_keys=False), encoding="utf-8")

    result = _read_lean_extras(workflow_copy)

    assert result.returncode != 0, result.stdout
    assert result.stderr.strip() == message
    assert not result.stdout


def test_workflow_interpolation_evaluates_multiline_expressions_and_rejects_incomplete_ones() -> None:
    context = _pr("ready_for_review")
    group = "${{ github.workflow }}-${{\n  github.ref\n}}"
    assert _interpolate(group, context) == f"CI-{PR_REF}"
    with pytest.raises(AssertionError, match="unresolved workflow expression"):
        _interpolate("${{ github.workflow }}-${{ github.ref", context)


@pytest.mark.parametrize(
    ("event", "suffix"),
    [
        pytest.param(_pr("labeled", label=RELEASE_LABEL), "-release-run", id="release-label"),
        pytest.param(_pr("ready_for_review"), "-release-run", id="ready-for-review"),
        pytest.param(_pr("labeled", head="Release/x", label="CI:Run-Release"), "-release-run", id="mixed-case-release-label"),
        pytest.param(_pr("synchronize"), "-release-run", id="synchronize"),
        pytest.param(_pr("opened"), "", id="opened"),
        pytest.param(_pr("edited"), "", id="edited"),
        pytest.param(_pr("labeled", label="documentation"), "", id="other-label"),
        pytest.param(_pr("synchronize", head="feature"), "", id="feature-synchronize"),
        pytest.param(_pr("synchronize", base="master"), "", id="other-base-synchronize"),
        pytest.param(_pr("synchronize", draft=True), "-release-run", id="draft-synchronize"),
        pytest.param(_pr("opened", draft=True), "-draft-hold", id="draft-opened"),
        pytest.param(_pr("edited", draft=True), "-draft-hold", id="draft-edited"),
        pytest.param(_pr("reopened", draft=True), "-draft-hold", id="draft-reopened"),
        pytest.param(_pr("labeled", label="documentation", draft=True), "-draft-hold", id="draft-other-label"),
        pytest.param(_pr("labeled", label=RELEASE_LABEL, draft=True), "-release-run", id="draft-release-label"),
        pytest.param(_pr("ready_for_review", draft=True), "-release-run", id="draft-flag-on-ready-for-review"),
        pytest.param(_pr("synchronize", base="master", draft=True), "", id="draft-other-base-synchronize"),
        pytest.param(_pr("synchronize", fork=True, draft=True), "-release-run", id="draft-fork-synchronize"),
    ],
)
def test_deliberate_release_events_have_their_own_concurrency_group(event: dict[str, Any], suffix: str) -> None:
    for filename in ("ci.yaml", *ADVISORY_PRODUCERS):
        workflow = _workflow(filename)
        concurrency = workflow["concurrency"]
        workflow_name = workflow["name"]
        context = {**event, "github": {**event["github"], "workflow": workflow_name}}
        group = _interpolate(concurrency["group"], context)
        assert group == f"{workflow_name}-{PR_REF}{suffix}", filename
        cancel = concurrency["cancel-in-progress"]
        assert (cancel if isinstance(cancel, bool) else _expression(cancel, context)) is True, filename


@pytest.mark.parametrize("filename", ("ci.yaml", *ADVISORY_PRODUCERS))
def test_draft_release_push_cancels_previous_qualification(filename: str) -> None:
    workflow = _workflow(filename)
    concurrency = workflow["concurrency"]

    def group_for(event: dict[str, Any], head_sha: str) -> str:
        github = event["github"]
        github["workflow"] = workflow["name"]
        github["event"]["pull_request"]["head"]["sha"] = head_sha
        return _interpolate(concurrency["group"], event)

    previous_head = "a" * 40
    next_head = "b" * 40
    labeled_group = group_for(_pr("labeled", label=RELEASE_LABEL, draft=True), previous_head)
    assert group_for(_pr("synchronize", draft=True), next_head) == labeled_group
    assert group_for(_pr("edited", draft=True), next_head) != labeled_group
    assert concurrency["cancel-in-progress"] is True


@pytest.mark.parametrize(
    ("head", "producer_result", "expected_status"),
    [
        pytest.param(RELEASE_REF, "skipped", 1, id="release-edited"),
        pytest.param("feature", "success", 0, id="feature-edited-success"),
        pytest.param("feature", "failure", 1, id="feature-edited-failure"),
    ],
)
def test_ci_success_reports_a_verdict_on_pr_edits(head: str, producer_result: str, expected_status: int, tmp_path: Path) -> None:
    jobs = _workflow()["jobs"]
    event = _pr("edited", head=head)
    outputs = _gate_outputs(jobs["release-gate"], event, tmp_path / "output")
    aggregate = jobs["ci-success"]
    results = dict.fromkeys(aggregate["needs"], producer_result)
    results["release-gate"] = "success"
    results["lean-install"] = "skipped"
    result = _run_results(aggregate, _gate_context(event, **outputs), results)
    assert result.returncode == expected_status, result.stdout + result.stderr
    if producer_result == "skipped":
        assert NO_OP_MESSAGE in result.stdout


def test_ci_success_requires_full_ci_admission() -> None:
    aggregate = _workflow()["jobs"]["ci-success"]
    context = _gate_context(_pr("synchronize"), run_full="false", integration_skip_allowed="false", run_lean_install="false")
    for status in ("success", "skipped"):
        results = dict.fromkeys(aggregate["needs"], status)
        results["release-gate"] = "success"
        result = _run_results(aggregate, context, results)
        assert result.returncode == 1 and NO_OP_MESSAGE in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("run_lean_install", "expected_status"),
    [
        pytest.param("false", 0, id="explicit-exclusion"),
        pytest.param("true", 1, id="admitted"),
        pytest.param("", 1, id="missing-output"),
        pytest.param("False", 1, id="malformed-output"),
    ],
)
def test_ci_success_requires_explicit_lean_exclusion_for_a_skip(run_lean_install: str, expected_status: int) -> None:
    aggregate = _workflow()["jobs"]["ci-success"]
    event = _pr("opened", head="feature")
    context = _gate_context(event, run_full="true", integration_skip_allowed="false", run_lean_install=run_lean_install)
    results = dict.fromkeys(aggregate["needs"], "success")
    result = _run_results(aggregate, context, {**results, "lean-install": "skipped"})
    assert result.returncode == expected_status, result.stdout + result.stderr
    if expected_status == 1:
        assert "Isolated lean profile install did not pass (result: skipped)" in result.stdout


@pytest.mark.parametrize("status", ["failure", "skipped", "cancelled", "timed_out", ""])
def test_ci_success_refuses_any_other_producer_result(status: str) -> None:
    aggregate = _workflow()["jobs"]["ci-success"]
    context = _gate_context(_pr("ready_for_review"), run_full="true", integration_skip_allowed="false", run_lean_install="true")
    results = dict.fromkeys(aggregate["needs"], "success")
    assert _run_results(aggregate, context, results).returncode == 0
    for name in results:
        result = _run_results(aggregate, context, {**results, name: status})
        assert result.returncode == 1, (name, status, result.stdout, result.stderr)


@pytest.mark.parametrize(
    ("event", "skip_allowed"),
    [
        pytest.param(_pr("labeled", head="release/x", label=RELEASE_LABEL), False, id="release-head"),
        pytest.param(_pr("opened", head="RC1"), False, id="rc-head"),
        pytest.param(_pr("opened", head="integration/x"), False, id="integration-head"),
        pytest.param(_pr("opened", head="hotfix/x"), False, id="hotfix-head"),
        pytest.param(_pr("opened", head="feature/x"), False, id="feature-head"),
        pytest.param(_pr("opened", head=DEPENDABOT_HEAD), False, id="human-authored-pr"),
        pytest.param(_pr("opened", head=DEPENDABOT_HEAD, author=DEPENDABOT), True, id="dependabot-opened"),
        pytest.param(_pr("synchronize", head=DEPENDABOT_HEAD, author=DEPENDABOT, actor="developer"), False, id="human-updated-pr"),
        pytest.param(_pr("synchronize", head=DEPENDABOT_HEAD, author=DEPENDABOT), True, id="dependabot-synchronize"),
        pytest.param(_pr("edited", head=DEPENDABOT_HEAD, author=DEPENDABOT), False, id="dependabot-edited"),
        pytest.param(_pr("labeled", head=DEPENDABOT_HEAD, author=DEPENDABOT), False, id="dependabot-labeled"),
        pytest.param(
            _pr("edited", head=DEPENDABOT_HEAD, author=DEPENDABOT, triggering_actor="developer"),
            False,
            id="dependabot-edited-rerun-by-human",
        ),
        pytest.param(_pr("reopened", head=DEPENDABOT_HEAD, author=DEPENDABOT), False, id="dependabot-reopened"),
        pytest.param(_pr("ready_for_review", head=DEPENDABOT_HEAD, author=DEPENDABOT), False, id="dependabot-ready-for-review"),
        pytest.param(_pr("opened", head="feature/x", base=RELEASE_REF), True, id="release-base"),
        pytest.param(_pr("opened", head="feature/x", base="master"), False, id="master-base"),
        pytest.param(_pr("opened", head=DEPENDABOT_HEAD, base="master", author=DEPENDABOT), True, id="dependabot-master"),
        pytest.param(_pr("opened", head="feature/x", author=DEPENDABOT), False, id="dependabot-feature-ref"),
        pytest.param(_context("push"), False, id="main-push"),
        pytest.param(_context("push", ref="refs/heads/master"), False, id="master-push"),
        pytest.param(_context("push", ref="refs/heads/RC1"), False, id="rc-push"),
    ],
)
def test_integration_selection_and_result_follow_the_event_table(event: dict[str, Any], skip_allowed: bool, tmp_path: Path) -> None:
    """Check the Integration job and the required verdict for each event."""
    jobs = _workflow()["jobs"]
    outputs = _gate_outputs(jobs["release-gate"], event, tmp_path / "output")
    assert outputs["run_full"] == "true"
    context = _gate_context(event, **outputs)
    for name in ("integration-shard", "integration"):
        assert _expression(jobs[name]["if"], context) is (not skip_allowed), name
    aggregate = jobs["ci-success"]
    results = dict.fromkeys(aggregate["needs"], "success")
    if outputs["run_lean_install"] == "false":
        results["lean-install"] = "skipped"
    for status in ("success", "failure", "skipped", "cancelled", "timed_out", ""):
        result = _run_results(aggregate, context, {**results, "integration-shard": status, "integration": status})
        accepted = status == "success" or (status == "skipped" and skip_allowed)
        assert result.returncode == int(not accepted), (status, result.stdout, result.stderr)


@pytest.mark.parametrize("status", ["success", "failure", "cancelled", "skipped", "timed_out", ""])
def test_integration_closes_only_on_successful_shards(status: str) -> None:
    jobs = _workflow()["jobs"]
    shards = jobs["integration-shard"]
    closing = jobs["integration"]
    assert closing["needs"] == ["release-gate", "integration-shard"]
    assert closing["if"].startswith("always() && ")
    for job in (shards, closing):
        assert "continue-on-error" not in job
        assert all("continue-on-error" not in step for step in job["steps"])
    assert "if" not in _step(shards, "Run integration tests")
    (step,) = closing["steps"]
    assert set(step) == {"name", "run"}
    context = _gate_context(_pr("opened", head="feature"), run_full="true", integration_skip_allowed="false", run_lean_install="true")
    context["needs"]["integration-shard"] = {"result": status}
    assert _expression(closing["if"], context) is True
    result = _run(_interpolate(step["run"], context), {})
    assert result.returncode == int(status != "success"), result.stderr

    aggregate = jobs["ci-success"]
    results = dict.fromkeys(aggregate["needs"], "success")
    results["integration-shard"] = status
    results["integration"] = "success" if result.returncode == 0 else "failure"
    assert _run_results(aggregate, context, results).returncode == result.returncode
