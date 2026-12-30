"""Repository runner routing, separate from externally enforced runner access."""

from __future__ import annotations

import ast
import copy
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.cicd.workflow_sources import WORKFLOW_NAMES, all_workflow_paths

ROOT = Path(__file__).resolve().parents[3]
LIVE = ["self-hosted", "Linux", "X64", "ephemeral", "aws-ecs", "postgresql-16-rds", "state-engine-live-provider"]
HOSTED = "ubuntu-24.04"


def _workflows() -> dict[str, dict[str, Any]]:
    return {path.name: yaml.safe_load(path.read_text()) for path in all_workflow_paths()}


def _events(workflow: dict[str, Any]) -> dict[str, Any]:
    # YAML 1.1 parses the unquoted GitHub "on" key as True.
    events = workflow.get("on", workflow.get(True))
    assert isinstance(events, dict) and events, "workflow events must be resolved"
    return events


def _context(
    event: str,
    *,
    ref: str = "refs/heads/main",
    protected: bool = True,
    fork: bool = False,
    head: str = "",
    base: str = "",
    action: str = "",
    label: str = "",
) -> dict[str, Any]:
    return {
        "github": {
            "event_name": event,
            "repository": "dta-au/elspeth",
            "workflow": "CI",
            "ref": ref,
            "ref_protected": protected,
            "head_ref": head,
            "base_ref": base,
            "event": {
                "action": action,
                "label": {"name": label},
                "repository": {"default_branch": "main"},
                "pull_request": {"head": {"repo": {"full_name": "fork/elspeth" if fork else "dta-au/elspeth"}}},
                "workflow_run": {
                    "conclusion": "success",
                    "event": "push",
                    "head_repository": {"full_name": "dta-au/elspeth"},
                    "head_branch": "main",
                },
            },
        },
        "needs": {"build-push": {"outputs": {"push_ghcr": "true", "push_acr": "false"}}},
    }


def _expression(expression: str, context: dict[str, Any]) -> Any:
    """Evaluate the reviewed GitHub expression subset; unknown syntax fails closed.

    This evaluates actual condition/selector operands rather than searching for
    label strings. It is a test instrument, not a production authorization gate.
    """
    expression = expression.strip()
    if expression.startswith("${{"):
        assert expression.endswith("}}"), f"unresolved workflow expression: {expression!r}"
        expression = expression[3:-2].strip()
    assert "${{" not in expression, f"unresolved workflow expression: {expression!r}"
    expression = re.sub(
        r"'[^']*'|&&|\|\||!(?!=)",
        lambda match: {"&&": " and ", "||": " or ", "!": " not "}.get(match.group(), match.group()),
        expression,
    )
    expression = re.sub(r"\b(needs|strategy)\.([a-z0-9]+(?:-[a-z0-9]+)+)\b", r"\1['\2']", expression)

    def visit(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in {"false", "true"}:
                return node.id == "true"
            assert node.id in context, f"unresolved context: {node.id}"
            return context[node.id]
        if isinstance(node, ast.Attribute):
            return visit(node.value)[node.attr]
        if isinstance(node, ast.Subscript):
            return visit(node.value)[visit(node.slice)]
        if isinstance(node, ast.BoolOp):
            value = visit(node.values[0])
            for operand in node.values[1:]:
                if isinstance(node.op, ast.And):
                    if not value:
                        return value
                else:
                    assert isinstance(node.op, ast.Or)
                    if value:
                        return value
                value = visit(operand)
            return value
        if isinstance(node, ast.Compare):
            assert len(node.ops) == len(node.comparators) == 1
            left, right = visit(node.left), visit(node.comparators[0])
            if isinstance(left, str) and isinstance(right, str):
                left, right = left.casefold(), right.casefold()
            else:
                assert type(left) is type(right), f"unsupported mixed-type comparison in {expression!r}"
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            assert isinstance(node.ops[0], ast.NotEq)
            return left != right
        if isinstance(node, ast.UnaryOp):
            assert isinstance(node.op, ast.Not)
            return not visit(node.operand)
        if isinstance(node, ast.Call):
            assert isinstance(node.func, ast.Name) and not node.keywords
            arguments = [visit(argument) for argument in node.args]
            if node.func.id in {"always", "success"}:
                assert not arguments
                return True
            if node.func.id == "cancelled":
                assert not arguments
                return context.get("cancelled", False)
            if node.func.id == "fromJSON":
                return json.loads(*arguments)
            if node.func.id == "startsWith":
                value, prefix = arguments
                assert isinstance(value, str) and isinstance(prefix, str), f"unsupported mixed-type comparison in {expression!r}"
                return value.casefold().startswith(prefix.casefold())
            assert node.func.id == "format", f"unresolved function: {node.func.id}"
            return arguments[0].format(*arguments[1:])
        raise AssertionError(f"unresolved syntax: {ast.dump(node)}")

    value = visit(ast.parse(f"({expression})", mode="eval").body)
    assert not isinstance(value, str) or "${{" not in value, f"unresolved workflow expression: {value!r}"
    return value


def _interpolate(template: str, context: dict[str, Any]) -> str:
    rendered = re.sub(r"\$\{\{.*?\}\}", lambda match: str(_expression(match[0], context)), template, flags=re.DOTALL)
    assert "${{" not in rendered, f"unresolved workflow expression: {rendered!r}"
    return rendered


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("'MAIN' == 'main'", True),
        ("'MAIN' != 'main'", False),
        ("startsWith('Release/x', 'release/')", True),
        ("startsWith('feature/x', 'release/')", False),
        ("2 == 2", True),
        ("2 != 3", True),
    ],
)
def test_workflow_expression_compares_strings_case_insensitively(expression: str, expected: bool) -> None:
    assert _expression(expression, {}) is expected


