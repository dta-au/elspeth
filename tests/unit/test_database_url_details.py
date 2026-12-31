"""Database URL categories in CLI, MCP and web diagnostics."""

import json
import threading
from pathlib import Path
from typing import cast

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine
from typer.testing import CliRunner

from elspeth.contracts.database_url import InvalidDatabaseURL, parse_database_url
from elspeth.core.config import _sanitize_dsn
from elspeth.core.landscape import database
from elspeth.mcp import query_control, query_worker, server
from elspeth.mcp.query_protocol import FrameKind, encode_frame
from elspeth.web import (
    aws_ecs_startup,
    azure_container_apps_acceptance,
    deployment_contract,
    doctor,
    external_state_startup,
    readiness,
    schema_probe,
)
from elspeth.web._acceptance_common import testcontainer_run
from elspeth.web._acceptance_common.errors import AcceptanceCheckError, AcceptanceInputError
from elspeth.web.config import WebSettings
from elspeth.web.schema_probe import SchemaState

_URL = "postgresql://RoleT3:DetailNeedleT3@HostT3:DetailNeedleT3/StoreT3"  # secret-scan: allow-this-line


def _assert_detail(detail: str, category: str = "bad_port") -> None:
    assert category in detail
    for fragment in ("postgresql", "RoleT3", "DetailNeedleT3", "HostT3", "StoreT3"):
        assert fragment not in detail


def test_audit_dsn_detail() -> None:
    marker, fingerprint, removed = _sanitize_dsn("bad-driver" + _URL.removeprefix("postgresql"))
    _assert_detail(marker, "malformed")
    assert "bad-driver" not in marker
    assert fingerprint is None
    assert not removed


def test_cli_health_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.cli import app

    monkeypatch.setenv("DATABASE_URL", _URL)
    monkeypatch.setenv("GIT_COMMIT_SHA", "local")
    result = CliRunner().invoke(app, ["health", "--json", "--skip-web"])
    check = json.loads(result.stdout)["checks"]["database"]
    assert check["status"] == "error"
    _assert_detail(check["value"])


@pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
@pytest.mark.parametrize("query", ["timeout=3", "uri=true&cache=shared"])
def test_cli_health_distinguishes_memory_from_literal_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str, query: str
) -> None:
    from elspeth.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"{driver}:///:memory:?{query}")
    monkeypatch.setenv("GIT_COMMIT_SHA", "local")
    result = CliRunner().invoke(app, ["health", "--json", "--skip-web"])
    check = json.loads(result.stdout)["checks"]["database"]
    if query == "timeout=3":
        assert check == {"status": "ok", "value": "connected"}
    else:
        assert check["status"] == "error"
        assert "URI parameters" in check["value"]
        assert query not in check["value"]
    assert not (tmp_path / ":memory:?cache=shared").exists()


def test_execution_failure_detail() -> None:
    from elspeth.web.execution.service import _operator_exc_message, _sanitize_error_for_client

    with pytest.raises(InvalidDatabaseURL) as caught:
        parse_database_url(_URL)
    _assert_detail(_sanitize_error_for_client(caught.value))
    _assert_detail(_operator_exc_message(caught.value))


def test_schema_target_detail() -> None:
    with pytest.raises(schema_probe.DatabaseTargetConflictError) as caught:
        schema_probe.postgres_logical_target_key(_URL)
    _assert_detail(str(caught.value))
    _assert_detail(doctor.database_target_check(_URL, _URL).detail)


def test_azure_engine_detail() -> None:
    name = "ELSPETH_ACCEPTANCE_LANDSCAPE_URL"
    with pytest.raises(AcceptanceCheckError) as caught:
        azure_container_apps_acceptance._engine({name: _URL}, name)
    _assert_detail(str(caught.value))
    _assert_detail(repr(azure_container_apps_acceptance.acceptance_error_envelope(caught.value)))
    assert caught.value.__context__ is None


def test_readiness_detail() -> None:
    with pytest.raises(InvalidDatabaseURL) as caught:
        readiness._readiness_engine_kwargs(_URL)
    database_check, schema_check = readiness._exception_failures(("session_db", "session_schema"), caught.value)
    _assert_detail(database_check.detail)
    assert schema_check.detail == "not checked: connectivity probe failed"
    _assert_detail(readiness._exception_failures(("other",), caught.value)[0].detail)


