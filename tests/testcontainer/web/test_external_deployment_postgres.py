"""Real PostgreSQL proof for the provider-neutral external-state contract.

The target parameterization below verifies ELSPETH's runtime configuration
contract.  It is deliberately not evidence that a maintained deployment bundle
exists for every named target.  Run the focused suite sequentially with
``CI=1 uv run --frozen pytest -q -n 0 -m testcontainer``; parallel workers are
rejected before Docker starts so the suite cannot fan out containers.  The
complete copy-paste command is ``_SEQUENTIAL_TEST_COMMAND`` in the sibling
``conftest.py``.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import psycopg
import pytest
from click.testing import Result
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretBytes
from sqlalchemy import create_engine, event, inspect, select, update
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import OperationalError, ProgrammingError
from typer.testing import CliRunner

from elspeth.cli import app as cli_app
from elspeth.core.landscape.schema import payload_namespaces_table
from elspeth.web import readiness
from elspeth.web.app import create_app
from elspeth.web.config import WebSettings
from elspeth.web.external_state_startup import ExternalStateSchemaNotReadyError
from elspeth.web.schema_probe import (
    SchemaState,
    init_landscape_schema,
    init_session_schema,
    probe_landscape_schema,
    probe_session_schema,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import SESSION_SCHEMA_EPOCH
from elspeth.web.sessions.models import schema_identity_table as session_schema_identity_table

pytestmark = pytest.mark.testcontainer

_SAFE_IDENTIFIER = re.compile(r"[a-z0-9_]+\Z")
_RUNTIME_CONTRACT_TARGETS = (
    "docker-compose",
    "linux-systemd",
    "aws-ecs",
    "azure-container-apps",
    "kubernetes",
)


def test_sequential_execution_contract_is_guarded() -> None:
    shared_fixtures = importlib.import_module("tests.testcontainer.web.conftest")

    class _WorkerConfig:
        def __init__(self) -> None:
            self.workerinput: dict[str, object] = {}

    class _WorkerRequest:
        def __init__(self) -> None:
            self.config = _WorkerConfig()

    with pytest.raises(pytest.UsageError, match=r"-n 0 -m testcontainer") as exc_info:
        shared_fixtures._require_sequential_postgres_acceptance(cast(pytest.FixtureRequest, _WorkerRequest()))
    assert shared_fixtures._SEQUENTIAL_TEST_COMMAND in str(exc_info.value)

    aws_startup_tests = importlib.import_module("tests.testcontainer.web.test_aws_ecs_validate_only_startup")
    aws_doctor_tests = importlib.import_module("tests.testcontainer.web.test_doctor_aws_ecs_postgres")
    assert "external_deployment_postgres_url" in vars(shared_fixtures)
    assert "pytest_plugins" not in vars(aws_startup_tests)
    assert "pytest_plugins" not in vars(aws_doctor_tests)


def _identifier(prefix: str) -> str:
    value = f"{prefix}_{uuid.uuid4().hex}"
    assert _SAFE_IDENTIFIER.fullmatch(value)
    return value


def _render_url(
    base_url: str | URL,
    *,
    database: str,
    username: str | None = None,
    password: str | None = None,
) -> str:
    parsed = make_url(base_url).set(database=database)
    if username is not None:
        parsed = parsed.set(username=username, password=password)
    return parsed.render_as_string(hide_password=False)


def _psycopg_connect(url: str) -> psycopg.Connection[Any]:
    parsed = make_url(url)
    assert parsed.host is not None
    assert parsed.username is not None
    assert parsed.database is not None
    return psycopg.connect(
        host=parsed.host,
        port=parsed.port or 5432,
        dbname=parsed.database,
        user=parsed.username,
        password=parsed.password,
        autocommit=True,
    )


def _grant_runtime_startup_dml(session_owner_url: str, runtime_role: str) -> None:
    """Grant membership writes and the quota population-lock privilege.

    These tables live in the session database only. Provisioning runs before
    and after schema init, so each absent table is skipped; validate-only
    startup refuses an incomplete schema before runtime coordination begins.
    """
    with _psycopg_connect(session_owner_url) as owner:
        membership_table = owner.execute("SELECT to_regclass('public.web_instances')").fetchone()
        if membership_table is not None and membership_table[0] is not None:
            owner.execute(sql.SQL("GRANT INSERT, UPDATE ON web_instances TO {}").format(sql.Identifier(runtime_role)))
        quota_table = owner.execute("SELECT to_regclass('public.quota_policies')").fetchone()
        if quota_table is not None and quota_table[0] is not None:
            owner.execute(sql.SQL("GRANT UPDATE ON quota_policies TO {}").format(sql.Identifier(runtime_role)))


@dataclass(slots=True)
class _DatabasePair:
    postgres_url: str
    session_database: str
    landscape_database: str
    runtime_role: str
    runtime_password: str
    role_created: bool = False

    @property
    def session_owner_url(self) -> str:
        return _render_url(self.postgres_url, database=self.session_database)

    @property
    def landscape_owner_url(self) -> str:
        return _render_url(self.postgres_url, database=self.landscape_database)

    @property
    def session_runtime_url(self) -> str:
        assert self.role_created
        return _render_url(
            self.postgres_url,
            database=self.session_database,
            username=self.runtime_role,
            password=self.runtime_password,
        )

    @property
    def landscape_runtime_url(self) -> str:
        assert self.role_created
        return _render_url(
            self.postgres_url,
            database=self.landscape_database,
            username=self.runtime_role,
            password=self.runtime_password,
        )

    def provision_runtime_role(self) -> None:
        assert self.role_created is False
        with _psycopg_connect(self.postgres_url) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(self.runtime_role),
                    sql.Literal(self.runtime_password),
                )
            )
            for database in (self.session_database, self.landscape_database):
                admin.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(database),
                        sql.Identifier(self.runtime_role),
                    )
                )

        self.role_created = True
        self.grant_runtime_permissions()

    def grant_runtime_permissions(self) -> None:
        """Grant the documented minimum for startup with no configured quota.

        Read-only is no longer enough. A PostgreSQL replica registers itself in
        ``web_instances`` during the lifespan, so boot needs UPDATE (for the
        ``SELECT ... FOR UPDATE`` that claims the row) and INSERT (for a first
        registration). Quota population verification also needs UPDATE on
        ``quota_policies`` to authorize its table lock, even with no configured
        ceiling. First startup registers each payload namespace under the
        Landscape identity, then marks its provisioning state READY. This
        does not grant quota INSERT or Landscape audit writes needed for
        configured policy creation. Keep these grants narrow so a
        new boot write remains visible. "Validate-only" means DDL denied,
        which ``_assert_ddl_denied`` still pins, rather than no DML at boot.
        """
        assert self.role_created
        for owner_url in (self.session_owner_url, self.landscape_owner_url):
            with _psycopg_connect(owner_url) as owner:
                owner.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                owner.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(self.runtime_role)))
                owner.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(sql.Identifier(self.runtime_role)))
        _grant_runtime_startup_dml(self.session_owner_url, self.runtime_role)
        with _psycopg_connect(self.landscape_owner_url) as owner:
            # Some cases exercise startup before provisioning any schema.
            identity = owner.execute("SELECT to_regclass('public.payload_store_identity')").fetchone()
            if identity is not None and identity[0] is not None:
                owner.execute(sql.SQL("GRANT INSERT ON payload_store_identity TO {}").format(sql.Identifier(self.runtime_role)))
            namespaces = owner.execute("SELECT to_regclass('public.payload_namespaces')").fetchone()
            if namespaces is not None and namespaces[0] is not None:
                owner.execute(sql.SQL("GRANT INSERT, UPDATE (state) ON payload_namespaces TO {}").format(sql.Identifier(self.runtime_role)))


@pytest.fixture
def database_pair(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    databases = _DatabasePair(
        postgres_url=external_deployment_postgres_url,
        session_database=_identifier("external_session"),
        landscape_database=_identifier("external_landscape"),
        runtime_role=_identifier("external_runtime"),
        runtime_password=f"external-runtime-{uuid.uuid4().hex}",
    )
    assert databases.session_database != databases.landscape_database
    with _psycopg_connect(external_deployment_postgres_url) as admin:
        for database in (databases.session_database, databases.landscape_database):
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))

    try:
        yield databases
    finally:
        with _psycopg_connect(external_deployment_postgres_url) as admin:
            for database in (databases.session_database, databases.landscape_database):
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
            if databases.role_created:
                admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(databases.runtime_role)))


@pytest.fixture(autouse=True)
def _clear_inherited_web_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in tuple(os.environ):
        if key.startswith("ELSPETH_WEB__"):
            monkeypatch.delenv(key, raising=False)
    # Model the identity Container Apps injects, including the revision used
    # by its PostgreSQL membership row. Other startup profiles ignore it.
    monkeypatch.setenv("CONTAINER_APP_REVISION", "elspeth--postgres-contract")
    monkeypatch.setenv("CONTAINER_APP_REPLICA_NAME", "elspeth--postgres-contract-replica")


def _prepare_directories(tmp_path: Path) -> tuple[Path, Path]:
    data_dir = tmp_path / "data"
    payload_dir = tmp_path / "payloads"
    for directory in (data_dir, data_dir / "blobs", payload_dir):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    return data_dir, payload_dir


def _aws_settings() -> dict[str, str]:
    return {
        "operator_telemetry": "aws-otlp",
        "operator_telemetry_environment": "test",
        "operator_telemetry_release": "git-test",
        "operator_telemetry_ecs_cluster": "elspeth-test",
        "operator_telemetry_ecs_service": "elspeth-web",
        "operator_telemetry_task_definition_family": "elspeth-web-task",
        "operator_telemetry_task_definition_revision": "1",
    }


def _settings(
    tmp_path: Path,
    *,
    target: str,
    session_url: str,
    landscape_url: str,
) -> WebSettings:
    data_dir, payload_dir = _prepare_directories(tmp_path)
    target_settings = _aws_settings() if target == "aws-ecs" else {}
    if target == "azure-container-apps":
        target_settings["operator_telemetry_release"] = "a" * 40
    return WebSettings(
        deployment_target=target,  # type: ignore[arg-type]
        deployment_state_mode="external-postgresql",
        host="0.0.0.0",
        data_dir=data_dir,
        payload_store_path=payload_dir,
        session_db_url=session_url,
        landscape_url=landscape_url,
        secret_key="external-deployment-secret-key-with-more-than-32-bytes",
        shareable_link_signing_key=SecretBytes(bytes(range(32))),
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        composer_boot_probe_enabled=False,
        **target_settings,  # type: ignore[arg-type]
    )


def _doctor_environment(
    tmp_path: Path,
    *,
    target: str,
    session_url: str,
    landscape_url: str,
) -> dict[str, str]:
    data_dir, payload_dir = _prepare_directories(tmp_path)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("ELSPETH_WEB__")}
    environment.update(
        {
            "ELSPETH_WEB__DEPLOYMENT_TARGET": target,
            "ELSPETH_WEB__DEPLOYMENT_STATE_MODE": "external-postgresql",
            "ELSPETH_WEB__SESSION_DB_URL": session_url,
            "ELSPETH_WEB__LANDSCAPE_URL": landscape_url,
            "ELSPETH_WEB__DATA_DIR": str(data_dir),
            "ELSPETH_WEB__PAYLOAD_STORE_PATH": str(payload_dir),
            "ELSPETH_WEB__HOST": "0.0.0.0",
            "ELSPETH_WEB__SECRET_KEY": "doctor-deployment-secret-key-with-more-than-32-bytes",
            "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY": base64.b64encode(bytes(range(32))).decode("ascii"),
            "ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS": "15",
            "ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS": "200000",
            "ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS": "10",
            "ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS": "85.0",
            "ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE": "10",
            "ELSPETH_WEB__COMPOSER_BOOT_PROBE_ENABLED": "false",
        }
    )
    if target == "aws-ecs":
        environment.update(
            {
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
            }
        )
    return environment


def _invoke_doctor(environment: dict[str, str], *, init_schema: bool) -> Result:
    arguments = ["--no-dotenv", "doctor", "deployment"]
    if init_schema:
        arguments.append("--init-schema")
    arguments.append("--json")
    return CliRunner().invoke(cli_app, arguments, env=environment)


def _assert_all_green_report(stdout: str) -> None:
    payload = json.loads(stdout)
    assert isinstance(payload, list)
    assert payload
    assert all(isinstance(item, dict) and item.get("ok") is True for item in payload)
    names = [item["name"] for item in payload]
    assert len(names) == len(set(names))
    assert names[-3:] == ["landscape_commit_route", "session_schema", "landscape_schema"]
    assert payload[-3]["detail"].startswith("Locally durable PostgreSQL commits. Observed: service=postgresql, ")


def _assert_redacted(rendered: str, databases: _DatabasePair) -> None:
    assert databases.runtime_password not in rendered
    assert databases.session_runtime_url not in rendered
    assert databases.landscape_runtime_url not in rendered


def _assert_ddl_denied(url: str) -> None:
    engine = create_engine(url)
    try:
        with pytest.raises(ProgrammingError) as exc_info, engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE ddl_must_be_denied (id integer primary key)")
        assert isinstance(exc_info.value.orig, psycopg.errors.InsufficientPrivilege)
        assert exc_info.value.orig.sqlstate == "42501"
    finally:
        engine.dispose()


@pytest.mark.usefixtures("aws_rds_trust_test_override")
@pytest.mark.parametrize(
    ("target", "query_delay", "hold_first_probe"),
    [pytest.param(target, 0.0, False, id=target) for target in _RUNTIME_CONTRACT_TARGETS]
    + [
        pytest.param("kubernetes", 0.006, False, id="kubernetes-network-latency"),
        pytest.param("kubernetes", 0.0, True, id="kubernetes-transient-probe-timeout"),
    ],
)
def test_external_target_doctor_initializes_then_runtime_stays_validate_only(
    tmp_path: Path,
    database_pair: _DatabasePair,
    target: str,
    query_delay: float,
    hold_first_probe: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_probe = readiness._probe_database_engine
    entered = threading.Event()
    release = threading.Event()

    def latency(*_args: object) -> None:
        time.sleep(query_delay)

    def delayed_probe(
        engine: Engine,
        *,
        kind: Literal["session", "landscape"],
        schema_verdicts: readiness.SchemaShapeVerdicts,
    ) -> tuple[readiness.ReadinessCheck, ...]:
        if hold_first_probe and kind == "session" and not entered.is_set():
            entered.set()
            assert release.wait(timeout=15), "test did not release the first readiness probe"
        event.listen(engine, "before_cursor_execute", latency)
        try:
            return original_probe(engine, kind=kind, schema_verdicts=schema_verdicts)
        finally:
            event.remove(engine, "before_cursor_execute", latency)

    if query_delay or hold_first_probe:
        # A modest per-query roundtrip cost must fit the unchanged readiness
        # deadline; this fails when every table is reflected independently.
        monkeypatch.setattr(readiness, "_probe_database_engine", delayed_probe)
    environment = _doctor_environment(
        tmp_path,
        target=target,
        session_url=database_pair.session_owner_url,
        landscape_url=database_pair.landscape_owner_url,
    )

    doctor_result = _invoke_doctor(environment, init_schema=True)

    assert doctor_result.exit_code == 0, doctor_result.output
    _assert_all_green_report(doctor_result.stdout)
    if target == "azure-container-apps":
        report = {item["name"]: item for item in json.loads(doctor_result.stdout)}
        assert report["session_tls"]["ok"] is True
        assert report["landscape_tls"]["ok"] is True
        assert "TLSv" in report["session_tls"]["detail"]
        assert "TLSv" in report["landscape_tls"]["detail"]
    initialized_session = create_session_engine(database_pair.session_owner_url)
    initialized_landscape = create_engine(database_pair.landscape_owner_url)
    try:
        assert probe_session_schema(initialized_session) is SchemaState.CURRENT
        assert probe_landscape_schema(initialized_landscape) is SchemaState.CURRENT
    finally:
        initialized_session.dispose()
        initialized_landscape.dispose()

    database_pair.provision_runtime_role()
    _assert_ddl_denied(database_pair.session_runtime_url)
    _assert_ddl_denied(database_pair.landscape_runtime_url)
    settings = _settings(
        tmp_path,
        target=target,
        session_url=database_pair.session_runtime_url,
        landscape_url=database_pair.landscape_runtime_url,
    )
    assert settings.quota_container_tokens_per_day is None
    session_owner = create_session_engine(database_pair.session_owner_url)
    landscape_owner = create_engine(database_pair.landscape_owner_url)
    try:
        before_session = tuple(sorted(inspect(session_owner).get_table_names()))
        before_landscape = tuple(sorted(inspect(landscape_owner).get_table_names()))
        web_app = create_app(settings)
        namespaces = select(payload_namespaces_table.c.namespace, payload_namespaces_table.c.state).order_by(
            payload_namespaces_table.c.namespace
        )
        with landscape_owner.connect() as conn:
            assert conn.execute(namespaces).all() == []
        with TestClient(web_app) as client:
            assert web_app.state.share_grants.policy.reopen_policy.shared
            assert web_app.state.share_grants.binding.root == settings.get_payload_store_path().resolve() / "shares"
            with landscape_owner.connect() as conn:
                assert conn.execute(namespaces).all() == [("parent", "READY"), ("shares", "READY")]
            try:
                response = client.get("/api/ready")
                if hold_first_probe:
                    assert entered.is_set()
                    assert response.status_code == 503
                    by_name = {check["name"]: check for check in response.json()["checks"]}
                    assert by_name["session_db"]["detail"] == "probe timed out"
                    assert by_name["session_schema"]["ok"] is False
            finally:
                release.set()
            # Readiness deliberately fails closed on a transient probe timeout.
            # Wait for a fresh successful probe without relaxing its deadline or
            # retrying a schema/auth/filesystem refusal. The cache expires in 2s.
            deadline = time.monotonic() + 10
            transient_details = {
                "probe timed out",
                "probe already in flight",
                "probe failed (OperationalError)",
                "not checked: connectivity probe failed",
            }
            while response.status_code == 503 and time.monotonic() < deadline:
                failed_checks = [check for check in response.json()["checks"] if not check["ok"]]
                if not failed_checks or any(
                    check["name"] not in {"session_db", "session_schema", "landscape_db", "landscape_schema"}
                    or check["detail"] not in transient_details
                    for check in failed_checks
                ):
                    break
                time.sleep(0.1)
                response = client.get("/api/ready")

        assert response.status_code == 200, response.text
        assert response.json()["ready"] is True
        assert tuple(sorted(inspect(session_owner).get_table_names())) == before_session
        assert tuple(sorted(inspect(landscape_owner).get_table_names())) == before_landscape
    finally:
        session_owner.dispose()
        landscape_owner.dispose()


def test_external_apps_share_all_web_rate_budgets(tmp_path: Path, database_pair: _DatabasePair) -> None:
    """Real startup wiring must enforce one budget across separate app instances."""
    environment = _doctor_environment(
        tmp_path,
        target="kubernetes",
        session_url=database_pair.session_owner_url,
        landscape_url=database_pair.landscape_owner_url,
    )
    initialized = _invoke_doctor(environment, init_schema=True)
    assert initialized.exit_code == 0, initialized.output
    settings = _settings(
        tmp_path,
        target="kubernetes",
        session_url=database_pair.session_owner_url,
        landscape_url=database_pair.landscape_owner_url,
    ).model_copy(
        update={
            "composer_rate_limit_per_minute": 2,
            "write_rate_limit_per_minute": 2,
            "auth_rate_limit_per_minute": 2,
        }
    )
    first = create_app(settings)
    second = create_app(settings)

    async def check_budgets() -> None:
        for left, right in (
            (first.state.rate_limiter, second.state.rate_limiter),
            (first.state.write_rate_limiter, second.state.write_rate_limiter),
            (first.state.auth_rate_limiter, second.state.auth_rate_limiter),
        ):
            await left.check("shared-subject")
            await right.check("shared-subject")
            with pytest.raises(HTTPException) as refused:
                await right.check("shared-subject")
            assert refused.value.status_code == 429
            assert int(refused.value.headers["Retry-After"]) > 0

    try:
        asyncio.run(check_budgets())
    finally:
        first.state.session_engine.dispose()
        second.state.session_engine.dispose()


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_verified_tls_rejects_reachable_certificate_hostname_mismatch(database_pair: _DatabasePair, driver: str) -> None:
    parsed = make_url(database_pair.session_owner_url).set(drivername=driver)
    positive = create_engine(parsed, connect_args={"connect_timeout": 5})
    try:
        with positive.connect() as connection:
            assert connection.exec_driver_sql("SELECT 1").scalar_one() == 1
    finally:
        positive.dispose()

    assert parsed.host is not None
    address = socket.getaddrinfo(parsed.host, parsed.port or 5432, type=socket.SOCK_STREAM)[0][4][0]
    # Keep the actual reachable address and trusted CA, changing only the
    # certificate name to verify. This bypasses ELSPETH's target-override guard
    # solely to exercise the underlying driver's real handshake negative.
    negative = create_engine(
        parsed.set(host="certificate-mismatch.invalid"),
        connect_args={"hostaddr": address, "connect_timeout": 5},
    )
    try:
        with pytest.raises(OperationalError, match="does not match host name"), negative.connect():
            pytest.fail("the trusted certificate must not authenticate another hostname")
    finally:
        negative.dispose()


@pytest.mark.parametrize("field", ["session_db_url", "landscape_url"])
@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_aca_doctor_untrusted_ca_prevents_all_schema_initialization(
    tmp_path: Path, database_pair: _DatabasePair, field: str, driver: str
) -> None:
    unrelated_ca = tmp_path / "unrelated-ca.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-sha256",
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=unrelated-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            str(tmp_path / "unrelated-ca.key"),
            "-out",
            str(unrelated_ca),
        ],
        check=True,
        capture_output=True,
    )
    session_url = make_url(database_pair.session_owner_url).set(drivername=driver)
    landscape_url = make_url(database_pair.landscape_owner_url).set(drivername=driver)
    failing = session_url if field == "session_db_url" else landscape_url
    failing = failing.update_query_dict({"sslrootcert": str(unrelated_ca)})
    environment = _doctor_environment(
        tmp_path,
        target="azure-container-apps",
        session_url=(failing if field == "session_db_url" else session_url).render_as_string(hide_password=False),
        landscape_url=(failing if field == "landscape_url" else landscape_url).render_as_string(hide_password=False),
    )

    result = _invoke_doctor(environment, init_schema=True)

    assert result.exit_code == 1
    report = {item["name"]: item for item in json.loads(result.stdout)}
    failed_tls = "session_tls" if field == "session_db_url" else "landscape_tls"
    healthy_tls = "landscape_tls" if field == "session_db_url" else "session_tls"
    assert report["session_db_url"]["ok"] is True
    assert report["landscape_url"]["ok"] is True
    assert report["separate_db_targets"]["ok"] is True
    assert report[failed_tls]["ok"] is False
    assert report[healthy_tls]["ok"] is True
    assert report["landscape_commit_route"]["ok"] is (field == "session_db_url")
    assert report["session_schema"]["ok"] is False
    assert report["landscape_schema"]["ok"] is False
    for url in (session_url, landscape_url):
        rendered = result.stdout + result.stderr
        assert url.render_as_string(hide_password=False) not in rendered
        assert url.password is not None and url.password not in rendered
        engine = create_engine(url)
        try:
            assert inspect(engine).get_table_names() == []
        finally:
            engine.dispose()


def test_doctor_rejects_same_database_without_leaking_credentials(
    tmp_path: Path,
    database_pair: _DatabasePair,
) -> None:
    database_pair.provision_runtime_role()
    same_url = database_pair.session_runtime_url
    environment = _doctor_environment(
        tmp_path,
        target="docker-compose",
        session_url=same_url,
        landscape_url=same_url,
    )

    result = _invoke_doctor(environment, init_schema=True)

    assert result.exit_code == 1
    report = json.loads(result.stdout)
    by_name = {item["name"]: item for item in report}
    assert by_name["separate_db_targets"]["ok"] is False
    _assert_redacted(result.stdout + result.stderr, database_pair)
    owner = create_session_engine(database_pair.session_owner_url)
    try:
        assert inspect(owner).get_table_names() == []
    finally:
        owner.dispose()


def test_validate_only_startup_rejects_missing_and_stale_schema_without_leaking_credentials(
    tmp_path: Path,
    database_pair: _DatabasePair,
) -> None:
    session_owner = create_session_engine(database_pair.session_owner_url)
    landscape_owner = create_engine(database_pair.landscape_owner_url)
    try:
        init_landscape_schema(landscape_owner)
        database_pair.provision_runtime_role()
        settings = _settings(
            tmp_path,
            target="azure-container-apps",
            session_url=database_pair.session_runtime_url,
            landscape_url=database_pair.landscape_runtime_url,
        )

        with pytest.raises(ExternalStateSchemaNotReadyError, match="session_schema") as exc_info:
            create_app(settings)

        _assert_redacted(repr(exc_info.value), database_pair)
        assert probe_session_schema(session_owner) is SchemaState.MISSING

        init_session_schema(session_owner)
        database_pair.grant_runtime_permissions()
        with session_owner.begin() as connection:
            connection.execute(update(session_schema_identity_table).values(schema_epoch=SESSION_SCHEMA_EPOCH - 1))
        assert probe_session_schema(session_owner) is SchemaState.STALE

        with pytest.raises(ExternalStateSchemaNotReadyError, match="session_schema") as exc_info:
            create_app(settings)

        _assert_redacted(repr(exc_info.value), database_pair)
        assert probe_session_schema(session_owner) is SchemaState.STALE
        assert probe_landscape_schema(landscape_owner) is SchemaState.CURRENT
    finally:
        session_owner.dispose()
        landscape_owner.dispose()


def test_doctor_init_schema_fails_cleanly_when_initializer_cannot_run_ddl(
    tmp_path: Path,
    database_pair: _DatabasePair,
) -> None:
    database_pair.provision_runtime_role()
    environment = _doctor_environment(
        tmp_path,
        target="linux-systemd",
        session_url=database_pair.session_runtime_url,
        landscape_url=database_pair.landscape_runtime_url,
    )

    result = _invoke_doctor(environment, init_schema=True)

    assert result.exit_code == 1
    report = json.loads(result.stdout)
    by_name = {item["name"]: item for item in report}
    assert by_name["session_schema"]["ok"] is False
    assert by_name["landscape_schema"]["ok"] is False
    assert "initialization failed (ProgrammingError)" in by_name["session_schema"]["detail"]
    assert "initialization failed (ProgrammingError)" in by_name["landscape_schema"]["detail"]
    _assert_redacted(result.stdout + result.stderr, database_pair)
    session_owner = create_session_engine(database_pair.session_owner_url)
    landscape_owner = create_engine(database_pair.landscape_owner_url)
    try:
        assert probe_session_schema(session_owner) is SchemaState.MISSING
        assert probe_landscape_schema(landscape_owner) is SchemaState.MISSING
    finally:
        session_owner.dispose()
        landscape_owner.dispose()