@pytest.mark.parametrize(
    "expression",
    [
        pytest.param("2 == '2'", id="equality"),
        pytest.param("2 != '2'", id="inequality"),
        pytest.param("true == 1", id="boolean-and-integer"),
        pytest.param("startsWith(2, '2')", id="non-string-value"),
        pytest.param("startsWith('2', 2)", id="non-string-prefix"),
        pytest.param("startsWith(2, 2)", id="both-non-string"),
    ],
)
def test_workflow_expression_rejects_unsupported_comparisons(expression: str) -> None:
    with pytest.raises(AssertionError, match="unsupported mixed-type comparison"):
        _expression(expression, {})


def _admitted(jobs: dict[str, Any], name: str, context: dict[str, Any]) -> bool:
    job = jobs[name]
    condition = job.get("if", "success()")
    admitted = bool(_expression(condition, context))
    dependencies = job.get("needs", [])
    if isinstance(dependencies, str):
        dependencies = [dependencies]
    # The manual workflows have ordinary success-dependent jobs. An always()
    # change deliberately removes that propagation and must be detected.
    if "always()" not in condition:
        admitted = admitted and all(_admitted(jobs, dependency, context) for dependency in dependencies)
    return admitted


def _assert_routing(workflows: dict[str, dict[str, Any]]) -> None:
    assert workflows, "runner inventory is empty"
    for filename, workflow in workflows.items():
        events = _events(workflow)
        assert set(events) <= {"push", "pull_request", "schedule", "workflow_dispatch", "workflow_run", "workflow_call"}, (
            f"{filename}: unresolved trigger path"
        )
        if "workflow_call" in events:
            assert filename == "landscape-long-run.yml" and set(events) == {"workflow_call"}, "unreviewed reusable workflow"
        for name, job in workflow["jobs"].items():
            if "uses" in job:
                assert filename == "ci.yaml" and name == "landscape-proof", "unreviewed reusable workflow"
                assert job["uses"] == "./.github/workflows/landscape-long-run.yml", "unreviewed reusable workflow"
                assert set(job) == {"name", "if", "needs", "uses"}, "unreviewed reusable workflow overrides"
                target = workflows["landscape-long-run.yml"]["jobs"]
                assert set(target) == {"proof"} and "uses" not in target["proof"]
                continue
            expected = LIVE if filename == "state-engine-live-provider.yml" else HOSTED
            assert job["runs-on"] == expected, f"{filename}:{name}: runner isolation failed"
            assert 0 < job["timeout-minutes"] <= 350, f"{filename}:{name}"


