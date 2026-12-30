"""The ``testcontainer-run`` receipt (6b-4 option (b), elspeth-cb993235e4 / elspeth-d8749aeaa3).

One shared reader, one validator, two provider bindings; the selection pinned to
CI's testcontainer job; every field required from the first receipt; a failing
run is recorded with its exit code, never refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from elspeth.web._acceptance_common import testcontainer_run as tr
from elspeth.web._acceptance_common.errors import AcceptanceCheckError, AcceptanceInputError
from elspeth.web._acceptance_common.receipt_validation import _sha256
from elspeth.web._aws_ecs_acceptance import receipt_contracts

REPO_ROOT = Path(__file__).resolve().parents[4]
CANDIDATE = "c" * 40
RECORDED_AT = datetime(2026, 9, 5, 6, 0, tzinfo=UTC)


def _junit(outcomes: list[str | None], *, required: bool = False) -> bytes:
    cases = []
    for index, outcome in enumerate(outcomes):
        child = "" if outcome is None else f'<{outcome} message="m"/>'
        cases.append(f'<testcase classname="tests.testcontainer.t" name="test_{index}" time="0.1">{child}</testcase>')
    if required:
        for identity in sorted(tr.REQUIRED_POSTGRES_PROOF_IDS):
            classname, name = identity.split("::")
            cases.append(f'<testcase classname="{classname}" name="{name}" time="0.1"/>')
    return f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" tests="{len(outcomes)}">{"".join(cases)}</testsuite></testsuites>'.encode()


JUNIT = _junit([None, "failure", "skipped", "error", None])
RECORD = tr.parse_junit_report(JUNIT)
DOCKER = tr.resolve_testcontainer_run_target({})
PROVISIONED_URL = (
    "postgresql+psycopg://elspeth_admin:s3cret@pg.example.internal:5432/elspeth_admin?sslmode=verify-full&sslrootcert=/etc/ca.pem"
)
PROVISIONED = tr.resolve_testcontainer_run_target({tr.PROVISIONED_POSTGRES_URL_ENV: PROVISIONED_URL})


def _receipt(
    provider: tr.Provider = "aws",
    *,
    exit_code: int = 1,
    record: tr.TestcontainerRunRecord = RECORD,
    target: tr.TestcontainerRunTarget = DOCKER,
) -> dict[str, object]:
    return tr.build_testcontainer_run_receipt(
        provider=provider,
        candidate_sha=CANDIDATE,
        scenario_id="A",
        exit_code=exit_code,
        record=record,
        target=target,
        recorded_at=RECORDED_AT,
    )


def _validate(payload: object, *, provider: tr.Provider = "aws", **overrides: str) -> dict[str, object]:
    kwargs = {"candidate_sha": CANDIDATE, "scenario_id": "A", "subject_sha256": _sha256(RECORD.junit_sha256.encode())}
    kwargs.update(overrides)
    return tr.validate_testcontainer_run_receipt(payload, provider=provider, **kwargs)


def test_selection_is_ci_testcontainer_job_token_for_token() -> None:
    """The receipt can only record the run CI itself requires (P6-CI option (a)); the pin test there is untouched."""
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8"))
    commands = "\n".join(step.get("run", "") for step in workflow["jobs"]["testcontainer-shard"]["steps"])
    for token in tr.TESTCONTAINER_SELECTION:
        assert token in commands, token
    assert tr.TESTCONTAINER_SELECTION[0] == "tests/"
    assert "pytest tests/testcontainer/" not in commands
    assert tr.TESTCONTAINER_SELECTION[tr.TESTCONTAINER_SELECTION.index("-n") + 1] == "0"


def test_parse_junit_report_counts_ids_by_outcome() -> None:
    assert (RECORD.collected, RECORD.passed, RECORD.failed, RECORD.errors, RECORD.skipped) == (5, 2, 1, 1, 1)
    assert RECORD.junit_sha256 == _sha256(JUNIT)


def test_parse_junit_report_rejects_malformed_reports() -> None:
    two_outcomes = _junit([None]).replace(b"</testcase>", b'<failure message="a"/><error message="b"/></testcase>')
    for content in (
        b"",
        b"not xml at all",
        b"<root><testcase/></root>",
        b"<testsuites/>",
        b'<!DOCTYPE x [<!ENTITY e "e">]><testsuites><testcase/></testsuites>',
        b'<testsuites><!ENTITY e "e"><testcase/></testsuites>',
        two_outcomes,
        b"<testsuites>" + b"<testcase/>" * 1 + b"x" * tr.MAX_JUNIT_BYTES,
    ):
        with pytest.raises(AcceptanceCheckError, match="testcontainer_junit"):
            tr.parse_junit_report(content=content)
    with pytest.raises(AcceptanceCheckError, match="testcontainer_junit"):
        tr.parse_junit_report(content=JUNIT.decode())  # type: ignore[arg-type]


def test_read_junit_report_bounds_the_file(tmp_path: Path) -> None:
    report = tmp_path / "testcontainer-junit.xml"
    report.write_bytes(JUNIT)
    assert tr.read_junit_report(report) == RECORD
    for path in (tmp_path, tmp_path / "missing.xml"):
        with pytest.raises(AcceptanceCheckError, match="testcontainer_junit"):
            tr.read_junit_report(path)


def test_record_refuses_inconsistent_counts() -> None:
    with pytest.raises(ValueError):
        tr.TestcontainerRunRecord(collected=2, passed=1, failed=0, errors=0, skipped=0, junit_sha256="a" * 64)
    with pytest.raises(ValueError):
        tr.TestcontainerRunRecord(collected=1, passed=True, failed=0, errors=0, skipped=0, junit_sha256="a" * 64)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        tr.TestcontainerRunRecord(collected=1, passed=1, failed=0, errors=0, skipped=0, junit_sha256="A" * 64)


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_build_receipt_validates_under_its_own_binding_only(provider: tr.Provider) -> None:
    receipt = _receipt(provider)
    assert receipt["schema"] == tr.TESTCONTAINER_RUN_SCHEMAS[provider]
    assert set(receipt) == tr._RECEIPT_FIELDS
    assert receipt["selection"] == list(tr.TESTCONTAINER_SELECTION)
    # The validator constructs the owned TestcontainerRunReceipt rather than
    # returning the caller's object; what it admits is value-identical.
    assert _validate(receipt, provider=provider) == receipt
    other: tr.Provider = "azure" if provider == "aws" else "aws"
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        _validate(receipt, provider=other)


def test_a_failing_run_is_recorded_with_its_exit_code_not_refused() -> None:
    assert _receipt(exit_code=1)["exit_code"] == 1
    clean = tr.parse_junit_report(_junit([None, None, "skipped"]))
    assert _receipt(exit_code=0, record=clean)["failed"] == 0
    # Exit 0 cannot coexist with failures/errors, and a failing count needs a non-zero exit.
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        _receipt(exit_code=0)
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        _receipt(exit_code=1, record=clean)


def test_resolve_target_reads_only_the_seam_variable_and_never_hashes_credentials() -> None:
    """The receipt's database fields come from ELSPETH_TEST_POSTGRES_URL, the variable the suites' seam honours."""
    assert tr.TestcontainerRunTarget("testcontainers-docker", tr.TESTCONTAINERS_DOCKER_IDENTITY_SHA256) == DOCKER
    assert tr.resolve_testcontainer_run_target({tr.PROVISIONED_POSTGRES_URL_ENV: "   "}) == DOCKER
    assert tr.resolve_testcontainer_run_target({"ELSPETH_WEB__DATABASE_URL": PROVISIONED_URL}) == DOCKER
    assert PROVISIONED.database == "provisioned"
    assert PROVISIONED.database_identity_sha256 == _sha256(b"pg.example.internal:5432/elspeth_admin")
    # Credentials, driver, TLS parameters and an explicit default port do not move the identity; a different server does.
    for variant in (
        "postgresql://other_role:different@pg.example.internal/elspeth_admin",  # secret-scan: allow-this-line
        "postgresql+psycopg2://elspeth_admin:s3cret@pg.example.internal:5432/elspeth_admin",
    ):
        assert tr.resolve_testcontainer_run_target({tr.PROVISIONED_POSTGRES_URL_ENV: variant}) == PROVISIONED
    assert (
        tr.resolve_testcontainer_run_target({tr.PROVISIONED_POSTGRES_URL_ENV: PROVISIONED_URL.replace(":5432/", ":5433/")}) != PROVISIONED
    )
    for rejected in (
        "not a url",
        "sqlite:////tmp/x.db",
        "postgresql://elspeth_admin:s3cret@/elspeth_admin",  # secret-scan: allow-this-line
        "postgresql://:s3cret@pg.example.internal/elspeth_admin",
        "postgresql://elspeth_admin@pg.example.internal/elspeth_admin",
        "postgresql://elspeth_admin:s3cret@pg.example.internal",  # secret-scan: allow-this-line
    ):
        with pytest.raises(AcceptanceInputError):
            tr.resolve_testcontainer_run_target({tr.PROVISIONED_POSTGRES_URL_ENV: rejected})
    with pytest.raises(ValueError):
        tr.TestcontainerRunTarget("provisioned", tr.TESTCONTAINERS_DOCKER_IDENTITY_SHA256)
    with pytest.raises(ValueError):
        tr.TestcontainerRunTarget("testcontainers-docker", "a" * 64)
    with pytest.raises(ValueError):
        tr.TestcontainerRunTarget("rds", "a" * 64)  # type: ignore[arg-type]


def test_validate_testcontainer_run_receipt_rejects_open_or_inconsistent_receipts() -> None:
    base = _receipt()
    schema_mutations: list[dict[str, object]] = [
        {**base, "extra": 1},
        {key: value for key, value in base.items() if key != "skipped"},
        {**base, "kind": "verify-s3"},
        {**base, "selection": ["tests/testcontainer/", "-m", "testcontainer", "-n", "0", "--junitxml=testcontainer-junit.xml"]},
        {**base, "selection": list(tr.TESTCONTAINER_SELECTION)[:-1]},
        {**base, "selection": " ".join(tr.TESTCONTAINER_SELECTION)},
        {**base, "database": "rds"},
        {**base, "database": "provisioned"},
        {**base, "database_identity_sha256": "a" * 64},
        {**base, "database_identity_sha256": tr.TESTCONTAINERS_DOCKER_IDENTITY_SHA256.upper()},
        {**_receipt(target=PROVISIONED), "database_identity_sha256": tr.TESTCONTAINERS_DOCKER_IDENTITY_SHA256},
        {**_receipt(target=PROVISIONED), "database": "testcontainers-docker"},
        {**base, "exit_code": True},
        {**base, "exit_code": 256},
        {**base, "exit_code": "1"},
        {**base, "collected": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0},
        {**base, "collected": 6},
        {**base, "passed": 2.0},
        {**base, "exit_code": 0},
        {**base, "junit_sha256": base["junit_sha256"].upper()},  # type: ignore[union-attr]
        {**base, "junit_sha256": "a" * 63},
        {**base, "recorded_at": "2026-09-05T06:00:00+00:00"},
        {**base, "recorded_at": "yesterday"},
    ]
    for mutated in schema_mutations:
        with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
            tr.validate_testcontainer_run_receipt(
                payload=mutated,
                provider="aws",
                candidate_sha=CANDIDATE,
                scenario_id="A",
                subject_sha256=_sha256(RECORD.junit_sha256.encode()),
            )
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        tr.validate_testcontainer_run_receipt(
            payload=["not", "a", "dict"], provider="aws", candidate_sha=CANDIDATE, scenario_id="A", subject_sha256="0" * 64
        )
    for overrides in ({"candidate_sha": "d" * 40}, {"scenario_id": "B"}, {"subject_sha256": "0" * 64}):
        with pytest.raises(AcceptanceCheckError, match="receipt_store_binding"):
            _validate(base, **overrides)
    with pytest.raises(AcceptanceInputError):
        _validate(base, provider="gcp")  # type: ignore[arg-type]


def test_build_receipt_refuses_inputs_the_validator_would_refuse() -> None:
    with pytest.raises(AcceptanceInputError):
        tr.build_testcontainer_run_receipt(
            provider="gcp", candidate_sha=CANDIDATE, scenario_id="A", exit_code=0, record=RECORD, target=DOCKER, recorded_at=RECORDED_AT
        )  # type: ignore[arg-type]
    with pytest.raises(AcceptanceInputError):
        tr.build_testcontainer_run_receipt(
            provider="aws", candidate_sha="not-a-sha", scenario_id="A", exit_code=0, record=RECORD, target=DOCKER, recorded_at=RECORDED_AT
        )
    with pytest.raises(AcceptanceInputError):
        tr.build_testcontainer_run_receipt(
            provider="aws", candidate_sha=CANDIDATE, scenario_id="A", exit_code=True, record=RECORD, target=DOCKER, recorded_at=RECORDED_AT
        )
    with pytest.raises(AcceptanceInputError):
        tr.build_testcontainer_run_receipt(
            provider="aws",
            candidate_sha=CANDIDATE,
            scenario_id="A",
            exit_code=1,
            record=RECORD,
            target=DOCKER,
            recorded_at=RECORDED_AT.replace(tzinfo=None),
        )


def test_ecs_binding_accepts_the_aws_receipt_and_refuses_the_azure_one() -> None:
    """The ECS store admits the kind through the shared validator under its own schema id."""
    assert tr.TESTCONTAINER_RUN_RECEIPT_KIND in receipt_contracts._RECEIPT_KINDS
    aws = _receipt("aws")
    subject_sha256 = _sha256(RECORD.junit_sha256.encode())
    accepted = receipt_contracts._validate_stored_receipt(
        aws, kind=tr.TESTCONTAINER_RUN_RECEIPT_KIND, scenario_id="A", subject_sha256=subject_sha256, candidate_sha=CANDIDATE
    )
    assert accepted == aws
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        receipt_contracts._validate_stored_receipt(
            _receipt("azure"),
            kind=tr.TESTCONTAINER_RUN_RECEIPT_KIND,
            scenario_id="A",
            subject_sha256=subject_sha256,
            candidate_sha=CANDIDATE,
        )
    with pytest.raises(AcceptanceCheckError, match="receipt_store_binding"):
        receipt_contracts._validate_stored_receipt(
            aws, kind=tr.TESTCONTAINER_RUN_RECEIPT_KIND, scenario_id="B", subject_sha256=subject_sha256, candidate_sha=CANDIDATE
        )


def test_command_emits_a_storable_receipt_and_mirrors_its_input_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "testcontainer-junit.xml"
    report.write_bytes(JUNIT)
    argv = ["--provider", "aws", "--junit", str(report), "--exit-code", "1", "--candidate-sha", CANDIDATE, "--scenario-id", "A"]
    monkeypatch.delenv(tr.PROVISIONED_POSTGRES_URL_ENV, raising=False)
    assert tr.main(argv) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert _validate(receipt) == receipt
    assert receipt["junit_sha256"] == RECORD.junit_sha256
    assert (receipt["database"], receipt["database_identity_sha256"]) == (DOCKER.database, DOCKER.database_identity_sha256)
    # The database is what the environment said when the run was made, never a flag.
    assert not any(token.startswith("--database") for token in tr.build_parser().format_help().split())
    monkeypatch.setenv(tr.PROVISIONED_POSTGRES_URL_ENV, PROVISIONED_URL)
    assert tr.main(argv) == 0
    provisioned = json.loads(capsys.readouterr().out)
    assert (provisioned["database"], provisioned["database_identity_sha256"]) == ("provisioned", PROVISIONED.database_identity_sha256)
    assert "s3cret" not in json.dumps(provisioned) and "pg.example.internal" not in json.dumps(provisioned)
    monkeypatch.setenv(tr.PROVISIONED_POSTGRES_URL_ENV, "sqlite:////tmp/x.db")
    assert tr.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "input_invalid"
    monkeypatch.delenv(tr.PROVISIONED_POSTGRES_URL_ENV)
    assert (
        tr.main(
            [
                "--provider",
                "azure",
                "--junit",
                str(tmp_path / "missing.xml"),
                "--exit-code",
                "0",
                "--candidate-sha",
                CANDIDATE,
                "--scenario-id",
                "A",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out) == {"receipt": "testcontainer-run", "error": "testcontainer_junit"}
    assert (
        tr.main(["--provider", "aws", "--junit", str(report), "--exit-code", "0", "--candidate-sha", CANDIDATE, "--scenario-id", "A"]) == 2
    )
    assert json.loads(capsys.readouterr().out)["error"] == "receipt_store_schema"
    assert tr.main(["--provider", "aws", "--junit", str(report), "--exit-code", "1", "--candidate-sha", "nope", "--scenario-id", "A"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "input_invalid"


def test_module_is_executable_with_the_running_interpreter(tmp_path: Path) -> None:
    report = tmp_path / "testcontainer-junit.xml"
    report.write_bytes(JUNIT)
    source_roots = os.pathsep.join(str(REPO_ROOT / part) for part in ("src", "elspeth-lints/src"))
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "elspeth.web._acceptance_common.testcontainer_run",
            "--provider",
            "azure",
            "--junit",
            str(report),
            "--exit-code",
            "1",
            "--candidate-sha",
            CANDIDATE,
            "--scenario-id",
            "A",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={"PYTHONPATH": source_roots, "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["schema"] == tr.TESTCONTAINER_RUN_SCHEMAS["azure"]


# --- the ONE gate predicate -------------------------------------------------


def _index_and_reader(*receipts: dict[str, object]) -> tuple[list[dict[str, object]], dict[str, object]]:
    index: list[dict[str, object]] = []
    store: dict[str, object] = {}
    for receipt in receipts:
        sha = _sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())
        index.append(
            {
                "scenario_id": receipt["scenario_id"],
                "kind": receipt["kind"],
                "subject_sha256": _sha256(str(receipt["junit_sha256"]).encode()),
                "receipt_sha256": sha,
                "stored_at": "2026-09-05T06:00:00Z",
            }
        )
        store[sha] = receipt
    return index, store


def _gate(index: list[dict[str, object]], store: dict[str, object], *, provider: tr.Provider = "aws") -> tr.TestcontainerRunGateVerdict:
    return tr.testcontainer_run_gate(index, provider=provider, candidate_sha=CANDIDATE, read_receipt=lambda sha: store[sha])


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_gate_passes_only_with_exactly_one_passing_run(provider: tr.Provider) -> None:
    clean = tr.parse_junit_report(_junit([None, None], required=True))
    passing = _receipt(provider, exit_code=0, record=clean)
    index, store = _index_and_reader(passing)
    verdict = _gate(index, store, provider=provider)
    assert verdict.passed and verdict.reason is None
    assert verdict.receipt_sha256 == index[0]["receipt_sha256"]
    # Under the other provider the same store is invalid, never silently passing.
    other: tr.Provider = "azure" if provider == "aws" else "aws"
    assert _gate(index, store, provider=other) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_invalid", None)


def test_gate_refuses_absence_failure_ambiguity_and_tampering() -> None:
    clean = tr.parse_junit_report(_junit([None, None], required=True))
    passing = _receipt(exit_code=0, record=clean)
    failed = _receipt(exit_code=1)
    other_passing = _receipt(exit_code=0, record=tr.parse_junit_report(_junit([None, None, None], required=True)))
    verify_s3 = {"kind": "verify-s3", "scenario_id": "A", "junit_sha256": "0" * 64}

    assert _gate(*_index_and_reader()) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_missing", None)
    assert _gate(*_index_and_reader(verify_s3)) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_missing", None)
    assert _gate(*_index_and_reader(failed)) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_failed", None)
    assert _gate(*_index_and_reader(passing, other_passing)) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_ambiguous", None)
    # A failed run superseded by a passing one passes on the passing receipt.
    index, store = _index_and_reader(failed, passing)
    assert _gate(index, store) == tr.TestcontainerRunGateVerdict(True, None, index[1]["receipt_sha256"])
    # Tampered document: the index row no longer hashes the stored bytes.
    index, store = _index_and_reader(passing)
    store[str(index[0]["receipt_sha256"])] = {**passing, "recorded_at": "2026-09-05T07:00:00Z"}
    assert _gate(index, store) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_invalid", None)
    # Wrong candidate on the receipt.
    index, store = _index_and_reader(passing)
    assert tr.testcontainer_run_gate(
        index, provider="aws", candidate_sha="d" * 40, read_receipt=lambda sha: store[sha]
    ) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_invalid", None)
    # Non-string receipt hash in the index.
    assert _gate([{**index[0], "receipt_sha256": 1}], store) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_invalid", None)
    with pytest.raises(AcceptanceInputError):
        _gate(index, store, provider="gcp")  # type: ignore[arg-type]


def test_gate_refuses_a_successful_exit_with_no_executed_tests() -> None:
    skipped = _receipt(exit_code=0, record=tr.parse_junit_report(_junit(["skipped", "skipped"])))
    assert _gate(*_index_and_reader(skipped)) == tr.TestcontainerRunGateVerdict(False, "testcontainer_run_failed", None)


def test_live_provider_requirement_refuses_local_postgres_evidence() -> None:
    clean = tr.parse_junit_report(_junit([None, None], required=True))
    for target, expected in ((DOCKER, False), (PROVISIONED, True)):
        receipt = _receipt("azure", exit_code=0, record=clean, target=target)
        index, store = _index_and_reader(receipt)
        verdict = tr.testcontainer_run_gate(
            index,
            provider="azure",
            candidate_sha=CANDIDATE,
            read_receipt=store.__getitem__,
            required_database="provisioned",
        )
        assert verdict.passed is expected
        if not expected:
            assert verdict.reason == "testcontainer_run_failed"


def test_gate_requires_every_postgres_witness_even_when_unrelated_tests_pass() -> None:
    passing = _junit([None], required=True)
    assert _gate(*_index_and_reader(_receipt(exit_code=0, record=tr.parse_junit_report(passing)))).passed
    for identity in tr.REQUIRED_POSTGRES_PROOF_IDS:
        classname, name = identity.split("::")
        case = f'<testcase classname="{classname}" name="{name}" time="0.1"/>'.encode()
        for replacement in (b"", case.replace(b"/>", b"><skipped/></testcase>")):
            incomplete = tr.parse_junit_report(passing.replace(case, replacement))
            assert identity not in incomplete.required_tests_passed
            assert _gate(*_index_and_reader(_receipt(exit_code=0, record=incomplete))).reason == "testcontainer_run_failed"
    unrelated = tr.parse_junit_report(_junit([None] * 50))
    assert _gate(*_index_and_reader(_receipt(exit_code=0, record=unrelated))).reason == "testcontainer_run_failed"


def test_junit_rejects_missing_or_duplicate_test_identities() -> None:
    case = b'<testcase classname="tests.testcontainer.t" name="test_one"/>'
    for cases in (case + case, b'<testcase name="test_one"/>', b'<testcase classname="tests.testcontainer.t"/>'):
        with pytest.raises(AcceptanceCheckError, match="testcontainer_junit"):
            tr.parse_junit_report(b"<testsuite>" + cases + b"</testsuite>")


@pytest.mark.parametrize("proofs", [["unrelated::test"], [1], "not-a-list", [next(iter(tr.REQUIRED_POSTGRES_PROOF_IDS))] * 2])
def test_stored_receipt_refuses_invalid_required_proof_ids(proofs: object) -> None:
    receipt = _receipt()
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        _validate({**receipt, "required_tests_passed": proofs})


def test_stored_receipt_cannot_claim_more_required_passes_than_passed_tests() -> None:
    receipt = _receipt()
    with pytest.raises(AcceptanceCheckError, match="receipt_store_schema"):
        _validate({**receipt, "required_tests_passed": sorted(tr.REQUIRED_POSTGRES_PROOF_IDS)})


def test_gate_verdict_is_internally_consistent() -> None:
    with pytest.raises(ValueError):
        tr.TestcontainerRunGateVerdict(passed=True, reason="testcontainer_run_failed", receipt_sha256="a" * 64)
    with pytest.raises(ValueError):
        tr.TestcontainerRunGateVerdict(passed=False, reason=None, receipt_sha256=None)
    with pytest.raises(ValueError):
        tr.TestcontainerRunGateVerdict(passed=False, reason="nope", receipt_sha256=None)  # type: ignore[arg-type]
    assert set(tr.TESTCONTAINER_RUN_GATE_REASONS) == {
        "testcontainer_run_missing",
        "testcontainer_run_ambiguous",
        "testcontainer_run_invalid",
        "testcontainer_run_failed",
    }
