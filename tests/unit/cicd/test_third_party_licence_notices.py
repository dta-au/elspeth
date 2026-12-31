"""Check the dependency policy against uv.lock and the tracked licence texts.

Some dependencies install no licence text, so the images ship the upstream
text themselves from ``deploy/third-party-licences/<name>-<version>/LICENSE``.
Every file in that tree must match an upstream_licence entry by path and
SHA-256. The application lock must resolve only the recorded version.

That each text reaches the built image intact is checked inside the image by
scripts/cicd/check_shipped_licences.sh, which the release workflow runs on the
lean and the generic image.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
NOTICES_PATH = Path("deploy/third-party-licences")
POLICY_PATH = Path("config/cicd/dependency_licences.yaml")
DOCKERFILE_COPY = "COPY deploy/third-party-licences/ /runtime-root/usr/share/doc/elspeth/third-party/"


def _normal_name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _locked_versions(repo: Path) -> dict[str, set[str]]:
    lock = tomllib.loads((repo / "uv.lock").read_text(encoding="utf-8"))
    versions: dict[str, set[str]] = {}
    for package in lock["package"]:
        versions.setdefault(_normal_name(package["name"]), set()).add(package["version"])
    return versions


def notice_problems(repo: Path) -> list[str]:
    problems: list[str] = []
    locked = _locked_versions(repo)
    notices_root = repo / NOTICES_PATH
    expected_files: set[Path] = set()
    policy = yaml.safe_load((repo / POLICY_PATH).read_text(encoding="utf-8"))
    environments = policy["environments"]
    for entry in environments["gateway"]["packages"]:
        if "upstream_licence" in entry:
            problems.append(f"{entry['name']}: gateway image does not ship separate upstream licence notices")
    for entry in environments["root"]["packages"]:
        if "upstream_licence" not in entry:
            continue
        name = _normal_name(entry["name"])
        version = entry["version"]
        sha256 = entry["upstream_licence"]["sha256"]
        versions = locked.get(name, set())
        if versions != {version}:
            problems.append(f"{name}: uv.lock resolves {sorted(versions)}, expected only {version}")
        relative = Path(f"{name}-{version}") / "LICENSE"
        expected_files.add(relative)
        text = notices_root / relative
        if not text.is_file():
            problems.append(f"{name}: {NOTICES_PATH / relative} is missing")
            continue
        digest = hashlib.sha256(text.read_bytes()).hexdigest()
        if digest != sha256:
            problems.append(f"{name}: {NOTICES_PATH / relative} has sha256 {digest}, the record says {sha256}")
    dockerfile = (repo / "Dockerfile").read_text(encoding="utf-8").splitlines()
    if expected_files and DOCKERFILE_COPY not in dockerfile:
        problems.append(f"Dockerfile does not contain {DOCKERFILE_COPY!r}")
    shipped = {path.relative_to(notices_root) for path in notices_root.rglob("*") if path.is_file()}
    problems.extend(f"{NOTICES_PATH / path} is not recorded" for path in sorted(shipped - expected_files))
    return problems


def test_shipped_licence_notices_match_the_policy() -> None:
    assert any((REPO_ROOT / NOTICES_PATH).glob("*/LICENSE"))
    assert notice_problems(REPO_ROOT) == []


_TEXT = b"Synthetic upstream licence text\n"


def _synthetic_repo(root: Path) -> Path:
    (root / NOTICES_PATH / "example-1.0").mkdir(parents=True)
    (root / NOTICES_PATH / "example-1.0" / "LICENSE").write_bytes(_TEXT)
    (root / POLICY_PATH).parent.mkdir(parents=True)
    entry = {
        "name": "example",
        "version": "1.0",
        "upstream_licence": {"url": "https://example.invalid/v1.0/LICENSE", "sha256": hashlib.sha256(_TEXT).hexdigest()},
    }
    policy = {"environments": {"root": {"packages": [entry]}, "gateway": {"packages": []}}}
    (root / POLICY_PATH).write_text(yaml.safe_dump(policy), encoding="utf-8")
    (root / "Dockerfile").write_text("FROM scratch\nCOPY deploy/third-party-licences/ /runtime-root/usr/share/doc/elspeth/third-party/\n")
    (root / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "example"\nversion = "1.0"\n', encoding="utf-8")
    return root


def _wrong_sha(repo: Path) -> None:
    (repo / NOTICES_PATH / "example-1.0" / "LICENSE").write_bytes(_TEXT + b"changed\n")


def _missing_copy(repo: Path) -> None:
    (repo / "Dockerfile").write_text("FROM scratch\n")


def _lock_bumped(repo: Path) -> None:
    (repo / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "example"\nversion = "1.1"\n', encoding="utf-8")


def _second_version(repo: Path) -> None:
    with (repo / "uv.lock").open("a", encoding="utf-8") as lock:
        lock.write('\n[[package]]\nname = "example"\nversion = "1.1"\n')


def _missing_file(repo: Path) -> None:
    shutil.rmtree(repo / NOTICES_PATH / "example-1.0")


def _stray_file(repo: Path) -> None:
    (repo / NOTICES_PATH / "stray.txt").write_bytes(_TEXT)


def _extra_notice(repo: Path) -> None:
    (repo / NOTICES_PATH / "example-1.0" / "NOTICE").write_bytes(_TEXT)


def _unrecorded_licence(repo: Path) -> None:
    (repo / NOTICES_PATH / "other-2.0").mkdir()
    (repo / NOTICES_PATH / "other-2.0" / "LICENSE").write_bytes(_TEXT)


def _gateway_notice(repo: Path) -> None:
    policy = yaml.safe_load((repo / POLICY_PATH).read_text(encoding="utf-8"))
    policy["environments"]["gateway"] = policy["environments"]["root"]
    (repo / POLICY_PATH).write_text(yaml.safe_dump(policy), encoding="utf-8")


def test_synthetic_repository_is_consistent(tmp_path: Path) -> None:
    assert notice_problems(_synthetic_repo(tmp_path)) == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        pytest.param(_wrong_sha, "has sha256", id="wrong-sha"),
        pytest.param(_missing_copy, "Dockerfile does not contain", id="no-copy"),
        pytest.param(_lock_bumped, "uv.lock resolves ['1.1'], expected only 1.0", id="lock-version-bumped"),
        pytest.param(_second_version, "uv.lock resolves ['1.0', '1.1'], expected only 1.0", id="multiple-versions"),
        pytest.param(_missing_file, "LICENSE is missing", id="missing-file"),
        pytest.param(_stray_file, "stray.txt is not recorded", id="stray-file"),
        pytest.param(_extra_notice, "example-1.0/NOTICE is not recorded", id="extra-notice"),
        pytest.param(_unrecorded_licence, "other-2.0/LICENSE is not recorded", id="unrecorded-licence"),
        pytest.param(_gateway_notice, "gateway image does not ship", id="gateway-notice"),
    ],
)
def test_each_broken_tie_is_reported(tmp_path: Path, mutate: Callable[[Path], None], expected: str) -> None:
    repo = _synthetic_repo(tmp_path)
    mutate(repo)
    problems = notice_problems(repo)
    assert len(problems) == 1, problems
    assert expected in problems[0]