def _assert_active_inventory(workflows: dict[str, dict[str, Any]]) -> None:
    assert workflows, "executable workflow inventory is empty"
    assert set(workflows) == WORKFLOW_NAMES, "active inventory differs from reviewed package"
    expected_pr_sources = {
        "ci.yaml",
        "codeql.yaml",
        "enforce-allowlist-judge-gates.yaml",
    }
    assert {filename for filename, workflow in workflows.items() if "pull_request" in _events(workflow)} == expected_pr_sources, (
        "active PR producer inventory differs from reviewed package"
    )
    required_contexts = {
        "CI Success": [("ci.yaml", "ci-success")],
        "CodeQL": [("codeql.yaml", None)],
    }
    measured: dict[str, list[tuple[str, str | None]]] = {name: [] for name in required_contexts}
    for filename, workflow in workflows.items():
        workflow_name = workflow.get("name")
        if workflow_name in required_contexts:
            measured[workflow_name].append((filename, None))
        for name, job in workflow["jobs"].items():
            display_name = job.get("name", name)
            if display_name in required_contexts:
                measured[display_name].append((filename, name))
    assert measured == required_contexts, "required producer inventory differs from reviewed package"


def _assert_manual_admission(workflows: dict[str, dict[str, Any]]) -> None:
    for filename, workflow in workflows.items():
        if "workflow_dispatch" not in _events(workflow):
            continue
        jobs = workflow["jobs"]
        for name in jobs:
            expected = not (filename == "build-push.yaml" and name == "release")
            assert _admitted(jobs, name, _context("workflow_dispatch")) == expected, f"{filename}:{name}: trusted manual path changed"
            for context in (
                _context("workflow_dispatch", ref="refs/heads/contributor"),
                _context("workflow_dispatch", ref="refs/heads/release/0.8.4"),
                _context("workflow_dispatch", ref="refs/tags/v0.8.4"),
                _context("workflow_dispatch", protected=False),
            ):
                assert not _admitted(jobs, name, context), f"{filename}:{name}: untrusted manual ref reached runner"


def test_all_declared_event_paths_resolve_to_their_isolated_runner_pool() -> None:
    _assert_routing(_workflows())


def test_at_most_twelve_long_jobs_can_overlap_in_ci() -> None:
    workflows = _workflows()
    jobs = {**workflows["ci.yaml"]["jobs"], "landscape-proof": workflows["landscape-long-run.yml"]["jobs"]["proof"]}
    slots = {
        name: job["strategy"]["max-parallel"] if "strategy" in job else 1 for name, job in jobs.items() if job["timeout-minutes"] >= 60
    }
    assert "test" in jobs["integration-shard"]["needs"] and "test" in jobs["timing-sensitive"]["needs"]
    assert "static-analysis" in jobs["gateway"]["needs"]
    tests = max(slots.pop("test"), slots.pop("integration-shard") + slots.pop("timing-sensitive"))
    analysis = max(slots.pop("static-analysis"), slots.pop("gateway"))
    assert tests + analysis + sum(slots.values()) <= 12


def test_ci_job_order_names_and_time_limits() -> None:
    jobs = _workflows()["ci.yaml"]["jobs"]
    assert [(key, job["name"], job.get("timeout-minutes")) for key, job in jobs.items()] == [
        ("release-gate", "Release CI gate", 10),
        ("static-analysis", "Static analysis", 60),
        ("supply-chain-audit", "Dependency and License Audit", 40),
        ("test", "Test (Python ${{ matrix.python-version }}, shard ${{ matrix.shard }})", 350),
        ("timing-sensitive", "Timing-sensitive tests (Python ${{ matrix.python-version }})", 350),
        ("landscape-proof", "Landscape long-run proofs", None),
        ("coverage", "Combined coverage", 40),
        ("integration-shard", "Integration (shard ${{ matrix.part }})", 350),
        ("integration", "Integration Tests", 10),
        ("testcontainer-shard", "PostgreSQL (shard ${{ matrix.shard }})", 350),
        ("testcontainer", "Testcontainer (PostgreSQL contention proofs)", 40),
        ("host-runner-unit", "Host-runner unit (docker CLI, non-root filesystem)", 30),
        ("state-engine-validation", "State-engine catalog and selector validation", 30),
        ("azure-container-apps-bicep", "Azure Container Apps Bicep bundle", 30),
        ("gateway", "Gateway (locked tests and image)", 60),
        ("e2e-frontend", "Frontend E2E (Playwright)", 90),
        ("frontend-unit", "Frontend unit (vitest + typecheck)", 40),
        ("lean-install", "Isolated lean profile install", 40),
        ("ci-success", "CI Success", 10),
    ]