@pytest.mark.asyncio
async def test_readiness_evaluation_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object) -> None:
        parse_database_url(_URL)

    runner = readiness.ReadinessProbeRunner()
    monkeypatch.setattr(runner, "run", refuse)
    try:
        report = await readiness.readiness_report(
            WebSettings.model_construct(), cast(Engine, object()), runner, "external-postgresql", instance_draining=threading.Event()
        )
    finally:
        runner.close()
    assert not report.ready
    assert report.checks
    for check in report.checks:
        _assert_detail(check.detail)


def test_doctor_settings_detail() -> None:
    with pytest.raises(ValidationError) as caught:
        WebSettings.model_validate({"session_db_url": _URL})
    _assert_detail(doctor.sanitize_error("settings failed", caught.value))


def test_doctor_detail() -> None:
    with pytest.raises(InvalidDatabaseURL) as caught:
        parse_database_url(_URL)
    _assert_detail(doctor.sanitize_error("inspection failed", caught.value))
    inspection = doctor._inspect_database("session_schema", _URL, schema_probe.probe_session_schema, require_authenticated_tls=False)
    _assert_detail(inspection.schema.detail)
    initialized = doctor._initialize_database("session_schema", _URL, schema_probe.probe_session_schema, schema_probe.init_session_schema)
    _assert_detail(initialized.detail)


def test_aws_schema_label_is_independent_of_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise external_state_startup.ExternalStateSchemaNotReadyError("Schema unavailable", label="landscape_schema")

    monkeypatch.setattr(external_state_startup, "validate_only_schema_or_raise", refuse)
    with pytest.raises(aws_ecs_startup.AwsEcsSchemaNotReadyError) as caught:
        aws_ecs_startup.validate_only_schema_or_raise(WebSettings.model_construct(), cast(Engine, object()))
    assert "AWS ECS landscape_schema" in str(caught.value)
    assert "doctor aws-ecs" in str(caught.value)


def test_landscape_descriptor_detail() -> None:
    _assert_detail(database._safe_database_descriptor(_URL))


def test_mcp_descriptor_detail() -> None:
    _assert_detail(server._safe_database_descriptor(_URL))


def test_provisioned_target_detail() -> None:
    with pytest.raises(AcceptanceInputError) as caught:
        testcontainer_run.resolve_testcontainer_run_target({testcontainer_run.PROVISIONED_POSTGRES_URL_ENV: _URL})
    _assert_detail(str(caught.value))


def test_dialect_detail() -> None:
    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract._database_dialect("landscape_url", _URL)
    _assert_detail(str(caught.value))


def test_external_contract_detail() -> None:
    check = deployment_contract._check_external_postgres_url("landscape", "LANDSCAPE_URL", _URL, deployment_target="default")
    assert not check.ok
    _assert_detail(check.detail)


@pytest.mark.parametrize("aws", [False, True])
def test_external_schema_detail(aws: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = WebSettings.model_construct(landscape_url=_URL)
    monkeypatch.setattr(external_state_startup, "_probe_with_connection_budget", lambda *_args, **_kwargs: SchemaState.CURRENT)
    startup = aws_ecs_startup if aws else external_state_startup
    with pytest.raises(external_state_startup.ExternalStateSchemaNotReadyError) as caught:
        startup.validate_only_schema_or_raise(settings, cast(Engine, object()))
    assert "landscape_schema" in str(caught.value)
    assert ("doctor aws-ecs" if aws else "doctor deployment") in str(caught.value)
    _assert_detail(str(caught.value))


@pytest.mark.parametrize("url", [_URL, "bad-driver" + _URL.removeprefix("postgresql")])
def test_query_worker_database_frame(url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = query_worker.QueryRequest(url, None, "SELECT 1", None, 1)
    monkeypatch.setattr(query_worker, "_read_request", lambda _stream: request)
    monkeypatch.setattr(query_control, "QueryControl", lambda _fd: object())
    with (tmp_path / "request").open("w+b") as stream:
        assert query_worker._run_query(stream) == encode_frame(FrameKind.DATABASE)
