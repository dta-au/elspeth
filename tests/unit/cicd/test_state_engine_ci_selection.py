"""Maintained CI selection contract for the state-engine proof gates.

Task 12 requires the maintained gates to fail closed: the always-on CI run
must validate both catalogs, the plugin inventory, the evidence selector
manifest, and the documentation links, and the aggregate CI Success job must
refuse to pass when that validation job fails. These tests pin the exact
selection so silent drift in the workflows is a test failure, not a quiet
green.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.cicd.test_workflow_runner_isolation import HOSTED, LOCAL, runner_values

REPO_ROOT = Path(__file__).resolve().parents[3]
CI_WORKFLOW = REPO_ROOT / ".github/workflows/ci.yaml"
PYPROJECT = REPO_ROOT / "pyproject.toml"
V2_CATALOG = "docs/architecture/state_engine/proof-catalog/v2/catalog.json"
V3_CATALOG = "docs/architecture/state_engine/proof-catalog/v3/catalog.json"
SELECTOR_MANIFEST = "docs/architecture/state_engine/proof-catalog/v3/evidence_selectors.json"
PLUGIN_MATRIX = "tests/golden/state_engine/plugin_lifecycle_matrix.json"
ACTION_PINS = {
    "actions/checkout": "3d3c42e5aac5ba805825da76410c181273ba90b1",
    "astral-sh/setup-uv": "c18668ad3cf93ea998bef934396af7bb5c839dc7",
}


def _workflow() -> dict[str, Any]:
    value = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _job(name: str) -> dict[str, Any]:
    job = _workflow()["jobs"][name]
    assert isinstance(job, dict)
    return job


def _run_lines(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def _pytest_arguments(run: str) -> list[str]:
    # Python's ``-m pytest`` launches the module; only subsequent flags are
    # pytest arguments capable of overriding the authored marker selection.
    tokens = shlex.split(run.replace("\\\n", " "), comments=True)
    return tokens[tokens.index("pytest") + 1 :]


@pytest.mark.parametrize("launcher", ["uv run pytest", "uv run python -m pytest"])
def test_marker_override_instrument_distinguishes_module_launch_from_selection(launcher: str) -> None:
    assert "-m" not in _pytest_arguments(f"# pytest launch comment\n{launcher} tests/ -n 2")
    assert "-m" in _pytest_arguments(f"{launcher} tests/ -m live_provider -n 2")


PUSH_WORKFLOWS = (
    CI_WORKFLOW,
    REPO_ROOT / ".github/workflows/codeql.yaml",
    REPO_ROOT / ".github/workflows/enforce-allowlist-judge-gates.yaml",
)
BASH_ONLY_TOKENS = ("pipefail", "[[")


def test_container_job_steps_with_bash_syntax_declare_bash() -> None:
    """Container jobs default to dash, so bash-only steps must declare bash."""
    workflow = _workflow()
    offenders: list[str] = []
    checked = 0
    for job_name, job in workflow["jobs"].items():
        if "container" not in job:
            continue
        for step in job.get("steps", []):
            run = step.get("run")
            if not isinstance(run, str) or not any(token in run for token in BASH_ONLY_TOKENS):
                continue
            checked += 1
            if step.get("shell") != "bash":
                offenders.append(f"{job_name}: {step.get('name')!r}")
    assert checked >= 1, "expected the actionlint step to be checked"
    assert offenders == []


def test_release_event_concurrency_matches_across_ci_workflows() -> None:
    expected = _workflow()["concurrency"]
    for path in PUSH_WORKFLOWS:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert workflow["concurrency"] == expected, path.name


def test_state_engine_validation_job_runs_every_maintained_validator() -> None:
    job = _job("state-engine-validation")
    commands = _run_lines(job)
    assert f"state_engine_assessment.py validate-catalog {V2_CATALOG}" in commands
    assert f"state_engine_assessment.py validate-catalog {V3_CATALOG}" in commands
    assert f"state_engine_plugin_matrix.py check {PLUGIN_MATRIX}" in commands
    assert "state_engine_assessment.py validate-selectors" in commands
    assert SELECTOR_MANIFEST in commands
    assert f"--catalog {V3_CATALOG}" in commands
    assert "state_engine_assessment.py check-links" in commands


def test_state_engine_validation_job_pins_actions_and_frozen_install() -> None:
    job = _job("state-engine-validation")
    uses = [step["uses"] for step in job["steps"] if "uses" in step]
    for action, sha in ACTION_PINS.items():
        assert f"{action}@{sha}" in uses
    assert "uv sync --frozen --all-extras" in _run_lines(job)


def test_suites_report_independently_and_ci_success_requires_static_analysis() -> None:
    """Python suites report independently, and the aggregate requires every job."""
    jobs = _workflow()["jobs"]
    for name in (
        "static-analysis",
        "supply-chain-audit",
        "test",
        "landscape-proof",
        "testcontainer-shard",
        "host-runner-unit",
        "e2e-frontend",
        "frontend-unit",
        "lean-install",
    ):
        assert jobs[name]["needs"] == ["release-gate"], name
    assert jobs["testcontainer"]["needs"] == ["release-gate", "testcontainer-shard"]
    assert jobs["coverage"]["needs"] == ["release-gate", "test", "landscape-proof", "timing-sensitive"]
    for name in ("integration", "timing-sensitive"):
        assert jobs[name]["needs"] == ["release-gate", "test"], name
    for name in ("state-engine-validation", "azure-container-apps-bicep", "gateway"):
        assert jobs[name]["needs"] == ["release-gate", "static-analysis"], name
    ci_success = jobs["ci-success"]
    assert "static-analysis" in ci_success["needs"]
    assert "supply-chain-audit" in ci_success["needs"]
    assert 'if [[ "${{ needs.supply-chain-audit.result }}" != "success" ]]' in _run_lines(ci_success)
    assert " ".join(ci_success["if"].split()).startswith("${{ always() && ")
    assert 'if [[ "${{ needs.static-analysis.result }}" != "success" ]]' in _run_lines(ci_success)


def test_ci_success_requires_state_engine_validation() -> None:
    job = _job("ci-success")
    assert "state-engine-validation" in job["needs"]
    check = _run_lines(job)
    assert "needs.state-engine-validation.result" in check


def test_always_on_test_job_runs_the_ci_equivalent_selection() -> None:
    commands = _run_lines(_job("test"))
    assert "pytest tests/" in commands


def test_test_job_steps_carry_no_marker_expression_of_their_own() -> None:
    """The Test job's marker selection is pyproject addopts', never a copy.

    A ``-m`` on the pytest command line replaces the one in addopts, so a
    copy in ci.yaml can drift. It did: the CI expression omitted
    ``not live_provider``, 56 live-provider nodes were selected, and
    tests/conftest.py refused them with a UsageError inside every xdist
    worker — which xdist surfaces only as an anonymous crashed first item,
    so both Test matrix entries died before any result on every push
    (elspeth-6128fc7f95, elspeth-515183ac5a). The selection is pinned once,
    in ``test_default_selection_excludes_protected_live_lanes``; here we pin
    that no ``pytest`` invocation in the Test job re-states it.
    """
    pytest_steps = [step for step in _job("test")["steps"] if "pytest" in str(step.get("run", ""))]
    assert len(pytest_steps) == 1, [step.get("name") for step in pytest_steps]
    for step in pytest_steps:
        tokens = _pytest_arguments(step["run"])
        assert "-m" not in tokens, step.get("name")
        assert not any(token.startswith("-m=") or token.startswith("--markexpr") for token in tokens), step.get("name")


def test_integration_job_carries_no_marker_expression_of_its_own() -> None:
    """Integration uses the marker selection from pyproject.toml's addopts."""
    pytest_steps = [step for step in _job("integration")["steps"] if "pytest" in str(step.get("run", ""))]
    assert len(pytest_steps) == 1, [step.get("name") for step in pytest_steps]
    tokens = _pytest_arguments(pytest_steps[0]["run"])
    assert "-m" not in tokens, pytest_steps[0].get("name")
    assert not any(token.startswith("-m=") or token.startswith("--markexpr") for token in tokens), pytest_steps[0].get("name")