def test_all_manual_paths_reject_nondefault_or_unprotected_refs_before_runner_allocation() -> None:
    _assert_manual_admission(_workflows())


def _assert_pages_publication(workflows: dict[str, dict[str, Any]]) -> None:
    workflow = workflows["pages.yaml"]
    events = _events(workflow)
    assert set(events) == {"push", "workflow_dispatch"}
    assert events["push"] == {"branches": ["main"], "paths": ["website/**", ".github/workflows/pages.yaml"]}
    jobs = workflow["jobs"]
    for event in ("push", "workflow_dispatch"):
        assert _admitted(jobs, "deploy", _context(event)), "protected-default Pages publication must be admitted"
        for context in (
            _context(event, ref="refs/heads/contributor"),
            _context(event, ref="refs/heads/release/0.8.4"),
            _context(event, ref="refs/tags/v0.8.4"),
            _context(event, protected=False),
        ):
            assert not _admitted(jobs, "deploy", context), "untrusted Pages event/ref reached runner"
    for event in ("pull_request", "pull_request_target", "workflow_run", "schedule"):
        assert not _admitted(jobs, "deploy", _context(event)), "untrusted Pages event/ref reached runner"


def test_pages_publication_accepts_only_protected_default_push_and_manual_events() -> None:
    _assert_pages_publication(_workflows())


@pytest.mark.parametrize("fault", ("missing_protection", "missing_ref", "extra_event"))
def test_pages_publication_refuses_each_trusted_source_guard_regression(fault: str) -> None:
    workflows = _workflows()
    _assert_pages_publication(workflows)
    deploy = workflows["pages.yaml"]["jobs"]["deploy"]
    if fault == "missing_protection":
        assert " && github.ref_protected" in deploy["if"]
        deploy["if"] = deploy["if"].replace(" && github.ref_protected", "")
    elif fault == "missing_ref":
        deploy["if"] = "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') && github.ref_protected"
    else:
        deploy["if"] = f"github.event_name == 'pull_request' || ({deploy['if']})"
    with pytest.raises(AssertionError, match="untrusted Pages event/ref"):
        _assert_pages_publication(workflows)


def test_active_inventory_contains_every_reviewed_workflow_and_required_producer() -> None:
    _assert_active_inventory(_workflows())


@pytest.mark.parametrize("filename", sorted(WORKFLOW_NAMES))
def test_active_inventory_refuses_each_missing_workflow(filename: str) -> None:
    workflows = _workflows()
    _assert_active_inventory(workflows)
    del workflows[filename]
    with pytest.raises(AssertionError, match="active inventory"):
        _assert_active_inventory(workflows)


@pytest.mark.parametrize("mutation", ["extra", "removed-pr-trigger", "required-success", "empty-active"])
def test_active_inventory_refuses_unreviewed_producers_and_empty_scans(mutation: str) -> None:
    workflows = _workflows()
    _assert_active_inventory(workflows)
    if mutation == "extra":
        workflows["other.yml"] = {"on": {"pull_request": {}}, "jobs": {"test": {"if": "${{ false }}"}}}
    elif mutation == "removed-pr-trigger":
        del _events(workflows["ci.yaml"])["pull_request"]
    elif mutation == "required-success":
        workflows["pages.yaml"]["jobs"]["fake"] = {"name": "CI Success", "if": "${{ false }}"}
    else:
        workflows.clear()
    with pytest.raises(AssertionError, match="inventory"):
        _assert_active_inventory(workflows)


