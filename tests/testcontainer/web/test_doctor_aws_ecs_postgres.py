"""Real PostgreSQL CLI proofs for ``elspeth doctor aws-ecs``."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts.advisory_locks import ELSPETH_SCHEMA_INIT_LOCK_CLASSID
from elspeth.web.schema_probe import SchemaState, probe_landscape_schema, probe_session_schema
from elspeth.web.sessions.engine import create_session_engine

pytestmark = [
    pytest.mark.testcontainer,
    pytest.mark.usefixtures("aws_rds_trust_test_override"),
]

_SAFE_IDENTIFIER = re.compile(r"[a-z0-9_]+\Z")
_PROCESS_TIMEOUT_SECONDS = 120.0
_PROCESS_STOP_TIMEOUT_SECONDS = 5.0


def _identifier(prefix: str) -> str:
    value = f"{prefix}_{uuid.uuid4().hex}"
    assert _SAFE_IDENTIFIER.fullmatch(value)
    return value


def _render_url(base_url: str | URL, *, database: str) -> str:
    return make_url(base_url).set(database=database).render_as_string(hide_password=False)


@dataclass(frozen=True, slots=True)
class _DatabasePair:
    session_url: str
    landscape_url: str


@pytest.fixture
def database_pair(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    session_database = _identifier("doctor_session")
    landscape_database = _identifier("doctor_landscape")
    assert session_database != landscape_database

    admin = create_engine(external_deployment_postgres_url)
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{session_database}"')
        connection.exec_driver_sql(f'CREATE DATABASE "{landscape_database}"')

    try:
        yield _DatabasePair(
            session_url=_render_url(external_deployment_postgres_url, database=session_database),
            landscape_url=_render_url(external_deployment_postgres_url, database=landscape_database),
        )
    finally:
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f'DROP DATABASE "{session_database}" WITH (FORCE)')
            connection.exec_driver_sql(f'DROP DATABASE "{landscape_database}" WITH (FORCE)')
        admin.dispose()


@pytest.fixture(autouse=True)
def _clear_inherited_web_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith("ELSPETH_WEB__"):
            monkeypatch.delenv(key, raising=False)


def _doctor_environment(tmp_path: Path, databases: _DatabasePair) -> dict[str, str]:
    data_dir = tmp_path / "data"
    payload_dir = tmp_path / "payloads"
    for directory in (data_dir, data_dir / "blobs", payload_dir):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)

    environment = {key: value for key, value in os.environ.items() if not key.startswith("ELSPETH_WEB__")}
    environment.update(
        {
            "ELSPETH_WEB__DEPLOYMENT_TARGET": "aws-ecs",
            "ELSPETH_WEB__SESSION_DB_URL": databases.session_url,
            "ELSPETH_WEB__LANDSCAPE_URL": databases.landscape_url,
            "ELSPETH_WEB__DATA_DIR": str(data_dir),
            "ELSPETH_WEB__PAYLOAD_STORE_PATH": str(payload_dir),
            "ELSPETH_WEB__HOST": "0.0.0.0",
            "ELSPETH_WEB__SECRET_KEY": "doctor-aws-ecs-secret-0123456789-abcdefghijklmnopqrstuvwxyz",
            "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(bytes(range(32))).decode("ascii"),
            "ELSPETH_WEB__OPERATOR_TELEMETRY": "aws-otlp",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_SERVICE_NAME": "elspeth-web",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_ENVIRONMENT": "test",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE": "git-test",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_CLUSTER": "elspeth-test",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_SERVICE": "elspeth-web",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_FAMILY": "elspeth-web-task",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_REVISION": "1",
            "ELSPETH_WEB__OPERATOR_TELEMETRY_EXPORT_INTERVAL_SECONDS": "60",
            "ELSPETH_WEB__OPERATOR_PIPELINE_TELEMETRY_GRANULARITY": "lifecycle",
            "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "15",
            "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
            "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
            "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "85.0",
            "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
            "ELSPETH_WEB__COMPOSER_BOOT_PROBE_ENABLED": "false",
        }
    )
    return environment


def _read_report(stdout: str) -> list[dict[str, Any]]:
    payload = json.loads(stdout)
    assert isinstance(payload, list)
    assert payload
    assert all(isinstance(item, dict) for item in payload)
    report: list[dict[str, Any]] = payload
    names = [item.get("name") for item in report]
    assert all(isinstance(name, str) for name in names)
    assert len(names) == len(set(names))
    assert all(type(item.get("ok")) is bool for item in report)
    return report


def _assert_all_green_report(stdout: str) -> list[dict[str, Any]]:
    report = _read_report(stdout)
    assert all(item.get("ok") is True for item in report)
    return report


def _assert_schema_busy_report(stdout: str) -> list[dict[str, Any]]:
    report = _read_report(stdout)
    failures = [item for item in report if not item["ok"]]
    assert failures, "a failed CLI must explain its failure"
    for item in failures:
        assert item["name"] in {"session_schema", "landscape_schema"}, item
        assert item["detail"] == "another schema initialization is in progress; wait for it to finish and rerun", item
    return report


@pytest.mark.parametrize(
    "report",
    [
        [{"name": "landscape_schema", "ok": True, "detail": "current"}],
        [{"name": "landscape_schema", "ok": False, "detail": "schema is stale"}],
        [{"name": "session_tls", "ok": False, "detail": "another schema initialization is in progress; wait for it to finish and rerun"}],
        [
            {
                "name": "landscape_schema",
                "ok": None,
                "detail": "another schema initialization is in progress; wait for it to finish and rerun",
            }
        ],
    ],
    ids=["no-failure", "different-schema-error", "different-check", "malformed-status"],
)
def test_busy_report_assertion_rejects_other_outcomes(report: list[dict[str, Any]]) -> None:
    with pytest.raises(AssertionError):
        _assert_schema_busy_report(json.dumps(report))


def _assert_trust_and_transport_green(report: list[dict[str, Any]]) -> None:
    checks = {item["name"]: item for item in report}
    assert checks["rds_trust_root"]["ok"] is True
    assert checks["session_tls"]["ok"] is True
    assert checks["landscape_tls"]["ok"] is True
    assert "TLSv" in checks["session_tls"]["detail"]
    assert "TLSv" in checks["landscape_tls"]["detail"]
    # The runtime role reads every setting. The test server is ordinary PostgreSQL.
    assert checks["landscape_commit_route"]["ok"] is True
    assert "Observed: service=postgresql, " in checks["landscape_commit_route"]["detail"]


def _assert_schemas_current(databases: _DatabasePair) -> None:
    session_engine = create_session_engine(databases.session_url)
    landscape_engine = create_engine(databases.landscape_url)
    try:
        assert probe_session_schema(session_engine) is SchemaState.CURRENT
        assert probe_landscape_schema(landscape_engine) is SchemaState.CURRENT
    finally:
        session_engine.dispose()
        landscape_engine.dispose()


def _assert_private_database_values_absent(
    output: str,
    databases: _DatabasePair,
    environment: dict[str, str],
) -> None:
    for url in (databases.session_url, databases.landscape_url):
        parsed = make_url(url)
        private_values = (url, parsed.username, parsed.password, parsed.host, parsed.database)
        for value in private_values:
            if value:
                assert value not in output
    for key in (
        "ELSPETH_WEB__SECRET_KEY",
        "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY",
        "ELSPETH_WEB__DATA_DIR",
        "ELSPETH_WEB__PAYLOAD_STORE_PATH",
    ):
        assert environment[key] not in output


def test_doctor_init_schema_cli_succeeds_against_fresh_postgres(
    tmp_path: Path,
    database_pair: _DatabasePair,
) -> None:
    environment = _doctor_environment(tmp_path, database_pair)

    result = CliRunner().invoke(
        app,
        ["--no-dotenv", "doctor", "aws-ecs", "--init-schema", "--json"],
        env=environment,
    )

    assert result.exit_code == 0, result.output
    report = _assert_all_green_report(result.stdout)
    _assert_trust_and_transport_green(report)
    _assert_private_database_values_absent(result.stdout + result.stderr, database_pair, environment)
    _assert_schemas_current(database_pair)


def _stop_processes(processes: list[subprocess.Popen[str]]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        if process.poll() is not None:
            continue
        try:
            process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=_PROCESS_STOP_TIMEOUT_SECONDS)


@pytest.mark.parametrize("hold_landscape_lock", [False, True], ids=["concurrent", "bounded-busy"])
def test_concurrent_doctor_init_schema_cli_runs_are_safe(
    tmp_path: Path,
    database_pair: _DatabasePair,
    aws_rds_trust_subprocess_env: dict[str, str],
    hold_landscape_lock: bool,
) -> None:
    environment = _doctor_environment(tmp_path, database_pair)
    overrides = dict(aws_rds_trust_subprocess_env)
    existing_pythonpath = environment.get("PYTHONPATH")
    if existing_pythonpath:
        overrides["PYTHONPATH"] = overrides["PYTHONPATH"] + os.pathsep + existing_pythonpath
    environment.update(overrides)
    command = [
        sys.executable,
        "-m",
        "elspeth.cli",
        "--no-dotenv",
        "doctor",
        "aws-ecs",
        "--init-schema",
        "--json",
    ]
    lock_engine = create_engine(database_pair.landscape_url)
    lock_holder = lock_engine.connect()
    if hold_landscape_lock:
        lock_holder.execute(
            text("SELECT pg_catalog.pg_advisory_xact_lock(:classid, pg_catalog.hashtext('elspeth_schema_init'))"),
            {"classid": ELSPETH_SCHEMA_INIT_LOCK_CLASSID},
        )
    processes = [
        subprocess.Popen(
            command,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    completed: list[tuple[int, str, str]] = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(timeout=_PROCESS_TIMEOUT_SECONDS)
            completed.append((process.returncode, stdout, stderr))

        # A bounded busy result is the documented outcome if a peer still
        # holds the lock. Release the deliberate holder only after both CLI
        # processes finish, then prove the operator's explicit retry works.
        lock_holder.rollback()
        retry_needed = False
        for returncode, stdout, stderr in completed:
            assert returncode in (0, 1), f"stdout:\n{stdout}\nstderr:\n{stderr}"
            if returncode == 0:
                assert not hold_landscape_lock, "the held schema lock must prevent initialization"
                report = _assert_all_green_report(stdout)
            else:
                report = _assert_schema_busy_report(stdout)
                retry_needed = True
                if hold_landscape_lock:
                    assert any(item["name"] == "landscape_schema" and item["ok"] is False for item in report)
            _assert_trust_and_transport_green(report)
            _assert_private_database_values_absent(stdout + stderr, database_pair, environment)
        if retry_needed:
            retry = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=_PROCESS_TIMEOUT_SECONDS)
            assert retry.returncode == 0, f"stdout:\n{retry.stdout}\nstderr:\n{retry.stderr}"
            _assert_trust_and_transport_green(_assert_all_green_report(retry.stdout))
            _assert_private_database_values_absent(retry.stdout + retry.stderr, database_pair, environment)
        _assert_schemas_current(database_pair)
    finally:
        _stop_processes(processes)
        lock_holder.close()
        lock_engine.dispose()
