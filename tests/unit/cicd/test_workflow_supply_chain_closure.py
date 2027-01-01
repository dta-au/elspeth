"""Supply-chain closure contracts shared by release and CI workflows."""

from __future__ import annotations

import copy
import json
import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.unit.cicd.workflow_sources import all_workflow_paths

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
BUILD_WORKFLOW = WORKFLOW_DIR / "build-push.yaml"
MUTATION_WORKFLOW = WORKFLOW_DIR / "mutation-testing.yaml"
PROOF_WORKFLOW = WORKFLOW_DIR / "landscape-long-run.yml"
PROOF_WORKFLOW_CALL = "./.github/workflows/landscape-long-run.yml"
LOCKS = (REPO_ROOT / "uv.lock", REPO_ROOT / "gateway" / "uv.lock")

_DIGEST_IMAGE_RE = re.compile(r"^[^\s@]+(?::[^\s@]+)?@sha256:[0-9a-f]{64}$")
_EXACT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SETUP_UV_PREFIX = "astral-sh/setup-uv@"
_TRIVY_ACTION_RE = re.compile(r"aquasecurity/trivy-action@[0-9a-f]{40}")
TRIVY_IGNOREFILE = REPO_ROOT / ".trivyignore.yaml"
CI_WORKFLOW = WORKFLOW_DIR / "ci.yaml"
_MAIN_SCAN_IGNOREFILE = ".trivyignore.yaml"
# The only accepted main-image exceptions: unfixed High and Critical findings in
# Debian 13 packages of the image, each scoped to one exact package version on
# every architecture (no arch/distro qualifiers).
_LIBXML2_PURL = "pkg:deb/debian/libxml2@2.12.7+dfsg+really2.9.14-2.1+deb13u3"
_ACCEPTED_TRIVY_EXCEPTIONS = {
    "CVE-2026-6653": _LIBXML2_PURL,
    "CVE-2026-74860": _LIBXML2_PURL,
    "CVE-2026-86138": _LIBXML2_PURL,
    "CVE-2026-86140": _LIBXML2_PURL,
    "CVE-2026-86142": _LIBXML2_PURL,
    "CVE-2026-86143": _LIBXML2_PURL,
    "CVE-2026-86144": _LIBXML2_PURL,
    "CVE-2026-146838": "pkg:deb/debian/libc6@2.41-12+deb13u6",
}
_IGNORE_VULN_RE = re.compile(r"--ignore-vuln\s+(\S+)")

_MAIN_SCAN_CASES = (
    (
        "GHCR",
        "ghcr.io/${{ github.repository_owner }}/${{ env.IMAGE_NAME }}@${{ steps.ghcr-push.outputs.digest }}",
        "Build and push to GHCR",
        "Sign GHCR image digest",
        "ghcr",
    ),
    (
        "ACR-only",
        "${{ secrets.ACR_REGISTRY }}/${{ env.IMAGE_NAME }}@${{ steps.acr-push.outputs.digest }}",
        "Build and push to ACR",
        "Sign ACR image digest",
        "acr",
    ),
)
_PLATFORMS = ("amd64", "arm64")


def _workflow(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict), f"{path.name} workflow root must be a mapping"
    return value


def _workflows() -> dict[Path, dict[str, Any]]:
    paths = all_workflow_paths()
    return {path: _workflow(path) for path in paths}