@pytest.mark.parametrize("mutation", ["duplicate", "missing", "extra", "empty-active"])
def test_active_source_paths_refuse_duplicates_or_incomplete_inventories(tmp_path: Path, mutation: str) -> None:
    active = tmp_path / "active"
    active.mkdir()
    for name in WORKFLOW_NAMES:
        (active / name).touch()
    assert set(all_workflow_paths(active)) == {active / name for name in WORKFLOW_NAMES}
    if mutation == "duplicate":
        (active / "ci.yml").touch()
    elif mutation == "missing":
        (active / "ci.yaml").unlink()
    elif mutation == "extra":
        (active / "unreviewed.yml").touch()
    else:
        for path in active.iterdir():
            path.unlink()
    with pytest.raises(AssertionError, match=r"inventory|duplicate"):
        all_workflow_paths(active)


@pytest.mark.parametrize("mutation", ["checkout", "aggregate", "expression", "new-trigger", "reusable", "workflow", "live", "proof"])
def test_runner_policy_detects_unreviewed_routes(mutation: str) -> None:
    workflows = _workflows()
    _assert_routing(workflows)
    if mutation == "new-trigger":
        workflows["pages.yaml"][True]["pull_request_target"] = {}
    elif mutation == "reusable":
        workflows["ci.yaml"]["jobs"]["delegated"] = {"uses": "./.github/workflows/pages.yaml"}
    elif mutation == "workflow":
        workflows["new.yml"] = {"on": {"push": {}}, "jobs": {"extra": {"runs-on": "ubuntu-latest", "timeout-minutes": 10}}}
    elif mutation == "live":
        workflows["state-engine-live-provider.yml"]["jobs"]["live_aws"]["runs-on"] = HOSTED
    elif mutation == "proof":
        workflows["landscape-long-run.yml"]["jobs"]["proof"]["runs-on"] = "ubuntu-latest"
    elif mutation == "expression":
        workflows["codeql.yaml"]["jobs"]["analyze"]["runs-on"] = "${{ 'ubuntu-24.04' }}"
    else:
        name = "ci-success" if mutation == "aggregate" else "test"
        workflows["ci.yaml"]["jobs"][name]["runs-on"] = ["self-hosted"]
    with pytest.raises(AssertionError, match=r"runner isolation|reusable workflow|unresolved trigger"):
        _assert_routing(workflows)


@pytest.mark.parametrize("filename", ["build-push.yaml", "pages.yaml", "mutation-testing.yaml", "state-engine-live-provider.yml"])
def test_manual_admission_detects_removed_guard_in_every_workflow(filename: str) -> None:
    workflows = copy.deepcopy(_workflows())
    _assert_manual_admission(workflows)
    jobs = workflows[filename]["jobs"]
    first = next(iter(jobs))
    jobs[first]["if"] = "always()"
    with pytest.raises(AssertionError, match="untrusted manual ref"):
        _assert_manual_admission(workflows)


def test_build_publication_workflow_run_retains_trusted_push_provenance() -> None:
    jobs = _workflows()["build-push.yaml"]["jobs"]
    context = _context("workflow_run")
    assert not _admitted(jobs, "build-push", context), "automatic publication stays disabled during CI qualification"
    for field, value in (
        ("event", "pull_request"),
        ("conclusion", "failure"),
        ("head_repository", {"full_name": "fork/elspeth"}),
        ("head_branch", "contributor"),
    ):
        changed = copy.deepcopy(context)
        changed["github"]["event"]["workflow_run"][field] = value
        assert not _admitted(jobs, "build-push", changed)
    assert _admitted(jobs, "build-push", _context("push", ref="refs/tags/v0.8.4"))


def test_ci_uv_interpreter_matches_the_job_lane() -> None:
    workflow = _workflows()["ci.yaml"]
    for name, job in workflow["jobs"].items():
        if not any("uv sync" in step.get("run", "") for step in job.get("steps", [])):
            continue
        environment = {**workflow.get("env", {}), **job.get("env", {})}
        expected = "${{ matrix.python-version }}" if name in ("test", "timing-sensitive") else workflow["env"]["PYTHON_VERSION"]
        assert environment.get("UV_PYTHON") == expected, name