def test_no_job_restates_the_marker_selection_except_required_partition_overrides() -> None:
    """One assertion over every job, because two job-named pins stop two jobs.

    The two pins above name ``test`` and ``integration``, which is the shape of
    the defect they each fix: a copy of the marker selection drifts away from
    pyproject addopts', the single owner. A third pytest job added later with
    its own ``-m`` would pass both of them, and this defect has now been found
    twice (elspeth-6128fc7f95, elspeth-7103e36698) — so the rule is stated once,
    over ``jobs``, and holds for jobs nobody has written yet.

    The testcontainer override cannot be avoided: selecting those ids REQUIRES replacing addopts'
    ``not testcontainer``. It is safe for the same reason it is narrow —
    ``testcontainer and live_provider`` and ``testcontainer and (slow or stress
    or performance)`` each collect zero ids tree-wide, so no guard it drops has
    anything to catch. Pinning the expression to exactly ``testcontainer``
    keeps it that way: a widened override here would silently re-select the
    live lanes, which is the failure this whole family is about. Timing tests
    likewise require an override, pinned below to the default expression with
    only their exclusion reversed, preserving every other guard.
    """
    steps_with_pytest: list[tuple[str, str]] = []
    marker_expressions: dict[str, list[str]] = {}
    jobs = dict(_workflow()["jobs"])
    proof = yaml.safe_load((REPO_ROOT / ".github/workflows/landscape-long-run.yml").read_text(encoding="utf-8"))
    assert jobs["landscape-proof"]["uses"] == "./.github/workflows/landscape-long-run.yml"
    jobs.update({f"landscape-proof/{name}": job for name, job in proof["jobs"].items()})
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            run = str(step.get("run", ""))
            if "pytest" not in run:
                continue
            steps_with_pytest.append((job_name, str(step.get("name"))))
            tokens = _pytest_arguments(run)
            assert not any(token.startswith("-m=") or token.startswith("--markexpr") for token in tokens), job_name
            markers = [tokens[index + 1] for index, token in enumerate(tokens) if token == "-m" and index + 1 < len(tokens)]
            if markers:
                marker_expressions.setdefault(job_name, []).extend(markers)
    assert len(steps_with_pytest) >= 6, steps_with_pytest  # never pass by finding nothing to check
    assert sum(job_name == "landscape-proof/proof" for job_name, _ in steps_with_pytest) == 1
    assert set(marker_expressions) == {"testcontainer-shard", "timing-sensitive"}, marker_expressions
    assert marker_expressions["testcontainer-shard"] == ["testcontainer"], marker_expressions
    addopts = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["addopts"]
    default_expression = addopts[addopts.index("-m") + 1]
    assert default_expression.count("not timing_sensitive") == 1
    timing_expression = default_expression.replace("not timing_sensitive", "timing_sensitive")
    assert marker_expressions["timing-sensitive"] == [timing_expression], marker_expressions


