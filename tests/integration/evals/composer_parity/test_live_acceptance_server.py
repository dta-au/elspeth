"""Verify exported Composer parity evidence through the CLI and filesystem.

The deterministic cases use local evidence fixtures. The opt-in case reads
evidence collected by an operator from a deployed revision.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from tests.unit.evals.composer_parity._live_acceptance_fixtures import (
    REVISION,
    build_valid_evidence,
    la,
    write_evidence,
)

pytestmark = [pytest.mark.integration]


def _cli_verify(evidence_dir: Path, revision: str, *, surface: str | None = None) -> int:
    argv = ["verify", "--evidence-dir", str(evidence_dir), "--revision", revision]
    if surface is not None:
        argv += ["--surface", surface]
    return la.main(argv)


# --------------------------------------------------------------------------- #
# Deterministic offline: the CLI + filesystem boundary
# --------------------------------------------------------------------------- #


def test_cli_accepts_exported_evidence_dir(tmp_path: Path) -> None:
    write_evidence(tmp_path, REVISION, build_valid_evidence())
    assert _cli_verify(tmp_path, REVISION) == 0


def test_cli_accepts_with_matching_surface(tmp_path: Path) -> None:
    write_evidence(tmp_path, REVISION, build_valid_evidence(surface="freeform"))
    assert _cli_verify(tmp_path, REVISION, surface="freeform") == 0


def test_cli_rejects_run_subcommand() -> None:
    with pytest.raises(SystemExit) as excinfo:
        la.main(["run", "--help"])
    assert excinfo.value.code == 2


def test_cli_rejects_unknown_surface(tmp_path: Path) -> None:
    write_evidence(tmp_path, REVISION, build_valid_evidence(surface="freeform"))
    with pytest.raises(SystemExit) as excinfo:
        _cli_verify(tmp_path, REVISION, surface="unrecognised")
    assert excinfo.value.code == 2


def test_cli_rejects_fake_provider_evidence(tmp_path: Path) -> None:
    doc = build_valid_evidence()
    # Manifest still declares mode == "live"; the run call betrays a mock double.
    doc[la.RUN_LLM_CALLS_FILE][0]["model_returned"] = "mock-echo-model"
    write_evidence(tmp_path, REVISION, doc)
    assert _cli_verify(tmp_path, REVISION) == 1


def test_cli_rejects_symlinked_evidence_file(tmp_path: Path) -> None:
    revision_dir = write_evidence(tmp_path, REVISION, build_valid_evidence())
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (revision_dir / la.GRAPH_FILE).unlink()
    (revision_dir / la.GRAPH_FILE).symlink_to(outside)
    assert _cli_verify(tmp_path, REVISION) == 1


def test_cli_rejects_lax_permissions(tmp_path: Path) -> None:
    revision_dir = write_evidence(tmp_path, REVISION, build_valid_evidence())
    revision_dir.chmod(0o777)
    assert _cli_verify(tmp_path, REVISION) == 1


def test_cli_rejects_sensitive_content(tmp_path: Path) -> None:
    doc = build_valid_evidence()
    doc[la.MANIFEST_FILE]["provider"]["authorization"] = "Bearer sk-should-not-be-here"
    write_evidence(tmp_path, REVISION, doc)
    assert _cli_verify(tmp_path, REVISION) == 1


# --------------------------------------------------------------------------- #
# Offline export, redaction, and CLI verification
# --------------------------------------------------------------------------- #


def test_export_redacts_and_verifies_through_cli(tmp_path: Path) -> None:
    evidence_dir = tmp_path / "output" / "composer-parity"
    doc = build_valid_evidence()
    doc[la.RUN_LLM_CALLS_FILE][0]["authorization"] = "Bearer sk-secret"
    la.export_evidence(evidence_dir, REVISION, doc)

    persisted = evidence_dir / REVISION / la.RUN_LLM_CALLS_FILE
    calls = json.loads(persisted.read_text(encoding="utf-8"))
    assert "authorization" not in calls[0]
    file_mode = stat.S_IMODE(persisted.lstat().st_mode)
    assert file_mode & (stat.S_IWGRP | stat.S_IWOTH) == 0

    # The redacted, persisted evidence re-verifies through the plain CLI path.
    assert _cli_verify(evidence_dir, REVISION, surface="freeform") == 0


# --------------------------------------------------------------------------- #
# Env-gated live re-verification (SKIPS when the key/env is absent)
# --------------------------------------------------------------------------- #


def test_live_acceptance_reverifies_operator_exported_evidence() -> None:
    if os.environ.get("ELSPETH_RUN_COMPOSER_PARITY_LIVE") != "1":
        pytest.skip("set ELSPETH_RUN_COMPOSER_PARITY_LIVE=1 to verify operator-exported live evidence")

    evidence_dir = os.environ.get("ELSPETH_EVAL_EVIDENCE_DIR")
    revision = os.environ.get("ELSPETH_EVAL_REVISION")
    if not evidence_dir or not revision:
        pytest.fail("ELSPETH_EVAL_EVIDENCE_DIR and ELSPETH_EVAL_REVISION are required for the live re-verify")

    report = la.verify_evidence_dir(evidence_dir, revision)
    assert report.checks
    assert "live_provider" in report.checks