def _executable_jobs(workflow: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Validate approved local calls; all target jobs remain in _workflows()."""
    result: list[tuple[str, dict[str, Any]]] = []
    for name, job in workflow["jobs"].items():
        if "uses" not in job:
            result.append((name, job))
            continue
        assert job["uses"] == PROOF_WORKFLOW_CALL, "unreviewed reusable workflow call"
        assert set(job) <= {"uses", "name", "needs", "if", "permissions"}, "reusable call has execution or secret overrides"
        assert job.get("permissions", {"contents": "read"}) == {"contents": "read"}, "reusable call changes token permissions"
        target = _workflow(PROOF_WORKFLOW)
        assert set(target.get("on", target.get(True))) == {"workflow_call"}, "proof target must be workflow_call-only"
        assert set(target["jobs"]) == {"proof"} and "uses" not in target["jobs"]["proof"], "proof target must execute its job"
    return result


def _one_step(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in job["steps"] if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {name!r} step, found {len(matches)}"
    return matches[0]


def _step_index(job: dict[str, Any], name: str) -> int:
    indexes = [index for index, step in enumerate(job["steps"]) if step.get("name") == name]
    assert len(indexes) == 1, f"expected exactly one {name!r} step, found {len(indexes)}"
    return indexes[0]


def _assert_main_release_scan_contract(job: dict[str, Any]) -> None:
    evidence_files: list[str] = []
    for registry_label, image_ref, build_name, sign_name, file_label in _MAIN_SCAN_CASES:
        for architecture in _PLATFORMS:
            name = f"Scan published main {registry_label} {architecture} digest"
            step = _one_step(job, name)
            assert _TRIVY_ACTION_RE.fullmatch(step["uses"]), f"{name} must pin trivy-action to a commit"
            assert step["env"]["TRIVY_PLATFORM"] == f"linux/{architecture}"
            assert step["with"]["image-ref"] == image_ref, f"{name} must scan the exact build output digest"
            assert step["with"]["scanners"] == "vuln"
            assert step["with"]["severity"] == "CRITICAL,HIGH"
            assert step["with"]["ignore-unfixed"] is False
            assert step["with"]["exit-code"] == "1"
            assert step["with"].get("trivyignores") == _MAIN_SCAN_IGNOREFILE, f"{name} must use only the version-scoped exception file"
            report = f"main-vulnerabilities-{file_label}-linux-{architecture}.txt"
            assert report in step["with"]["output"]
            assert _step_index(job, build_name) < _step_index(job, name) < _step_index(job, sign_name)
            evidence_files.append(report)

    evidence = _one_step(job, "Upload main image qualification evidence")["with"]
    assert evidence["retention-days"] == 90
    for report in evidence_files:
        assert report in evidence["path"], f"main qualification artifact must retain {report}"


def _compliant_main_release_job() -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for registry_label, image_ref, build_name, sign_name, file_label in _MAIN_SCAN_CASES:
        steps.append({"name": build_name})
        for architecture in _PLATFORMS:
            report = f"main-vulnerabilities-{file_label}-linux-{architecture}.txt"
            steps.append(
                {
                    "name": f"Scan published main {registry_label} {architecture} digest",
                    "uses": "aquasecurity/trivy-action@" + "a" * 40,
                    "env": {"TRIVY_PLATFORM": f"linux/{architecture}"},
                    "with": {
                        "image-ref": image_ref,
                        "output": f".build-evidence/{report}",
                        "scanners": "vuln",
                        "severity": "CRITICAL,HIGH",
                        "ignore-unfixed": False,
                        "exit-code": "1",
                        "trivyignores": _MAIN_SCAN_IGNOREFILE,
                    },
                }
            )
        steps.append({"name": sign_name})
    evidence_paths = "\n".join(
        f".build-evidence/main-vulnerabilities-{registry}-linux-{architecture}.txt"
        for registry in ("ghcr", "acr")
        for architecture in _PLATFORMS
    )
    steps.append(
        {
            "name": "Upload main image qualification evidence",
            "with": {"retention-days": 90, "path": evidence_paths},
        }
    )
    return {"steps": steps}


def test_main_release_images_are_scanned_by_exact_platform_digest_before_signing_and_retain_evidence() -> None:
    build = _workflow(BUILD_WORKFLOW)["jobs"]["build-push"]

    _assert_main_release_scan_contract(build)


def test_main_release_scan_validator_rejects_missing_rebound_late_or_unretained_scans() -> None:
    job = _compliant_main_release_job()
    _assert_main_release_scan_contract(job)

    missing = copy.deepcopy(job)
    missing["steps"] = [step for step in missing["steps"] if step.get("name") != "Scan published main GHCR amd64 digest"]
    with pytest.raises(AssertionError, match="expected exactly one"):
        _assert_main_release_scan_contract(missing)

    rebound = copy.deepcopy(job)
    rebound_scan = _one_step(rebound, "Scan published main ACR-only arm64 digest")
    rebound_scan["with"]["image-ref"] = "registry.example/elspeth:mutable"
    with pytest.raises(AssertionError, match="exact build output digest"):
        _assert_main_release_scan_contract(rebound)

    late = copy.deepcopy(job)
    late_scan = late["steps"].pop(_step_index(late, "Scan published main GHCR arm64 digest"))
    late["steps"].insert(_step_index(late, "Sign GHCR image digest") + 1, late_scan)
    with pytest.raises(AssertionError):
        _assert_main_release_scan_contract(late)

    unretained = copy.deepcopy(job)
    evidence = _one_step(unretained, "Upload main image qualification evidence")
    evidence["with"]["path"] = evidence["with"]["path"].replace("main-vulnerabilities-acr-linux-amd64.txt", "")
    with pytest.raises(AssertionError, match="must retain"):
        _assert_main_release_scan_contract(unretained)

    widened = copy.deepcopy(job)
    _one_step(widened, "Scan published main GHCR arm64 digest")["with"]["trivyignores"] = ".trivyignore"
    with pytest.raises(AssertionError, match="version-scoped exception file"):
        _assert_main_release_scan_contract(widened)

    unscoped = copy.deepcopy(job)
    del _one_step(unscoped, "Scan published main ACR-only amd64 digest")["with"]["trivyignores"]
    with pytest.raises(AssertionError, match="version-scoped exception file"):
        _assert_main_release_scan_contract(unscoped)


def _pip_audit_runs() -> list[str]:
    ci = _workflow(CI_WORKFLOW)
    runs = [
        step.get("run", "")
        for _job_name, job in _executable_jobs(ci)
        for step in job.get("steps", [])
        if "pip-audit" in step.get("run", "")
    ]
    assert runs, "found no pip-audit step in ci.yaml; the instrument matched nothing"
    return runs


def test_pip_audit_takes_no_vulnerability_exceptions() -> None:
    """chromadb, the only pip-audit exception, left the dependency set in 0.8.18.

    Its four server-side CVEs were the sole pip-audit ``--ignore-vuln`` entries.
    With the package gone, any new Python exception is a fresh decision.
    """
    for run in _pip_audit_runs():
        assert _IGNORE_VULN_RE.findall(run) == [], "pip-audit must take no --ignore-vuln exceptions"
    locked = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    assert "chromadb" not in {package["name"] for package in locked}


def _assert_trivy_exceptions_are_exactly_the_accepted_set(entries: object) -> None:
    assert isinstance(entries, list) and entries, "the exception file must list its entries"
    ids = [entry["id"] for entry in entries]
    assert sorted(ids) == sorted(_ACCEPTED_TRIVY_EXCEPTIONS), f"unaccepted or missing Trivy exception: {ids}"
    for entry in entries:
        vuln_id = entry["id"]
        assert set(entry) == {"id", "purls", "statement", "expired_at"}, f"{vuln_id} must not widen its scope"
        assert entry["purls"] == [_ACCEPTED_TRIVY_EXCEPTIONS[vuln_id]], f"{vuln_id} must be scoped to one exact package version"
        assert isinstance(entry["expired_at"], date), f"{vuln_id} must carry an expiry date"
        assert entry["statement"].strip(), f"{vuln_id} must state why it does not apply"


def test_trivy_exceptions_are_the_accepted_version_scoped_expiring_set() -> None:
    document = yaml.safe_load(TRIVY_IGNOREFILE.read_text(encoding="utf-8"))
    assert set(document) == {"vulnerabilities"}, "the exception file must hold vulnerability entries only"
    _assert_trivy_exceptions_are_exactly_the_accepted_set(document["vulnerabilities"])


def test_trivy_exception_validator_rejects_added_widened_or_unexpiring_entries() -> None:
    entries = yaml.safe_load(TRIVY_IGNOREFILE.read_text(encoding="utf-8"))["vulnerabilities"]
    _assert_trivy_exceptions_are_exactly_the_accepted_set(entries)

    added = [*copy.deepcopy(entries), {**copy.deepcopy(entries[0]), "id": "CVE-2026-0001"}]
    with pytest.raises(AssertionError, match="unaccepted or missing"):
        _assert_trivy_exceptions_are_exactly_the_accepted_set(added)

    unversioned = copy.deepcopy(entries)
    unversioned[0]["purls"] = ["pkg:deb/debian/libxml2"]
    with pytest.raises(AssertionError, match="one exact package version"):
        _assert_trivy_exceptions_are_exactly_the_accepted_set(unversioned)

    path_scoped = copy.deepcopy(entries)
    path_scoped[1]["paths"] = ["**"]
    with pytest.raises(AssertionError, match="must not widen"):
        _assert_trivy_exceptions_are_exactly_the_accepted_set(path_scoped)

    unexpiring = copy.deepcopy(entries)
    unexpiring[0]["expired_at"] = "never"
    with pytest.raises(AssertionError, match="expiry date"):
        _assert_trivy_exceptions_are_exactly_the_accepted_set(unexpiring)


def test_pip_audit_exception_instrument_detects_an_ignore() -> None:
    assert _IGNORE_VULN_RE.findall("pip-audit --strict \\\n  --ignore-vuln CVE-2026-0001 \\\n") == ["CVE-2026-0001"]


def test_gateway_image_scans_take_no_exceptions() -> None:
    build = _workflow(BUILD_WORKFLOW)["jobs"]["build-push"]
    for architecture in _PLATFORMS:
        step = _one_step(build, f"Scan published gateway {architecture} digest")
        assert "trivyignores" not in step["with"], "the gateway image takes no exceptions"


def _assert_container_is_digest_pinned(job_name: str, job: dict[str, Any]) -> None:
    container = job["container"]
    image = container if isinstance(container, str) else container["image"]
    matrix_match = re.fullmatch(r"\$\{\{\s*matrix\.([a-zA-Z0-9_-]+)\s*\}\}", image)
    if matrix_match is None:
        assert _DIGEST_IMAGE_RE.fullmatch(image), f"{job_name} container is mutable: {image}"
        return

    image_key = matrix_match.group(1)
    include = job.get("strategy", {}).get("matrix", {}).get("include", [])
    mappings = [entry[image_key] for entry in include if image_key in entry]
    assert mappings, f"{job_name} matrix container {image_key!r} has no concrete mappings"
    for mapped_image in mappings:
        assert _DIGEST_IMAGE_RE.fullmatch(mapped_image), f"{job_name} matrix container is mutable: {mapped_image}"


def test_every_workflow_job_container_is_digest_pinned_including_matrix_mappings() -> None:
    measured = 0
    for path, workflow in _workflows().items():
        for job_name, job in _executable_jobs(workflow):
            if "container" not in job:
                continue
            measured += 1
            _assert_container_is_digest_pinned(f"{path.name}:{job_name}", job)

    assert measured > 0, "container pinning test was inert"


def test_container_pin_validator_controls_literal_and_matrix_references() -> None:
    digest = "python:3.14-bookworm@sha256:" + "a" * 64
    _assert_container_is_digest_pinned("literal", {"container": {"image": digest}})
    _assert_container_is_digest_pinned(
        "matrix",
        {
            "container": {"image": "${{ matrix.ci-container-image }}"},
            "strategy": {"matrix": {"include": [{"ci-container-image": digest}]}},
        },
    )

    with pytest.raises(AssertionError, match="mutable"):
        _assert_container_is_digest_pinned("literal", {"container": {"image": "python:3.14-bookworm"}})
    with pytest.raises(AssertionError, match="no concrete mappings"):
        _assert_container_is_digest_pinned(
            "matrix",
            {"container": {"image": "${{ matrix.ci-container-image }}"}, "strategy": {"matrix": {"include": []}}},
        )


def _resolved_setup_uv_inputs(workflow: dict[str, Any], name: str) -> list[str]:
    """One resolved value of the named setup-uv input per setup-uv step ("" when the step omits it)."""
    values: list[str] = []
    workflow_env = workflow.get("env", {})
    for _, job in _executable_jobs(workflow):
        job_env = {**workflow_env, **job.get("env", {})}
        for step in job["steps"]:
            if not str(step.get("uses", "")).startswith(_SETUP_UV_PREFIX):
                continue
            requested = str(step.get("with", {}).get(name, ""))
            env_match = re.fullmatch(r"\$\{\{\s*env\.([a-zA-Z0-9_]+)\s*\}\}", requested)
            values.append(str(job_env.get(env_match.group(1), "")) if env_match is not None else requested)
    return values


def _resolved_setup_uv_versions(workflow: dict[str, Any]) -> list[str]:
    return _resolved_setup_uv_inputs(workflow, "version")


def _resolved_setup_uv_checksums(workflow: dict[str, Any]) -> list[str]:
    return _resolved_setup_uv_inputs(workflow, "checksum")


def test_every_setup_uv_step_uses_one_full_exact_version() -> None:
    versions: list[str] = []
    for workflow in _workflows().values():
        versions.extend(_resolved_setup_uv_versions(workflow))

    assert versions, "setup-uv version test was inert"
    assert all(_EXACT_VERSION_RE.fullmatch(version) for version in versions), f"setup-uv versions must be exact: {versions}"
    assert len(set(versions)) == 1, f"setup-uv versions drifted across workflows: {sorted(set(versions))}"


def test_setup_uv_version_resolver_controls_direct_and_environment_versions() -> None:
    workflow = {
        "env": {"UV_VERSION": "0.5.31"},
        "jobs": {
            "direct": {"steps": [{"uses": _SETUP_UV_PREFIX + "a" * 40, "with": {"version": "0.5.31"}}]},
            "environment": {"steps": [{"uses": _SETUP_UV_PREFIX + "a" * 40, "with": {"version": "${{ env.UV_VERSION }}"}}]},
        },
    }
    assert _resolved_setup_uv_versions(workflow) == ["0.5.31", "0.5.31"]

    workflow["env"]["UV_VERSION"] = "0.5"
    assert not all(_EXACT_VERSION_RE.fullmatch(version) for version in _resolved_setup_uv_versions(workflow))


_EXPRESSION_SPACINGS = pytest.mark.parametrize("pad", ["", " ", "  "], ids=["compact", "spaced", "double-spaced"])


def _expression(pad: str, reference: str) -> str:
    """A workflow expression with ``pad`` inside its braces, as GitHub accepts it with any spacing."""
    return "${{" + pad + reference + pad + "}}"


@_EXPRESSION_SPACINGS
def test_setup_uv_version_resolver_reads_the_named_env_var_at_any_spacing(pad: str) -> None:
    def resolved(reference: str) -> list[str]:
        step = {"uses": _SETUP_UV_PREFIX + "a" * 40, "with": {"version": _expression(pad, reference)}}
        return _resolved_setup_uv_versions({"env": {"UV_VERSION": "0.5.31", "OTHER": "0.0.1"}, "jobs": {"j": {"steps": [step]}}})

    assert resolved("env.UV_VERSION") == ["0.5.31"]
    assert resolved("env.OTHER") == ["0.0.1"], "the resolver must read the env var the expression names"


@_EXPRESSION_SPACINGS
def test_container_pin_validator_resolves_a_matrix_reference_at_any_spacing(pad: str) -> None:
    def job(mapped_image: str) -> dict[str, Any]:
        return {
            "container": {"image": _expression(pad, "matrix.ci-container-image")},
            "strategy": {"matrix": {"include": [{"ci-container-image": mapped_image}]}},
        }

    # A digest-pinned mapping passes only when the reference is resolved through the matrix.
    _assert_container_is_digest_pinned("matrix", job("python:3.14-bookworm@sha256:" + "a" * 64))
    with pytest.raises(AssertionError, match="matrix container is mutable"):
        _assert_container_is_digest_pinned("matrix", job("python:3.14-bookworm"))


def test_every_setup_uv_step_pins_the_binary_checksum() -> None:
    pinned: list[tuple[str, str]] = []
    for workflow in _workflows().values():
        pinned.extend(zip(_resolved_setup_uv_versions(workflow), _resolved_setup_uv_checksums(workflow), strict=True))

    assert pinned, "setup-uv checksum test was inert"
    unpinned = [version for version, checksum in pinned if not _SHA256_RE.fullmatch(checksum)]
    assert not unpinned, f"setup-uv steps pin a version without a sha256 binary checksum: {len(unpinned)} of {len(pinned)}"
    assert len({checksum for _, checksum in pinned}) == 1, "one uv version must carry one binary checksum across workflows"


def test_setup_uv_checksum_resolver_controls_direct_environment_and_missing_checksums() -> None:
    checksum = "a" * 64
    workflow = {
        "env": {"UV_SHA256": checksum},
        "jobs": {
            "direct": {"steps": [{"uses": _SETUP_UV_PREFIX + "a" * 40, "with": {"version": "0.5.31", "checksum": checksum}}]},
            "environment": {
                "steps": [{"uses": _SETUP_UV_PREFIX + "a" * 40, "with": {"version": "0.5.31", "checksum": "${{ env.UV_SHA256 }}"}}]
            },
        },
    }
    assert _resolved_setup_uv_checksums(workflow) == [checksum, checksum]

    del workflow["jobs"]["direct"]["steps"][0]["with"]["checksum"]
    assert not all(_SHA256_RE.fullmatch(value) for value in _resolved_setup_uv_checksums(workflow))


def _checks_root_lock_first(run: str) -> bool:
    """The run block's first command is a bare `uv lock --check`: the ROOT lock (a --project line checks another),
    before anything installs or exports from it, and not inside a shell conditional."""
    commands = [line.strip() for line in run.splitlines() if line.strip() and not line.strip().startswith("#")]
    return bool(commands) and commands[0] == "uv lock --check"


def test_required_ci_checks_the_root_lock_matches_pyproject() -> None:
    step = _one_step(_workflow(CI_WORKFLOW)["jobs"]["supply-chain-audit"], "Audit Python dependencies")
    assert "working-directory" not in step, "the check must run in the root checkout"
    assert _checks_root_lock_first(step["run"]), "the root uv.lock is installed --frozen, so CI must check it first"


def test_root_lock_check_control_rejects_misplaced_or_scoped_checks() -> None:
    assert _checks_root_lock_first("uv lock --check\nuv export --frozen")
    assert not _checks_root_lock_first("uv lock --check --project gateway\nuv export --frozen")
    assert not _checks_root_lock_first("uv export --frozen\nuv lock --check")
    assert not _checks_root_lock_first("if false; then\n  uv lock --check\nfi\nuv export --frozen")
    assert not _checks_root_lock_first("uv export --frozen")


@pytest.mark.parametrize("lock", LOCKS, ids=lambda path: str(path.relative_to(REPO_ROOT)))
def test_audit_tools_are_locked_in_each_project(lock: Path) -> None:
    required = {"pip-audit", "pip-licenses"}
    parsed = tomllib.loads(lock.read_text(encoding="utf-8"))
    packages = {package["name"] for package in parsed["package"]}

    assert required <= packages, f"{lock.relative_to(REPO_ROOT)} lacks locked audit tools: {sorted(required - packages)}"


def test_dependency_licence_gate_scans_both_audit_environments() -> None:
    jobs = dict(_executable_jobs(_workflows()[CI_WORKFLOW]))
    job = jobs["supply-chain-audit"]
    gate_name = "Enforce Python dependency licence policy"
    producer_name = "Locate Python dependency metadata"
    step = _one_step(job, gate_name)
    assert "if" not in step, "the licence gate must be unconditional within the dependency job"
    assert step.get("continue-on-error", False) is False, "the licence gate must block the job on failure"
    assert "working-directory" not in step
    assert step["run"] == (
        "uv run --frozen --all-extras --group audit elspeth-lints check --rules supply_chain.dependency-licence-allowlist --root ."
    ), "the dependency job must invoke the licence rule at the repository root"

    expected = {"root", "gateway"}
    bindings = step["env"]["ELSPETH_LICENCE_ENVIRONMENTS"].splitlines()
    assert {binding.partition("=")[0] for binding in bindings} == expected, "the licence step must name both audited environments"
    assert sorted(bindings) == [f"{name}=${{{{ steps.licence-paths.outputs.{name} }}}}" for name in sorted(expected)]

    config = REPO_ROOT / "config/cicd/dependency_licences.yaml"
    assert config.is_file(), "the dependency licence policy must exist"
    policy = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert set(policy["environments"]) == expected, "the licence policy must list exactly the audited environments"

    producer = _one_step(job, producer_name)
    assert producer["id"] == "licence-paths"
    assert "if" not in producer
    assert "working-directory" not in producer
    assert _step_index(job, producer_name) < _step_index(job, gate_name)
    purelib = """python -c 'import sysconfig; print(sysconfig.get_path("purelib"))'"""
    assert producer["run"].splitlines() == [
        f"root_site=$(uv run --frozen --all-extras --group audit {purelib})",
        f"gateway_site=$(uv run --project gateway --frozen --all-extras --all-groups {purelib})",
        r'''printf 'root=%s\ngateway=%s\n' "$root_site" "$gateway_site" >> "$GITHUB_OUTPUT"''',
    ], "licence paths must come from the frozen root and gateway projects"


def test_workflows_do_not_dynamically_resolve_audit_tools() -> None:
    measured = 0
    dynamic_tool = re.compile(r"--with\s+[\"']?(?:pip-audit|pip-licenses)(?:[<>=!~].*)?[\"']?")

    for path, workflow in _workflows().items():
        for job_name, job in _executable_jobs(workflow):
            for step in job["steps"]:
                run = str(step.get("run", ""))
                measured += run.count("pip-audit") + run.count("pip-licenses")
                assert dynamic_tool.search(run) is None, f"{path.name}:{job_name} dynamically resolves an audit tool"

    assert measured > 0, "audit-tool resolution test was inert"


def _assert_frozen_mutation_install(job_name: str, job: dict[str, Any]) -> None:
    install = _one_step(job, "Install dependencies")["run"]
    assert "uv sync" in install, f"{job_name} must install from the project lock"
    assert "--frozen" in install, f"{job_name} must refuse lock drift"
    assert "uv pip install" not in install, f"{job_name} must not resolve dependencies outside uv.lock"


def test_mutation_jobs_install_from_the_frozen_root_lock() -> None:
    jobs = _workflow(MUTATION_WORKFLOW)["jobs"]
    assert jobs, "mutation dependency test was inert"
    for job_name, job in jobs.items():
        _assert_frozen_mutation_install(job_name, job)


def test_mutation_install_validator_rejects_unfrozen_sync_and_uv_pip_install() -> None:
    _assert_frozen_mutation_install("control", {"steps": [{"name": "Install dependencies", "run": "uv sync --frozen --extra dev"}]})

    with pytest.raises(AssertionError, match="refuse lock drift"):
        _assert_frozen_mutation_install("unfrozen", {"steps": [{"name": "Install dependencies", "run": "uv sync --extra dev"}]})
    with pytest.raises(AssertionError, match="must install from the project lock"):
        _assert_frozen_mutation_install(
            "pip-install",
            {"steps": [{"name": "Install dependencies", "run": 'uv venv\nuv pip install -e ".[dev]"'}]},
        )


def test_local_proof_call_keeps_supply_chain_target_jobs_visible() -> None:
    workflows = _workflows()
    assert PROOF_WORKFLOW in workflows
    proof = workflows[PROOF_WORKFLOW]
    assert _executable_jobs({"jobs": {"call": {"uses": PROOF_WORKFLOW_CALL}}}) == []
    assert _executable_jobs(proof) == [("proof", proof["jobs"]["proof"])]
    _assert_container_is_digest_pinned("proof", proof["jobs"]["proof"])
    assert _resolved_setup_uv_versions(proof) == ["0.13.8"]


def test_active_long_run_target_remains_in_executable_supply_chain_inventory() -> None:
    workflows = _workflows()
    assert PROOF_WORKFLOW in workflows
    workflow = workflows[PROOF_WORKFLOW]
    job = workflow["jobs"]["proof"]
    assert _executable_jobs(workflow) == [("proof", job)]
    assert len(job["strategy"]["matrix"]["include"]) == 3
    _assert_container_is_digest_pinned("long-run proof", job)
    assert _resolved_setup_uv_versions(workflow) == ["0.13.8"]
    assert [step["uses"] for step in job["steps"] if "uses" in step] == [
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "astral-sh/setup-uv@c18668ad3cf93ea998bef934396af7bb5c839dc7",
        "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a",
    ]
    install = _one_step(job, "Install dependencies")
    assert "working-directory" not in install
    assert install["run"] == "uv sync --frozen --all-extras"
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets" not in workflow and "secrets" not in job
    assert "${{ secrets." not in json.dumps(workflow)


@pytest.mark.parametrize("row_index", range(3))
def test_active_long_run_supply_chain_rejects_mutable_image_in_every_row(row_index: int) -> None:
    workflow = _workflow(PROOF_WORKFLOW)
    job = workflow["jobs"]["proof"]
    job["strategy"]["matrix"]["include"][row_index]["ci-container-image"] = "python:latest"
    with pytest.raises(AssertionError, match="mutable"):
        _assert_container_is_digest_pinned("long-run proof", job)


@pytest.mark.parametrize(
    "override",
    [
        {"uses": "attacker/repo/.github/workflows/landscape-no-escape.yml@main"},
        {"uses": "./.github/workflows/unreviewed.yml"},
        {"uses": "./.github/workflows/landscape-no-escape.yml"},
        {"uses": "./.github/workflows/../workflows/landscape-no-escape.yml"},
        {"steps": [{"run": "uv pip install malicious"}]},
        {"container": "python:latest"},
        {"runs-on": "ubuntu-latest"},
        {"env": {"UV_VERSION": "latest"}},
        {"secrets": "inherit"},
        {"with": {"command": "true"}},
        {"permissions": {"contents": "write"}},
    ],
)
def test_local_reusable_call_cannot_hide_supply_chain_overrides(override: dict[str, Any]) -> None:
    with pytest.raises(AssertionError):
        _executable_jobs({"jobs": {"call": {"uses": PROOF_WORKFLOW_CALL, **override}}})