def test_testcontainer_job_selects_the_postgresql_matrix() -> None:
    """The testcontainer matrix is the ONLY run of the ``testcontainer`` ids.

    pyproject addopts deselect the marker, so the default selection (the
    ``test`` job) never sees them (elspeth-d8749aeaa3: a PostgreSQL-only
    schema defect landed on a fully green default suite). Three properties
    keep the job honest, and each is pinned here because dropping any one of
    them is a silent green:

    * the selection is the whole tree — four ``tests/integration/web/`` files
      carry per-test marks and ran nowhere while the job scanned only
      ``tests/testcontainer/``;
    * the run is serial — ``tests/testcontainer/web/conftest.py`` shares one
      PostgreSQL container across the deployment-acceptance files and raises
      ``UsageError`` under any xdist worker, while addopts default to
      ``-n 12`` (``CI=1`` disables the auto-xdist plugin, not addopts);
    * the junit report is emitted and uploaded, so a run URL can carry the
      P0 pin test as evidence.
    """
    job = _job("testcontainer-shard")
    strategy = {**job["strategy"], "max-parallel": runner_values(job["strategy"]["max-parallel"])}
    assert strategy == {"matrix": {"shard": [0, 1, 2, 3]}, "fail-fast": False, "max-parallel": (1, 4)}
    assert "container" not in job and runner_values(job["timeout-minutes"]) == (120, 350)
    assert job["if"] == _job("test")["if"]
    assert "continue-on-error" not in job
    commands = _run_lines(job)
    assert "docker info" in commands and "docker compose version" in commands
    assert "-p scripts.ci_test_shards" in commands
    assert "--ci-partition=testcontainer" in commands
    assert "--ci-shard-count=4 --ci-shard-index=${{ matrix.shard }}" in commands
    assert "--ci-shard-report=shard-manifest.json" in commands
    assert re.search(r"pytest tests/\s", commands), "selection must be the whole tree"
    assert "pytest tests/testcontainer/" not in commands
    assert "-m testcontainer" in commands
    assert "-n 0" in commands
    assert "--junitxml=testcontainer-junit.xml" in commands
    sequential_fixture = (REPO_ROOT / "tests" / "testcontainer" / "web" / "conftest.py").read_text(encoding="utf-8")
    assert "-n 0" in sequential_fixture, "the job's serial flag mirrors the shared-container fixture's own rule"
    uploads = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert len(uploads) == 2
    for step, kind, filename in zip(uploads, ("junit", "shard"), ("testcontainer-junit.xml", "shard-manifest.json"), strict=True):
        assert step["if"] == "always()"
        assert step["with"]["name"] == "testcontainer-" + kind + "-${{ matrix.shard }}-attempt-${{ github.run_attempt }}"
        assert step["with"]["path"] == "${{ env.CI_CHECKOUT_PATH }}/" + filename
        assert step["with"]["if-no-files-found"] == "error"
    closing = _job("testcontainer")
    assert closing["name"] == "Testcontainer (PostgreSQL contention proofs)"
    assert closing["if"] == _job("coverage")["if"]
    assert "continue-on-error" not in closing
    assert all("continue-on-error" not in step for step in closing["steps"])
    conditional = [step for step in closing["steps"] if "if" in step]
    assert len(conditional) == 1 and conditional[0]["name"] == "Install GitHub runner dependencies"
    assert runner_values(conditional[0]["if"]) == (False, True)
    download, validate = closing["steps"][-2:]
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"] == {"pattern": "testcontainer-shard-*", "path": "${{ env.CI_CHECKOUT_PATH }}/postgres-evidence"}
    assert validate["working-directory"] == "${{ env.CI_CHECKOUT_PATH }}"
    assert validate["run"] == (
        "uv run python scripts/ci_test_shards.py --artifact-dir postgres-evidence --shard-count 4 --testcontainer --python-version 3.14"
    )
    assert "testcontainer" in _job("ci-success")["needs"]


