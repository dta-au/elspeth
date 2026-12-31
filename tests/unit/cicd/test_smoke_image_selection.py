"""Exercise only the shell builtins that select release images for smoke checks."""

import subprocess
from pathlib import Path

import pytest
import yaml
from tests.unit.cicd.workflow_sources import EXECUTABLE_WORKFLOWS

DIGEST = "sha256:" + "a" * 64
GATEWAY = "sha256:" + "b" * 64


@pytest.mark.parametrize(
    ("push_ghcr", "push_acr", "ghcr_digest", "acr_digest", "gateway_digest", "missing"),
    [
        ("true", "false", DIGEST, "", GATEWAY, None),
        ("false", "true", "", DIGEST, "", None),
        ("true", "true", DIGEST, DIGEST, GATEWAY, None),
        ("true", "true", "", DIGEST, GATEWAY, "GHCR"),
        ("true", "true", DIGEST, "", GATEWAY, "ACR"),
        ("true", "false", "", "", GATEWAY, "GHCR"),
        ("false", "true", "", "", "", "ACR"),
        ("true", "false", DIGEST, "", "", "gateway"),
        ("true", "true", DIGEST, DIGEST, "", "gateway"),
    ],
    ids=[
        "ghcr",
        "acr",
        "both",
        "both-missing-ghcr",
        "both-missing-acr",
        "only-ghcr-missing",
        "only-acr-missing",
        "ghcr-no-gateway",
        "both-no-gateway",
    ],
)
def test_each_pushed_registry_requires_a_digest(
    tmp_path: Path, push_ghcr: str, push_acr: str, ghcr_digest: str, acr_digest: str, gateway_digest: str, missing: str | None
) -> None:
    workflow = yaml.safe_load((EXECUTABLE_WORKFLOWS / "build-push.yaml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["smoke-test"]["steps"]
    (selection,) = [step for step in steps if step["name"] == "Determine smoke-test images"]
    assert set(selection) == {"name", "env", "run"}
    output = tmp_path / "github_env"
    output.touch()
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-ec", selection["run"]],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "GITHUB_ENV": str(output),
            "PUSH_GHCR": push_ghcr,
            "PUSH_ACR": push_acr,
            "GHCR_DIGEST": ghcr_digest,
            "ACR_DIGEST": acr_digest,
            "ACR_REGISTRY": "acr.example",
            "REPO_OWNER": "example",
            "IMAGE_NAME": "elspeth",
            "GATEWAY_IMAGE_NAME": "elspeth-llm-gateway",
            "GATEWAY_GHCR_DIGEST": gateway_digest,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    exported = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    if missing:
        assert result.returncode == 1
        assert missing in result.stderr and "digest" in result.stderr
        assert not exported
    else:
        assert result.returncode == 0, result.stderr
        ghcr = f"ghcr.io/example/elspeth@{DIGEST}" if push_ghcr == "true" else ""
        acr = f"acr.example/elspeth@{DIGEST}" if push_acr == "true" else ""
        assert exported["GHCR_IMAGE"] == ghcr
        assert exported["ACR_IMAGE"] == acr
        assert exported["SMOKE_IMAGE"] == (ghcr or acr)
        assert exported["GATEWAY_SMOKE_IMAGE"] == (f"ghcr.io/example/elspeth-llm-gateway@{GATEWAY}" if ghcr else "")