def test_ci_uv_jobs_use_their_own_interpreter_never_a_managed_download() -> None:
    # Some uv-managed CPython builds (3.13.12 and 3.14.3 among them) lack os.pidfd_open,
    # which the web process watchdog calls at startup, and uv prefers a cached
    # managed build over the job's own interpreter unless told otherwise.
    workflow = _workflows()["ci.yaml"]
    checked = []
    for name, job in workflow["jobs"].items():
        steps = job.get("steps", [])
        if not any("uv sync" in step.get("run", "") for step in steps):
            continue
        environment = {**workflow.get("env", {}), **job.get("env", {})}
        assert environment.get("UV_PYTHON_PREFERENCE") == "only-system", name
        if "container" not in job:
            setup = [index for index, step in enumerate(steps) if step.get("uses", "").startswith("actions/setup-python@")]
            first_uv = next(index for index, step in enumerate(steps) if "uv " in step.get("run", ""))
            assert setup and setup[0] < first_uv, f"{name} runs uv on the host without setting up Python first"
            assert steps[setup[0]]["with"]["python-version"] == "${{ env.PYTHON_VERSION }}", name
        checked.append(name)
    assert {"testcontainer-shard", "testcontainer"} <= set(checked)
    assert {"host-runner-unit", "state-engine-validation", "azure-container-apps-bicep", "e2e-frontend"} <= set(checked)


def test_host_jobs_install_prerequisites() -> None:
    jobs = _workflows()["ci.yaml"]["jobs"]
    hosts = ("host-runner-unit", "state-engine-validation", "azure-container-apps-bicep", "e2e-frontend")
    for name in ("testcontainer-shard", "testcontainer", *hosts):
        steps = jobs[name]["steps"]
        installs = [step for step in steps if "apt-get" in step.get("run", "")]
        assert len(installs) == 1
        install = installs[0]
        assert "if" not in install
        assert install["run"].splitlines() == ["sudo apt-get update -q", "sudo apt-get install -y -q libsqlcipher-dev ripgrep sqlite3"]
        assert steps.index(install) < next(i for i, step in enumerate(steps) if "uv sync" in step.get("run", ""))
    deps = next(step for step in jobs["e2e-frontend"]["steps"] if step.get("name") == "Install GitHub runner browser dependencies")
    assert "if" not in deps
    assert deps["run"] == "npx playwright install-deps chromium"
    browser = next(step for step in jobs["e2e-frontend"]["steps"] if step.get("name") == "Install Playwright browser")
    assert browser["run"] == "npx playwright install chromium"
    package = json.loads((ROOT / "src/elspeth/web/frontend/package.json").read_text())
    assert package["scripts"]["test:e2e:install"] == "playwright install --with-deps chromium"


@pytest.mark.parametrize("probe_status,expected_status,port", [(0, 0, 20002), (1, 1, None)])
def test_playwright_port_allocation_refuses_probe_failure(
    tmp_path: Path, probe_status: int, expected_status: int, port: int | None
) -> None:
    job = _workflows()["ci.yaml"]["jobs"]["e2e-frontend"]
    step = next(step for step in job["steps"] if step.get("name") == "Assign isolated Playwright ports")
    run = step["run"]
    # Execute the actual shell branch, substituting only the socket-probe
    # subprocess so the test never reserves a shared host's fixed CI ports.
    probe = tmp_path / "python"
    probe.write_text('#!/bin/sh\nprintf "%s" "$2" > "$PROBE_PORT"\nexit "$PROBE_STATUS"\n')
    probe.chmod(0o755)
    output = tmp_path / "environment"
    probe_port = tmp_path / "probe-port"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_ENV": str(output),
        "PROBE_STATUS": str(probe_status),
        "PROBE_PORT": str(probe_port),
    }
    completed = subprocess.run(["bash", "-euo", "pipefail", "-c", run], env=env, capture_output=True, text=True, check=False, timeout=60)
    assert completed.returncode == expected_status, completed.stdout + completed.stderr
    if port is None:
        assert not output.exists(), "failed allocation must not publish ports"
    else:
        assert probe_port.read_text() == str(port)
        assert output.read_text().splitlines() == [f"PLAYWRIGHT_BACKEND_PORT={port}", f"PLAYWRIGHT_FRONTEND_PORT={port + 1}"]