def test_test_job_has_full_history_and_the_tools_its_ids_shell_out_to() -> None:
    """The Test job's checkout and apt line are what its own tests demand.

    Two unit files fail loudly under GITHUB_ACTIONS when git history is
    missing (their rule, elspeth-af1efcb8d8), and 32 ids shell out to node,
    rg and sqlite3; a depth-1 checkout and the bare bookworm image made every
    one of them red on every push (elspeth-bc97e06221 B1, B4).
    """
    job = _job("test")
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    apt = next(step for step in job["steps"] if step.get("name") == "Install system dependencies")
    tokens = apt["run"].split()
    for tool in ("nodejs", "ripgrep", "sqlite3"):
        assert tool in tokens, tool


def test_host_runner_unit_job_proves_the_docker_and_non_root_ids_on_every_push() -> None:
    """The ids that skip in the root container job are REQUIRED on a host runner.

    test_compose_bundle.py needs a docker CLI, and test_error_projection.py
    and test_sink_effect_unreachable_target.py a non-root uid; in the
    container `test` job those ids skip with a reason. This
    job runs exactly those files on a host runner with the ELSPETH_CI_*_REQUIRED
    variables set, which turns the skips into failures, and ci-success
    requires it, so the ids are proven rather than silently absent
    (elspeth-bc97e06221 B1, B3).
    """
    job = _job("host-runner-unit")
    assert "container" not in job
    assert runner_values(job["runs-on"]) == (LOCAL, HOSTED)
    run = next(step for step in job["steps"] if "pytest" in str(step.get("run", "")))
    assert run["env"] == {"ELSPETH_CI_DOCKER_REQUIRED": "1", "ELSPETH_CI_NON_ROOT_REQUIRED": "1"}
    tokens = run["run"].replace("\\\n", " ").split()
    assert "-n" in tokens and tokens[tokens.index("-n") + 1] == "0"
    ci_success = _job("ci-success")
    assert "host-runner-unit" in ci_success["needs"]
    assert "needs.host-runner-unit.result" in _run_lines(ci_success)
    for path, variable in (
        ("tests/unit/deployment/test_compose_bundle.py", "ELSPETH_CI_DOCKER_REQUIRED"),
        ("tests/unit/web/aws_ecs_acceptance/test_error_projection.py", "ELSPETH_CI_NON_ROOT_REQUIRED"),
        ("tests/unit/engine/test_sink_effect_unreachable_target.py", "ELSPETH_CI_NON_ROOT_REQUIRED"),
    ):
        assert path in tokens
        source = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert variable in source and "pytest.fail(" in source and "pytest.skip(" in source, path


def test_default_selection_excludes_protected_live_lanes() -> None:
    pyproject = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    addopts = pyproject["tool"]["pytest"]["ini_options"]["addopts"]
    marker_expressions = [addopts[index + 1] for index, token in enumerate(addopts) if token == "-m"]
    assert any("not live_provider" in expression for expression in marker_expressions)
