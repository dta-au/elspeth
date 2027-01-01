"""Unit tests for the AWS ECS doctor report and its safety boundaries."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock, create_autospec
from urllib.parse import quote

import pytest
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import OperationalError

import elspeth.web.doctor as doctor
from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.plugin_capabilities import (
    CapabilityDeclaration,
    ControlRole,
    PluginCapability,
)
from elspeth.core.config import TelemetrySettings
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.payload_ledger.durability import POSTGRES_DURABILITY_SQL
from elspeth.web.aws_rds_trust import AWS_RDS_GLOBAL_BUNDLE_PATH
from elspeth.web.config import WebSettings
from elspeth.web.deployment_contract import ContractCheck
from elspeth.web.doctor import (
    _aws_operator_telemetry_check,
    _aws_textract_plugin_check,
    _bedrock_guardrail_plugins_check,
    _initialize_database,
    _inspect_database,
    collect_checks,
    collect_deployment_checks,
    database_target_check,
    landscape_commit_route_check,
    plugin_and_dependency_checks,
    postgres_tls_check,
    probe_directory_writable,
    sanitize_error,
    schema_check,
)
from elspeth.web.schema_probe import (
    SchemaInitBusyError,
    SchemaLockCleanupError,
    SchemaState,
    init_session_schema,
    probe_landscape_schema,
    probe_session_schema,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import SessionSchemaError


def _settings(tmp_path: Path, **overrides: Any) -> WebSettings:
    data_dir = tmp_path / "data"
    payload_dir = tmp_path / "payloads"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "blobs").mkdir(exist_ok=True)
    payload_dir.mkdir(mode=0o700, exist_ok=True)
    values: dict[str, Any] = {
        "deployment_target": "aws-ecs",
        "operator_telemetry": "aws-otlp",
        "operator_telemetry_environment": "test",
        "operator_telemetry_release": "git-test",
        "operator_telemetry_ecs_cluster": "elspeth-test",
        "operator_telemetry_ecs_service": "elspeth-web",
        "operator_telemetry_task_definition_family": "elspeth-web-task",
        "operator_telemetry_task_definition_revision": "1",
        "host": "0.0.0.0",
        "session_db_url": (f"postgresql+psycopg://doctor:secret@db/session?sslmode=verify-full&sslrootcert={AWS_RDS_GLOBAL_BUNDLE_PATH}"),
        "landscape_url": (f"postgresql+psycopg://doctor:secret@db/landscape?sslmode=verify-full&sslrootcert={AWS_RDS_GLOBAL_BUNDLE_PATH}"),
        "data_dir": data_dir,
        "payload_store_path": payload_dir,
        "secret_key": "this-doctor-secret-is-long-enough",
        "shareable_link_signing_key": bytes(range(32)),
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
    }
    values.update(overrides)
    return WebSettings(**values)


def _by_name(checks: list[ContractCheck]) -> dict[str, ContractCheck]:
    return {check.name: check for check in checks}


@pytest.fixture(autouse=True)
def _verified_rds_trust_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor,
        "_aws_rds_trust_root_check",
        lambda: ContractCheck("rds_trust_root", True, "immutable RDS trust root verified"),
    )


_REAL_TRUST_ROOT_CHECK = doctor._aws_rds_trust_root_check
_LOCAL_SETTINGS = ("on", "on", "on", "", False, False)
_OBSERVED = (
    "Observed: service=postgresql, fsync=on, full_page_writes=on, synchronous_commit=on, "
    "synchronous_standby_names=empty, in_recovery=false."
)
_ROUTE_OK = ContractCheck("landscape_commit_route", True, f"Locally durable PostgreSQL commits. {_OBSERVED}")


def test_sanitize_error_exposes_only_context_and_exception_class() -> None:
    detail = sanitize_error(
        "payload probe failed",
        RuntimeError("postgresql://doctor:hunter2@secret-host/db /srv/private"),  # secret-scan: allow-this-line
    )

    assert detail == "payload probe failed (RuntimeError)"
    assert "hunter2" not in detail
    assert "secret-host" not in detail
    assert "/srv/private" not in detail


@pytest.mark.parametrize("label", ["data_dir", "payload_store", "blob"])
def test_owner_only_trust_root_probe_succeeds_without_named_artifact(tmp_path: Path, label: str) -> None:
    tmp_path.chmod(0o700)
    check = probe_directory_writable(label, tmp_path)

    assert check == ContractCheck(f"{label}_writable", True, f"{label} directory is writable")
    assert list(tmp_path.glob(".doctor-probe-*")) == []


@pytest.mark.parametrize("path_kind", ["none", "missing", "file"])
def test_non_directory_probe_fails_without_creating_anything(tmp_path: Path, path_kind: str) -> None:
    path: Path | None
    if path_kind == "none":
        path = None
    elif path_kind == "missing":
        path = tmp_path / "missing" / "nested"
    else:
        path = tmp_path / "not-a-directory"
        path.write_text("sentinel")

    before = set(tmp_path.rglob("*"))
    check = probe_directory_writable("payload", path)

    assert check.ok is False
    assert check.name == "payload_writable"
    assert set(tmp_path.rglob("*")) == before
    assert list(tmp_path.rglob(".doctor-probe-*")) == []


def test_probe_uses_mkstemp_with_unpredictable_prefix_and_target_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    calls: list[tuple[str, Path]] = []
    real_mkstemp = doctor.tempfile.mkstemp

    def spy_mkstemp(*, prefix: str, dir: Path) -> tuple[int, str]:
        calls.append((prefix, dir))
        return real_mkstemp(prefix=prefix, dir=dir)

    monkeypatch.setattr(doctor.tempfile, "mkstemp", spy_mkstemp)

    assert probe_directory_writable("blob", tmp_path).ok is True
    assert calls == [(".doctor-probe-", tmp_path)]
    assert list(tmp_path.glob(".doctor-probe-*")) == []


def test_probe_fsync_failure_is_sanitized_and_cleaned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    def fail_fsync(_fd: int) -> None:
        raise OSError("credential-url postgresql://user:hunter2@private/db")  # secret-scan: allow-this-line

    monkeypatch.setattr(doctor.os, "fsync", fail_fsync)

    check = probe_directory_writable("payload", tmp_path)

    assert check == ContractCheck("payload_writable", False, "payload directory probe failed (OSError)")
    assert "hunter2" not in check.detail
    assert list(tmp_path.glob(".doctor-probe-*")) == []


@pytest.mark.parametrize("failing_operation", ["write", "read"])
def test_probe_write_and_read_failures_are_sanitized_and_cleaned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing_operation: str,
) -> None:
    import elspeth.web.doctor as doctor

    real_fdopen = doctor.os.fdopen

    class FailingProbe:
        def __init__(self, fd: int, mode: str) -> None:
            self._file = real_fdopen(fd, mode)

        def __enter__(self) -> FailingProbe:
            return self

        def __exit__(self, *args: object) -> None:
            self._file.close()

        def write(self, value: bytes) -> int:
            if failing_operation == "write":
                raise OSError("postgresql://user:hunter2@private/db")  # secret-scan: allow-this-line
            return self._file.write(value)

        def flush(self) -> None:
            self._file.flush()

        def fileno(self) -> int:
            return self._file.fileno()

        def seek(self, offset: int) -> int:
            return self._file.seek(offset)

        def read(self) -> bytes:
            if failing_operation == "read":
                raise OSError("/private/payload/path")
            return self._file.read()

    monkeypatch.setattr(doctor.os, "fdopen", FailingProbe)

    check = probe_directory_writable("payload", tmp_path)

    assert check == ContractCheck("payload_writable", False, "payload directory probe failed (OSError)")
    assert "hunter2" not in check.detail
    assert "/private/payload/path" not in check.detail
    assert list(tmp_path.glob(".doctor-probe-*")) == []


def test_early_unlink_failure_is_sanitized_and_cleanup_removes_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    real_unlink = doctor.os.unlink
    calls = 0

    def fail_first_unlink(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *args: Any, **kwargs: Any) -> None:
        nonlocal calls
        # The garbage collector may remove another test's temporary files meanwhile.
        if ".doctor-probe-" in os.fsdecode(path):
            calls += 1
            if calls == 1:
                raise OSError("/secret/path")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(doctor.os, "unlink", fail_first_unlink)

    check = probe_directory_writable("data_dir", tmp_path)

    assert check == ContractCheck("data_dir_writable", False, "data_dir directory probe failed (OSError)")
    assert list(tmp_path.glob(".doctor-probe-*")) == []


def test_cleanup_failure_is_a_sanitized_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    real_unlink = doctor.os.unlink

    def fail_unlink(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *args: Any, **kwargs: Any) -> None:
        if ".doctor-probe-" in os.fsdecode(path):
            raise OSError("/secret/cleanup")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(doctor.os, "unlink", fail_unlink)

    check = probe_directory_writable("blob", tmp_path)

    assert check == ContractCheck("blob_writable", False, "blob directory probe cleanup failed (OSError)")


def test_two_concurrent_probes_do_not_collide(tmp_path: Path) -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: probe_directory_writable("data_dir", tmp_path), range(2)))

    assert all(check.ok for check in results)
    assert list(tmp_path.glob(".doctor-probe-*")) == []


def test_payload_symlink_fails_before_active_probe_and_redacts_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    target = tmp_path / "private-target"
    target.mkdir()
    symlink = tmp_path / "secret-payload-link"
    symlink.symlink_to(target, target_is_directory=True)
    # WebSettings normally resolves paths during validation. model_copy keeps
    # the raw public field shape here so this unit test exercises doctor's own
    # symlink boundary independently of that earlier normalization layer.
    settings = _settings(tmp_path).model_copy(update={"payload_store_path": symlink})
    real_mkstemp = doctor.tempfile.mkstemp

    def spy_mkstemp(*, prefix: str, dir: Path) -> tuple[int, str]:
        if dir in (symlink, target):
            pytest.fail("symlink must not be probed")
        return real_mkstemp(prefix=prefix, dir=dir)

    monkeypatch.setattr(doctor.tempfile, "mkstemp", spy_mkstemp)

    check = _by_name(collect_checks(settings))["payload_store_writable"]

    assert check.ok is False
    assert str(symlink) not in check.detail
    assert str(target) not in check.detail


@pytest.mark.parametrize("label", ["data_dir", "payload_store", "blob"])
def test_trust_root_symlink_fails_before_active_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    import elspeth.web.doctor as doctor

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(doctor.tempfile, "mkstemp", lambda **_kwargs: pytest.fail("symlink must not be probed"))

    check = probe_directory_writable(label, link)

    assert check == ContractCheck(f"{label}_writable", False, f"{label} directory must not be a symlink")


@pytest.mark.parametrize(
    ("label", "path_for", "check_name"),
    [
        ("data_dir", lambda settings: settings.data_dir, "data_dir_writable"),
        ("payload_store", lambda settings: settings.payload_store_path, "payload_store_writable"),
        ("blob", lambda settings: settings.data_dir / "blobs", "blob_writable"),
    ],
)
@pytest.mark.parametrize("unsafe_mode", [0o720, 0o702])
def test_group_or_world_writable_trust_root_fails_before_active_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    path_for: Callable[[WebSettings], Path | None],
    check_name: str,
    unsafe_mode: int,
) -> None:
    import elspeth.web.doctor as doctor

    settings = _settings(tmp_path)
    insecure_root = path_for(settings)
    assert insecure_root is not None
    insecure_root.chmod(unsafe_mode)
    probed_paths: list[Path] = []
    real_mkstemp = doctor.tempfile.mkstemp

    def spy_mkstemp(*, prefix: str, dir: Path) -> tuple[int, str]:
        probed_paths.append(dir)
        return real_mkstemp(prefix=prefix, dir=dir)

    monkeypatch.setattr(doctor.tempfile, "mkstemp", spy_mkstemp)

    check = _by_name(collect_checks(settings))[check_name]

    assert check.ok is False
    assert insecure_root not in probed_paths
    assert str(insecure_root) not in check.detail
    assert "group/world-writable" in check.detail


def test_collect_uses_raw_none_payload_path_not_derived_fallback(tmp_path: Path) -> None:
    settings = _settings(tmp_path, payload_store_path=None)
    derived_fallback = settings.get_payload_store_path()
    derived_fallback.mkdir(mode=0o700, exist_ok=True)

    check = _by_name(collect_checks(settings))["payload_store_writable"]

    assert check.ok is False
    assert list(derived_fallback.glob(".doctor-probe-*")) == []


def test_capability_failures_are_isolated_and_preserve_complete_report(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.infrastructure.manager as manager_module

    def fail_manager() -> object:
        raise RuntimeError("postgresql://user:password@private/db")  # secret-scan: allow-this-line

    monkeypatch.setattr(manager_module, "get_shared_plugin_manager", fail_manager)

    checks = plugin_and_dependency_checks()
    by_name = _by_name(checks)

    assert list(by_name) == [
        "aws_s3_plugin",
        "bedrock_provider",
        "aws_operator_telemetry",
        "bedrock_guardrail_plugins",
        "aws_textract_plugin",
        "psycopg_dependency",
        "psycopg2_dependency",
        "boto3_dependency",
        "ijson_dependency",
        "jinja2_dependency",
    ]
    assert by_name["aws_s3_plugin"].ok is False
    assert "password" not in by_name["aws_s3_plugin"].detail
    assert all(check.detail for check in checks)


def test_shared_dependency_checks_exclude_aws_only_capabilities() -> None:
    names = [check.name for check in plugin_and_dependency_checks(include_aws_checks=False)]

    assert names == [
        "psycopg_dependency",
        "psycopg2_dependency",
        "jinja2_dependency",
    ]


def test_operator_telemetry_check_resolves_actual_effective_policy(tmp_path: Path) -> None:
    check = _aws_operator_telemetry_check(_settings(tmp_path))

    assert check == ContractCheck("aws_operator_telemetry", True, "AWS task-local OTLP operator policy is registered")


def test_operator_telemetry_check_rejects_policy_shape_and_endpoint_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.operator_telemetry as operator_telemetry

    settings = _settings(tmp_path)
    effective = operator_telemetry.build_aws_operator_pipeline_telemetry(settings)
    exporter = effective.exporters[0]
    drifted_options = dict(exporter.options)
    drifted_options["headers"] = {"authorization": "private"}
    drifted_exporter = exporter.model_copy(update={"options": drifted_options})
    drifted_policy = effective.model_copy(update={"exporters": [drifted_exporter]})
    monkeypatch.setattr(
        operator_telemetry,
        "build_aws_operator_pipeline_telemetry",
        lambda _settings: drifted_policy,
    )

    assert _aws_operator_telemetry_check(settings).ok is False

    monkeypatch.setattr(operator_telemetry, "AWS_OTLP_ENDPOINT", "https://remote.invalid:4317")
    monkeypatch.setattr(
        operator_telemetry,
        "build_aws_operator_pipeline_telemetry",
        lambda web_settings: TelemetrySettings(
            enabled=True,
            granularity=web_settings.operator_pipeline_telemetry_granularity,
            exporters=[
                {
                    "name": "otlp",
                    "options": {
                        **exporter.options,
                        "endpoint": operator_telemetry.AWS_OTLP_ENDPOINT,
                    },
                }
            ],
        ),
    )

    assert _aws_operator_telemetry_check(settings).ok is False


def test_guardrail_registration_check_rejects_string_capability_impostors(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.infrastructure.manager as manager_module

    class _Manager:
        @staticmethod
        def get_transforms() -> list[object]:
            return [
                SimpleNamespace(
                    name="aws_bedrock_prompt_shield",
                    policy_capabilities=(
                        SimpleNamespace(
                            capability="prompt_shield",
                            control_role="input",
                            blocks_positive_detection=True,
                        ),
                    ),
                ),
                SimpleNamespace(
                    name="aws_bedrock_content_safety",
                    policy_capabilities=(
                        SimpleNamespace(
                            capability="content_safety",
                            control_role="output",
                            blocks_positive_detection=True,
                        ),
                    ),
                ),
            ]

    monkeypatch.setattr(manager_module, "get_shared_plugin_manager", _Manager)

    assert _bedrock_guardrail_plugins_check().ok is False


def test_guardrail_registration_check_accepts_typed_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.infrastructure.manager as manager_module

    class _Manager:
        @staticmethod
        def get_transforms() -> list[object]:
            return [
                SimpleNamespace(
                    name="aws_bedrock_prompt_shield",
                    policy_capabilities=(
                        CapabilityDeclaration(
                            capability=PluginCapability.PROMPT_SHIELD,
                            control_role=ControlRole.INPUT,
                            blocks_positive_detection=True,
                        ),
                    ),
                ),
                SimpleNamespace(
                    name="aws_bedrock_content_safety",
                    policy_capabilities=(
                        CapabilityDeclaration(
                            capability=PluginCapability.CONTENT_SAFETY,
                            control_role=ControlRole.OUTPUT,
                            blocks_positive_detection=True,
                        ),
                    ),
                ),
            ]

    monkeypatch.setattr(manager_module, "get_shared_plugin_manager", _Manager)

    assert _bedrock_guardrail_plugins_check().ok is True


def test_textract_registration_check_accepts_registered_transform() -> None:
    check = _aws_textract_plugin_check()

    assert check == ContractCheck(
        "aws_textract_plugin",
        True,
        "aws_textract_document_analysis transform is registered",
    )


def test_textract_registration_check_fails_when_transform_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.infrastructure.manager as manager_module

    class _Manager:
        @staticmethod
        def get_transforms() -> list[object]:
            return [SimpleNamespace(name="llm")]

    monkeypatch.setattr(manager_module, "get_shared_plugin_manager", _Manager)

    check = _aws_textract_plugin_check()

    assert check.ok is False
    assert check.detail == "aws_textract_document_analysis transform must be registered"


def test_textract_registration_check_redacts_discovery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.infrastructure.manager as manager_module

    def fail_manager() -> object:
        raise RuntimeError("postgresql://user:password@private/db")  # secret-scan: allow-this-line

    monkeypatch.setattr(manager_module, "get_shared_plugin_manager", fail_manager)

    check = _aws_textract_plugin_check()

    assert check.ok is False
    assert "password" not in check.detail
    assert "private" not in check.detail


@pytest.mark.parametrize(
    ("module_name", "check_name"),
    [
        ("elspeth.plugins.transforms.llm.transform", "bedrock_provider"),
        ("psycopg", "psycopg_dependency"),
        ("psycopg2", "psycopg2_dependency"),
        ("boto3", "boto3_dependency"),
        ("ijson", "ijson_dependency"),
        ("jinja2", "jinja2_dependency"),
    ],
)
def test_each_lazy_import_failure_keeps_other_named_checks(
    module_name: str,
    check_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    real_import = doctor.importlib.import_module

    def selective_import(name: str, package: str | None = None) -> object:
        if name == module_name:
            raise RuntimeError("secret import failure /private/path")
        return real_import(name, package)

    monkeypatch.setattr(doctor.importlib, "import_module", selective_import)

    checks = plugin_and_dependency_checks()
    by_name = _by_name(checks)

    assert len(checks) == 10
    assert by_name[check_name].ok is False
    assert "secret import failure" not in by_name[check_name].detail
    assert "/private/path" not in by_name[check_name].detail


def test_collection_never_touches_auth_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    auth_db = tmp_path / "auth.db"
    auth_db.write_bytes(b"immutable-auth-sentinel")
    before_bytes = auth_db.read_bytes()
    before_stat = auth_db.stat()

    checks = collect_checks(_settings(tmp_path))

    after_stat = auth_db.stat()
    assert auth_db.read_bytes() == before_bytes
    assert after_stat == before_stat
    assert all("auth" not in check.name for check in checks)


def test_collection_blocks_postgresql_tls_downgrade_before_database_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_database_states(monkeypatch, SchemaState.CURRENT, SchemaState.CURRENT, events)
    settings = _settings(
        tmp_path,
        session_db_url=("postgresql+psycopg://doctor:secret@db/session?sslmode=disable&sslrootcert=/private/ca.pem"),
    )

    checks = _by_name(collect_checks(settings))

    assert checks["session_db_url"].ok is False
    assert checks["session_schema"].ok is False
    assert checks["landscape_schema"].ok is False
    assert events == []
    assert "/private/ca.pem" not in repr(checks)


def test_failed_trust_root_blocks_every_database_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_database_states(
        monkeypatch,
        SchemaState.CURRENT,
        SchemaState.CURRENT,
        events,
    )
    monkeypatch.setattr(
        doctor,
        "_aws_rds_trust_root_check",
        lambda: ContractCheck(
            "rds_trust_root",
            False,
            "immutable RDS trust root verification failed (digest_mismatch)",
        ),
    )

    all_checks = collect_checks(_settings(tmp_path))
    checks = _by_name(all_checks)

    assert checks["rds_trust_root"].ok is False
    assert [check.name for check in all_checks][-5:] == [
        "session_tls",
        "landscape_tls",
        "landscape_commit_route",
        "session_schema",
        "landscape_schema",
    ]
    assert checks["session_tls"].ok is False
    assert checks["landscape_tls"].ok is False
    assert checks["landscape_commit_route"].ok is False
    assert "were not checked" in checks["landscape_commit_route"].detail
    assert checks["session_schema"].ok is False
    assert checks["landscape_schema"].ok is False
    assert events == []


def test_trust_root_check_formats_real_digest_mismatch_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        doctor.aws_rds_trust,
        "verify_aws_rds_trust_bundle",
        lambda: (_ for _ in ()).throw(
            doctor.aws_rds_trust.AwsRdsTrustBundleError(
                "digest_mismatch",
                actual_sha256="f" * 64,
            )
        ),
    )

    check = _REAL_TRUST_ROOT_CHECK()

    assert check.name == "rds_trust_root"
    assert check.ok is False
    assert "digest_mismatch" in check.detail
    assert str(doctor.aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_PATH) in check.detail
    assert doctor.aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_SHA256 in check.detail
    assert "f" * 64 in check.detail


@pytest.mark.parametrize(
    "target",
    ["docker-compose", "linux-systemd", "aws-ecs", "azure-container-apps", "kubernetes"],
)
def test_deployment_collector_retains_common_contract_and_aca_tls_checks(
    target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    _patch_database_states(monkeypatch, SchemaState.CURRENT, SchemaState.CURRENT, events)

    checks = collect_deployment_checks(
        _settings(
            tmp_path,
            deployment_target=target,
            deployment_state_mode="external-postgresql",
        )
    )

    assert [check.name for check in checks] == [
        "deployment_target",
        "deployment_state_mode",
        "session_db_url",
        "landscape_url",
        "separate_db_targets",
        "data_dir",
        "payload_store_path",
        "host",
        "secret_key",
        "shareable_link_signing_key",
        "data_dir_writable",
        "payload_store_writable",
        "blob_writable",
        "psycopg_dependency",
        "psycopg2_dependency",
        "jinja2_dependency",
        *(["session_tls", "landscape_tls"] if target == "azure-container-apps" else []),
        "landscape_commit_route",
        "session_schema",
        "landscape_schema",
    ]
    assert _by_name(checks)["session_schema"] == ContractCheck("session_schema", True, "current")
    assert _by_name(checks)["landscape_schema"] == ContractCheck("landscape_schema", True, "current")
    assert not {
        "aws_s3_plugin",
        "bedrock_provider",
        "aws_operator_telemetry",
        "bedrock_guardrail_plugins",
        "aws_textract_plugin",
        "boto3_dependency",
        "ijson_dependency",
    }.intersection(_by_name(checks))
    assert events == ["inspect:session_schema", "inspect:landscape_schema"]


def test_deployment_init_schema_rejects_sqlite_mode_before_any_database_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    settings = _settings(
        tmp_path,
        deployment_target="linux-systemd",
        deployment_state_mode="sqlite-single",
        session_db_url="sqlite:///private-session.db",
        landscape_url="sqlite:///private-landscape.db",
    )
    monkeypatch.setattr(doctor, "_inspect_database", lambda *_args, **_kwargs: pytest.fail("must not inspect SQLite"))
    monkeypatch.setattr(
        doctor,
        "_initialize_database",
        lambda *_args, **_kwargs: pytest.fail("must not initialize or replace SQLite"),
    )

    checks = _by_name(collect_deployment_checks(settings, init_schema=True))

    assert checks["deployment_state_mode"] == ContractCheck(
        "deployment_state_mode",
        False,
        "ELSPETH_WEB__DEPLOYMENT_STATE_MODE must resolve to external PostgreSQL for this startup contract",
    )
    assert checks["session_schema"].ok is False
    assert checks["landscape_schema"].ok is False


@pytest.mark.parametrize("field", ["session_db_url", "landscape_url"])
def test_aca_failed_tls_url_blocks_all_database_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    settings = _settings(tmp_path, deployment_target="azure-container-apps").model_copy(
        update={field: "postgresql+psycopg://user:password@db/unverified?sslmode=require"}
    )
    inspector = create_autospec(doctor._inspect_database, side_effect=AssertionError("must not inspect"))
    initializer = create_autospec(doctor._initialize_database, side_effect=AssertionError("must not initialize"))
    monkeypatch.setattr(doctor, "_inspect_database", inspector)
    monkeypatch.setattr(doctor, "_initialize_database", initializer)

    checks = _by_name(collect_deployment_checks(settings, init_schema=True))

    assert checks[field].ok is False
    assert checks["session_tls"].ok is False
    assert checks["landscape_tls"].ok is False
    inspector.assert_not_called()
    initializer.assert_not_called()


@pytest.mark.parametrize("tls_ok", [False, True])
def test_aca_collects_preflight_tls_and_blocks_initialization_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_ok: bool
) -> None:
    def inspect(label: str, _url: str, _probe: object, *, require_authenticated_tls: bool) -> doctor._Inspection:
        assert require_authenticated_tls is True
        tls_name = "session_tls" if label == "session_schema" else "landscape_tls"
        return doctor._Inspection(
            SchemaState.MISSING,
            schema_check(label, SchemaState.MISSING),
            ContractCheck(tls_name, tls_ok, "TLS result"),
            _ROUTE_OK if label == "landscape_schema" else None,
        )

    initializer = create_autospec(doctor._initialize_database, return_value=ContractCheck("initialized", True, "initialized"))
    monkeypatch.setattr(doctor, "_inspect_database", inspect)
    monkeypatch.setattr(doctor, "_initialize_database", initializer)
    _patch_auxiliary_checks_green(monkeypatch)
    monkeypatch.setattr(doctor, "plugin_and_dependency_checks", lambda **_kwargs: [])

    checks = _by_name(collect_deployment_checks(_settings(tmp_path, deployment_target="azure-container-apps"), init_schema=True))

    assert checks["session_tls"].ok is tls_ok
    assert checks["landscape_tls"].ok is tls_ok
    if tls_ok:
        assert initializer.call_count == 2
    else:
        initializer.assert_not_called()


def test_aws_compatibility_collector_rejects_non_aws_target_before_common_collection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    monkeypatch.setattr(
        doctor,
        "_collect_deployment_checks",
        lambda *_args, **_kwargs: pytest.fail("must require aws-ecs before common collection"),
        raising=False,
    )

    checks = collect_checks(
        _settings(
            tmp_path,
            deployment_target="azure-container-apps",
            deployment_state_mode="external-postgresql",
        )
    )

    assert checks == [
        ContractCheck(
            "deployment_target",
            False,
            "ELSPETH_WEB__DEPLOYMENT_TARGET must be aws-ecs",
        )
    ]


def test_task1_check_names_are_exact_ordered_and_unique(tmp_path: Path) -> None:
    names = [check.name for check in collect_checks(_settings(tmp_path))]

    assert names == [
        "deployment_target",
        "deployment_state_mode",
        "session_db_url",
        "landscape_url",
        "separate_db_targets",
        "data_dir",
        "payload_store_path",
        "host",
        "secret_key",
        "shareable_link_signing_key",
        "operator_telemetry",
        "operator_telemetry_environment",
        "operator_telemetry_release",
        "operator_telemetry_ecs_cluster",
        "operator_telemetry_ecs_service",
        "operator_telemetry_task_definition_family",
        "operator_telemetry_task_definition_revision",
        "data_dir_writable",
        "payload_store_writable",
        "blob_writable",
        "aws_s3_plugin",
        "bedrock_provider",
        "aws_operator_telemetry",
        "bedrock_guardrail_plugins",
        "aws_textract_plugin",
        "psycopg_dependency",
        "psycopg2_dependency",
        "boto3_dependency",
        "ijson_dependency",
        "jinja2_dependency",
        "rds_trust_root",
        "session_tls",
        "landscape_tls",
        "landscape_commit_route",
        "session_schema",
        "landscape_schema",
    ]
    assert len(names) == len(set(names))


def test_payload_contract_rejects_same_mode_bits_as_doctor(tmp_path: Path) -> None:
    from elspeth.core.payload_store import FilesystemPayloadStore

    payload = tmp_path / "payload"
    payload.mkdir(mode=0o700)
    payload.chmod(payload.stat().st_mode | stat.S_IWGRP)

    with pytest.raises(ValueError, match="group/world-writable"):
        FilesystemPayloadStore(payload)
    check = _by_name(collect_checks(_settings(tmp_path, payload_store_path=payload)))["payload_store_writable"]
    assert check.ok is False


@pytest.mark.parametrize(
    ("session_url", "landscape_url"),
    [
        (
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database",
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database",
        ),
        (
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database",
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database?options=-cstatement_timeout%3D10",
        ),
        (
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database?options=-csearch_path%3Dsame_schema",
            "postgresql+psycopg://gate_user:gate_password@gate-host/gate_database?options=-csearch_path%3Dsame_schema",
        ),
    ],
)
def test_database_target_gate_fails_closed_and_redacts_target_material(session_url: str, landscape_url: str) -> None:
    check = database_target_check(session_url, landscape_url)

    assert check.ok is False
    assert check.name == "separate_db_targets"
    for fragment in ("gate_user", "gate_password", "gate-host", "gate_database", "same_schema", "statement_timeout"):
        assert fragment not in check.detail


def test_database_target_gate_accepts_distinct_explicit_schemas_in_same_database() -> None:
    check = database_target_check(
        "postgresql+psycopg://user:password@host/shared?options=-csearch_path%3Dsessions",
        "postgresql+psycopg://user:password@host/shared?options=-csearch_path%3Dlandscape",
    )

    assert check == ContractCheck("separate_db_targets", True, "session and Landscape targets are provably distinct")


def _patch_auxiliary_checks_green(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    monkeypatch.setattr(
        doctor,
        "probe_directory_writable",
        lambda label, _path: ContractCheck(f"{label}_writable", True, f"{label} ready"),
    )
    monkeypatch.setattr(
        doctor,
        "_probe_payload_store",
        lambda _path: ContractCheck("payload_store_writable", True, "payload_store ready"),
    )
    monkeypatch.setattr(
        doctor,
        "plugin_and_dependency_checks",
        lambda *, settings=None: [
            ContractCheck(name, True, "ready")
            for name in (
                "aws_s3_plugin",
                "bedrock_provider",
                "aws_operator_telemetry",
                "bedrock_guardrail_plugins",
                "aws_textract_plugin",
                "psycopg_dependency",
                "psycopg2_dependency",
                "boto3_dependency",
                "ijson_dependency",
                "jinja2_dependency",
            )
        ],
    )


def test_failing_target_gate_prevents_engine_probe_and_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    _patch_auxiliary_checks_green(monkeypatch)
    shared = "postgresql+psycopg://user:password@host/shared"
    settings = _settings(tmp_path, session_db_url=shared, landscape_url=shared)
    inspect_database = create_autospec(_inspect_database, side_effect=AssertionError("must not inspect"))
    initialize_database = create_autospec(_initialize_database, side_effect=AssertionError("must not initialize"))
    monkeypatch.setattr(doctor, "_inspect_database", inspect_database)
    monkeypatch.setattr(doctor, "_initialize_database", initialize_database)

    checks = _by_name(collect_checks(settings, init_schema=True))

    assert checks["separate_db_targets"].ok is False
    assert checks["session_schema"].ok is False
    assert checks["landscape_schema"].ok is False
    inspect_database.assert_not_called()
    initialize_database.assert_not_called()


def test_bad_url_contract_prevents_target_comparison_and_all_database_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    _patch_auxiliary_checks_green(monkeypatch)
    settings = _settings(tmp_path, session_db_url="sqlite:///forbidden.db")
    target_check = create_autospec(database_target_check, side_effect=AssertionError("must not compare"))
    inspect_database = create_autospec(_inspect_database, side_effect=AssertionError("must not inspect"))
    monkeypatch.setattr(doctor, "database_target_check", target_check)
    monkeypatch.setattr(doctor, "_inspect_database", inspect_database)

    checks = _by_name(collect_checks(settings))

    assert checks["session_db_url"].ok is False
    assert checks["separate_db_targets"].ok is False
    target_check.assert_not_called()
    inspect_database.assert_not_called()


@pytest.mark.parametrize(
    ("label", "state", "ok", "detail"),
    [
        ("session_schema", SchemaState.CURRENT, True, "current"),
        ("session_schema", SchemaState.MISSING, False, "missing; rerun with --init-schema"),
        (
            "session_schema",
            SchemaState.STALE,
            False,
            "stale; preserve the session database; select an explicitly new compatible store, then rerun doctor",
        ),
        ("landscape_schema", SchemaState.CURRENT, True, "current"),
        ("landscape_schema", SchemaState.MISSING, False, "missing; rerun with --init-schema"),
        (
            "landscape_schema",
            SchemaState.PARTIAL,
            False,
            "partial; preserve the Landscape database; select an explicitly new compatible store, then rerun doctor",
        ),
        (
            "landscape_schema",
            SchemaState.STALE,
            False,
            "stale; preserve the Landscape database; select an explicitly new compatible store, then rerun doctor",
        ),
    ],
)
def test_schema_state_details_are_static(label: str, state: SchemaState, ok: bool, detail: str) -> None:
    assert schema_check(label, state) == ContractCheck(label, ok, detail)


@pytest.mark.parametrize(
    ("other_drift", "expected_state"),
    [
        pytest.param(None, SchemaState.PARTIAL, id="indexes-only"),
        pytest.param("ALTER TABLE tokens ADD COLUMN unexpected TEXT", SchemaState.STALE, id="column"),
        pytest.param("DROP TABLE auth_events", SchemaState.PARTIAL, id="additive-table"),
        pytest.param("DROP TRIGGER trg_run_prompt_inputs_no_update", SchemaState.PARTIAL, id="required-trigger"),
        pytest.param("UPDATE elspeth_schema_identity SET schema_epoch = 1", SchemaState.STALE, id="identity"),
        pytest.param("PRAGMA user_version = 1", SchemaState.STALE, id="epoch"),
        pytest.param("CREATE INDEX ix_tokens_run_id ON rows (row_id)", SchemaState.PARTIAL, id="wrong-index-owner"),
        pytest.param("CREATE INDEX IX_TOKENS_RUN_ID ON rows (row_id)", SchemaState.PARTIAL, id="nocase-index-owner"),
        pytest.param("CREATE VIEW unexpected AS SELECT run_id FROM tokens", SchemaState.PARTIAL, id="view"),
    ],
)
def test_landscape_inspection_agrees_with_open_on_additive_index_guidance(
    tmp_path: Path, other_drift: str | None, expected_state: SchemaState
) -> None:
    path = tmp_path / "operator private target.db"
    url = f"sqlite:///{path}"
    with LandscapeDB.from_url(url) as opened, opened.engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_tokens_run_id")
        conn.exec_driver_sql("DROP INDEX ix_token_lineage_frames_group_kind")
        conn.exec_driver_sql("DROP INDEX ix_token_lineage_frames_group_member_token")
        if other_drift is not None:
            conn.exec_driver_sql(other_drift)

    state, check, tls_check, route = _inspect_database("landscape_schema", url, probe_landscape_schema, require_authenticated_tls=False)

    assert state is expected_state
    assert check.name == "landscape_schema"
    assert not check.ok
    assert tls_check is None
    assert path.name not in check.detail
    with pytest.raises(SchemaCompatibilityError) as raised:
        LandscapeDB.from_url(url)
    if other_drift is None:
        inspection_url = f"sqlite:///file:{quote(str(path.resolve()), safe='/:')}?mode=ro&uri=true"
        assert str(raised.value) == f"{check.detail}\n\nDatabase: {inspection_url}"
        statements = [line for line in str(raised.value).splitlines() if line.startswith("CREATE INDEX ") and line.endswith(";")]
        assert statements == [
            "CREATE INDEX ix_token_lineage_frames_group_kind ON token_lineage_frames (run_id, group_id, kind);",
            "CREATE INDEX ix_token_lineage_frames_group_member_token ON token_lineage_frames (run_id, group_id, member_key, token_id);",
            "CREATE INDEX ix_tokens_run_id ON tokens (run_id);",
        ]
        assert "See the 0.8.21 upgrade notes in CHANGELOG.md." in check.detail

        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for statement in statements:
                    conn.exec_driver_sql(statement)
        finally:
            engine.dispose()

        state, check, tls_check, route = _inspect_database("landscape_schema", url, probe_landscape_schema, require_authenticated_tls=False)
        assert state is SchemaState.CURRENT
        assert check == ContractCheck("landscape_schema", True, "current")
        assert tls_check is None and route is None
    else:
        assert check.detail == (
            f"{expected_state.value}; preserve the Landscape database; select an explicitly new compatible store, then rerun doctor"
        )
        assert "configure an explicitly new Landscape database" in str(raised.value)
        assert "CREATE INDEX" not in str(raised.value)


@pytest.mark.parametrize(
    ("label", "row", "ok"),
    [
        ("session_schema", (True, "TLSv1.3", 256), True),
        ("landscape_schema", (True, "TLSv1.2", 256), True),
        ("session_schema", (False, None, None), False),
        ("landscape_schema", None, False),
        ("session_schema", (True, "TLSv1.3", 64), False),
        ("landscape_schema", (True, "SSLv3", 256), False),
    ],
)
def test_postgres_tls_check_is_named_redacted_and_fail_closed(
    label: str,
    row: tuple[object, ...] | None,
    ok: bool,
) -> None:
    connection = MagicMock(spec_set=Connection)
    connection.execute.return_value.one_or_none.return_value = row

    check = postgres_tls_check(label, connection)

    expected_name = "session_tls" if label == "session_schema" else "landscape_tls"
    assert check.name == expected_name
    assert check.ok is ok
    assert "pg_stat_ssl" not in check.detail
    assert str(connection.execute.call_args.args[0]) == (
        "SELECT ssl, version, bits FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid()"
    )


def _engine_with_connection() -> tuple[MagicMock, MagicMock]:
    engine = MagicMock(spec_set=["connect", "dialect", "dispose"], dialect=SimpleNamespace(name="postgresql"))
    connection = MagicMock(spec_set=Connection)
    connection.__enter__.return_value = connection
    connection.__exit__.return_value = False
    connection.exec_driver_sql.return_value.one.return_value = _LOCAL_SETTINGS
    engine.connect.return_value = connection
    return engine, connection


@pytest.mark.parametrize("label", ["session_schema", "landscape_schema"])
@pytest.mark.parametrize("require_authenticated_tls", [False, True])
def test_inspect_database_forwards_pool_and_timeout_and_uses_one_connection(
    label: str,
    require_authenticated_tls: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    engine, connection = _engine_with_connection()
    session_factory = create_autospec(create_session_engine, return_value=engine)
    landscape_factory = create_autospec(create_engine, return_value=engine)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)
    monkeypatch.setattr(doctor, "create_engine", landscape_factory)
    if require_authenticated_tls:
        connection.execute.return_value.one_or_none.return_value = (True, "TLSv1.3", 256)
    probe = create_autospec(probe_session_schema, return_value=SchemaState.CURRENT)
    manager = Mock(spec_set=["execute", "probe"])
    manager.attach_mock(connection.execute, "execute")
    manager.attach_mock(probe, "probe")
    raw_url = "postgresql+psycopg://user:password@host/database"

    state, check, tls_check, route = _inspect_database(label, raw_url, probe, require_authenticated_tls=require_authenticated_tls)

    assert state is SchemaState.CURRENT
    assert check == ContractCheck(label, True, "current")
    assert route == (_ROUTE_OK if label == "landscape_schema" else None)
    expected_kwargs = {
        "connect_args": {"connect_timeout": 10},
        "pool_size": 5,
        "max_overflow": 5,
        "pool_pre_ping": True,
    }
    expected_factory = session_factory if label == "session_schema" else landscape_factory
    expected_url = raw_url if label == "session_schema" else parse_database_url(raw_url)
    expected_factory.assert_called_once_with(expected_url, **expected_kwargs)
    (landscape_factory if label == "session_schema" else session_factory).assert_not_called()
    probe.assert_called_once_with(connection)
    engine.dispose.assert_called_once_with()
    expected_tls_name = "session_tls" if label == "session_schema" else "landscape_tls"
    if require_authenticated_tls:
        assert tls_check == ContractCheck(
            expected_tls_name,
            True,
            "authenticated PostgreSQL TLS is active (TLSv1.3, 256 bits)",
        )
        assert str(connection.execute.call_args.args[0]) == (
            "SELECT ssl, version, bits FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid()"
        )
        # TLS is queried on the same connection, before the schema probe.
        assert [entry[0] for entry in manager.mock_calls if entry[0] in ("execute", "probe")] == [
            "execute",
            "probe",
        ]
    else:
        assert tls_check is None
        assert str(connection.execute.call_args.args[0]) == "SELECT 1"


@pytest.mark.parametrize("failure_site", ["connect", "probe"])
@pytest.mark.parametrize("require_authenticated_tls", [False, True])
def test_inspect_database_disposes_after_connection_and_probe_failures(
    failure_site: str,
    require_authenticated_tls: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    engine, connection = _engine_with_connection()
    connection.execute.return_value.one_or_none.return_value = (True, "TLSv1.3", 256)
    if failure_site == "connect":
        engine.connect.return_value.__enter__.side_effect = RuntimeError(
            "postgresql://user:secret@private/db"  # secret-scan: allow-this-line
        )
    probe = create_autospec(
        probe_session_schema,
        side_effect=(
            RuntimeError("postgresql://user:secret@private/db")  # secret-scan: allow-this-line
            if failure_site == "probe"
            else None
        ),
        return_value=SchemaState.CURRENT,
    )
    session_factory = create_autospec(create_session_engine, return_value=engine)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)

    state, check, tls_check, route = _inspect_database(
        "session_schema",
        "postgresql+psycopg://user:password@host/database",
        probe,
        require_authenticated_tls=require_authenticated_tls,
    )

    assert state is None
    assert check.ok is False
    assert "secret" not in check.detail
    assert "private" not in check.detail
    assert route is None
    engine.dispose.assert_called_once_with()

    if not require_authenticated_tls:
        assert tls_check is None
        if failure_site == "probe":
            assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    elif failure_site == "probe":
        # The probe failed after TLS was already proven; that evidence is retained.
        assert tls_check == ContractCheck(
            "session_tls",
            True,
            "authenticated PostgreSQL TLS is active (TLSv1.3, 256 bits)",
        )
        assert str(connection.execute.call_args.args[0]) == (
            "SELECT ssl, version, bits FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid()"
        )
    else:
        # The connection never opened, so no TLS evidence was ever collected.
        assert tls_check == ContractCheck(
            "session_tls",
            False,
            "authenticated PostgreSQL TLS is not active",
        )
        connection.execute.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        SessionSchemaError("secret compatibility cause"),
        SchemaCompatibilityError("secret compatibility cause"),
    ],
)
def test_inspect_database_stale_schema_after_proven_tls_does_not_read_as_transport_failure(
    error: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale-schema failure discovered after TLS was proven must retain that
    TLS evidence rather than read as a transport failure (doctor JSON is
    release-admission evidence)."""
    import elspeth.web.doctor as doctor

    engine, connection = _engine_with_connection()
    connection.execute.return_value.one_or_none.return_value = (True, "TLSv1.3", 256)
    probe = create_autospec(probe_session_schema, side_effect=error)
    session_factory = create_autospec(create_session_engine, return_value=engine)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)

    state, check, tls_check, route = _inspect_database(
        "session_schema",
        "postgresql+psycopg://user:password@host/database",
        probe,
        require_authenticated_tls=True,
    )

    assert state is SchemaState.STALE
    assert check == ContractCheck(
        "session_schema",
        False,
        "stale; preserve the session database; select an explicitly new compatible store, then rerun doctor",
    )
    assert tls_check == ContractCheck(
        "session_tls",
        True,
        "authenticated PostgreSQL TLS is active (TLSv1.3, 256 bits)",
    )
    assert route is None
    engine.dispose.assert_called_once_with()


@pytest.mark.parametrize("failure", ["stale", "probe", "dispose"])
def test_landscape_inspection_keeps_the_commit_route_after_a_later_failure(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _connection = _engine_with_connection()
    errors: dict[str, Exception] = {"stale": SchemaCompatibilityError("old"), "probe": RuntimeError("lost")}
    probe = create_autospec(
        probe_landscape_schema, side_effect=errors[failure] if failure in errors else None, return_value=SchemaState.CURRENT
    )
    if failure == "dispose":
        engine.dispose.side_effect = RuntimeError("lost")
    monkeypatch.setattr(doctor, "create_engine", create_autospec(create_engine, return_value=engine))

    inspection = _inspect_database(
        "landscape_schema", "postgresql+psycopg://user:password@host/database", probe, require_authenticated_tls=False
    )

    assert inspection.schema.ok is False
    assert inspection.commit_route == _ROUTE_OK


def test_an_unreadable_commit_profile_is_not_a_schema_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, connection = _engine_with_connection()
    connection.exec_driver_sql.side_effect = OperationalError("private statement", None, RuntimeError("private server text"))
    probe = create_autospec(probe_landscape_schema, return_value=SchemaState.CURRENT)
    monkeypatch.setattr(doctor, "create_engine", create_autospec(create_engine, return_value=engine))

    inspection = _inspect_database(
        "landscape_schema", "postgresql+psycopg://user:password@host/database", probe, require_authenticated_tls=False
    )

    assert inspection.commit_route == ContractCheck("landscape_commit_route", False, "commit settings could not be read (OperationalError)")
    assert inspection.schema.ok is True
    connection.rollback.assert_called_once_with()


def test_landscape_commit_route_check_uses_the_rule_of_a_run_start() -> None:
    _engine, connection = _engine_with_connection()
    assert landscape_commit_route_check(connection) == _ROUTE_OK
    connection.exec_driver_sql.assert_called_once_with(POSTGRES_DURABILITY_SQL)

    connection.exec_driver_sql.return_value.one.return_value = ("on", "off", "on", "private_standby", False, True)
    accepted = landscape_commit_route_check(connection)
    assert accepted.ok is True
    assert accepted.detail.startswith("Aurora PostgreSQL storage commits. Observed: service=aurora-postgresql, ")

    connection.exec_driver_sql.return_value.one.return_value = ("on", "off", "private_level", "private_standby", False, False)
    refused = landscape_commit_route_check(connection)
    assert refused.name == "landscape_commit_route"
    assert refused.ok is False
    assert "full_page_writes=off (required: on)" in refused.detail
    assert "private" not in accepted.detail + refused.detail


@pytest.mark.parametrize("target", ["aws-ecs", "kubernetes"])
@pytest.mark.parametrize("route", [ContractCheck("landscape_commit_route", False, "refused"), None])
def test_refused_or_missing_commit_route_fails_doctor_and_blocks_initialization(
    target: str, route: ContractCheck | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.MISSING, SchemaState.MISSING, events, commit_route=route)
    monkeypatch.setattr(
        doctor, "_initialize_database", create_autospec(_initialize_database, side_effect=AssertionError("must not initialize"))
    )
    if target == "aws-ecs":
        checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))
    else:
        monkeypatch.setattr(doctor, "plugin_and_dependency_checks", lambda **_kwargs: [])
        settings = _settings(tmp_path, deployment_target=target, deployment_state_mode="external-postgresql")
        checks = _by_name(collect_deployment_checks(settings, init_schema=True))

    assert checks["landscape_commit_route"] == (
        route
        if route is not None
        else ContractCheck(
            "landscape_commit_route",
            False,
            "commit settings were not checked because the Landscape database inspection failed first",
        )
    )
    assert "complete preflight failed" in checks["landscape_schema"].detail


def test_initialize_database_runs_initializer_then_final_probe_on_new_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    engine, connection = _engine_with_connection()
    session_factory = create_autospec(create_session_engine, return_value=engine)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)
    initializer = create_autospec(init_session_schema)
    probe = create_autospec(probe_session_schema, return_value=SchemaState.CURRENT)

    check = _initialize_database(
        "session_schema",
        "postgresql+psycopg://user:password@host/database",
        probe,
        initializer,
    )

    assert check == ContractCheck(
        "session_schema",
        True,
        "current; initialization completed or was already completed",
    )
    initializer.assert_called_once_with(engine)
    probe.assert_called_once_with(connection)
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    engine.dispose.assert_called_once_with()


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            SchemaInitBusyError("secret busy cause"),
            "another schema initialization is in progress; wait for it to finish and rerun",
        ),
        (
            SchemaLockCleanupError("secret cleanup cause"),
            "initialization may have completed but lock cleanup was not verified; investigate the database connection and rerun",
        ),
        (
            SessionSchemaError("secret compatibility cause"),
            "stale; preserve the session database; select an explicitly new compatible store, then rerun doctor",
        ),
        (
            SchemaCompatibilityError("secret compatibility cause"),
            "stale; preserve the session database; select an explicitly new compatible store, then rerun doctor",
        ),
        (RuntimeError("secret operational cause"), "session schema initialization failed (RuntimeError)"),
    ],
)
def test_initialize_database_catches_named_failures_redacts_and_disposes(
    error: Exception,
    detail: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    engine, _connection = _engine_with_connection()
    session_factory = create_autospec(create_session_engine, return_value=engine)
    probe = create_autospec(probe_session_schema, return_value=SchemaState.CURRENT)
    initializer = create_autospec(init_session_schema, side_effect=error)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)

    check = _initialize_database(
        "session_schema",
        "postgresql+psycopg://user:password@host/database",
        probe,
        initializer,
    )

    assert check == ContractCheck("session_schema", False, detail)
    assert "secret" not in check.detail
    engine.dispose.assert_called_once_with()


def test_initialize_database_disposes_when_final_probe_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    engine, _connection = _engine_with_connection()
    session_factory = create_autospec(create_session_engine, return_value=engine)
    probe = create_autospec(
        probe_session_schema,
        side_effect=RuntimeError("private URL and credentials"),
    )
    initializer = create_autospec(init_session_schema)
    monkeypatch.setattr(doctor, "create_session_engine", session_factory)

    check = _initialize_database(
        "session_schema",
        "postgresql+psycopg://user:password@host/database",
        probe,
        initializer,
    )

    assert check == ContractCheck("session_schema", False, "session schema initialization failed (RuntimeError)")
    engine.dispose.assert_called_once_with()


def _patch_database_states(
    monkeypatch: pytest.MonkeyPatch,
    session: SchemaState | None,
    landscape: SchemaState | None,
    events: list[str],
    commit_route: ContractCheck | None = _ROUTE_OK,
) -> None:
    import elspeth.web.doctor as doctor

    def inspect(label: str, _url: str, _probe: object, *, require_authenticated_tls: bool) -> doctor._Inspection:
        events.append(f"inspect:{label}")
        state = session if label == "session_schema" else landscape
        tls_check = (
            ContractCheck(
                "session_tls" if label == "session_schema" else "landscape_tls",
                True,
                "authenticated PostgreSQL TLS is active (TLSv1.3, 256 bits)",
            )
            if require_authenticated_tls
            else None
        )
        if state is None:
            return doctor._Inspection(None, ContractCheck(label, False, f"{label} connection failed (RuntimeError)"), tls_check)
        return doctor._Inspection(state, schema_check(label, state), tls_check, commit_route if label == "landscape_schema" else None)

    monkeypatch.setattr(doctor, "_inspect_database", inspect)


def test_init_mode_inspects_both_before_initializing_both_repairable_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.MISSING, SchemaState.MISSING, events)

    def initialize(label: str, _url: str, _probe: object, _init: object) -> ContractCheck:
        events.append(f"init:{label}")
        return ContractCheck(label, True, "current; initialization completed or was already completed")

    monkeypatch.setattr(doctor, "_initialize_database", initialize)

    checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))

    assert checks["session_schema"].ok is True
    assert checks["landscape_schema"].ok is True
    assert events == [
        "inspect:session_schema",
        "inspect:landscape_schema",
        "init:session_schema",
        "init:landscape_schema",
    ]


@pytest.mark.parametrize(
    ("session", "landscape"),
    [
        (SchemaState.MISSING, SchemaState.STALE),
        (SchemaState.MISSING, SchemaState.PARTIAL),
        (SchemaState.MISSING, None),
    ],
)
def test_stale_or_connection_failure_on_one_target_initializes_neither(
    session: SchemaState,
    landscape: SchemaState | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, session, landscape, events)
    initializer = create_autospec(_initialize_database, side_effect=AssertionError("must not initialize"))
    monkeypatch.setattr(doctor, "_initialize_database", initializer)

    checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))

    assert checks["session_schema"].ok is False
    assert "complete preflight failed" in checks["session_schema"].detail
    initializer.assert_not_called()
    assert events == ["inspect:session_schema", "inspect:landscape_schema"]


@pytest.mark.parametrize("failed_kind", ["filesystem", "dependency", "plugin"])
def test_any_auxiliary_preflight_failure_blocks_all_initializers(
    failed_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.MISSING, SchemaState.MISSING, events)
    if failed_kind == "filesystem":
        monkeypatch.setattr(
            doctor,
            "probe_directory_writable",
            lambda label, _path: ContractCheck(f"{label}_writable", label != "data_dir", "static result"),
        )
    else:
        failed_name = "boto3_dependency" if failed_kind == "dependency" else "aws_s3_plugin"
        monkeypatch.setattr(
            doctor,
            "plugin_and_dependency_checks",
            lambda *, settings=None: [
                ContractCheck(name, name != failed_name, "static result")
                for name in (
                    "aws_s3_plugin",
                    "bedrock_provider",
                    "aws_operator_telemetry",
                    "bedrock_guardrail_plugins",
                    "aws_textract_plugin",
                    "psycopg_dependency",
                    "psycopg2_dependency",
                    "boto3_dependency",
                    "ijson_dependency",
                    "jinja2_dependency",
                )
            ],
        )
    initializer = create_autospec(_initialize_database, side_effect=AssertionError("must not initialize"))
    monkeypatch.setattr(doctor, "_initialize_database", initializer)

    checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))

    assert checks["session_schema"].ok is False
    assert checks["landscape_schema"].ok is False
    initializer.assert_not_called()


def test_one_current_target_initializes_only_other_repairable_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.CURRENT, SchemaState.MISSING, events)

    def initialize(label: str, _url: str, _probe: object, _init: object) -> ContractCheck:
        events.append(f"init:{label}")
        return ContractCheck(label, True, "current; initialization completed or was already completed")

    monkeypatch.setattr(doctor, "_initialize_database", initialize)

    checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))

    assert checks["session_schema"] == ContractCheck("session_schema", True, "current")
    assert checks["landscape_schema"].ok is True
    assert events[-1] == "init:landscape_schema"
    assert "init:session_schema" not in events


def test_first_init_success_and_second_failure_are_reported_truthfully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.web.doctor as doctor

    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.MISSING, SchemaState.MISSING, events)

    def initialize(label: str, _url: str, _probe: object, _init: object) -> ContractCheck:
        events.append(f"init:{label}")
        if label == "landscape_schema":
            return ContractCheck(label, False, "Landscape schema initialization failed (RuntimeError)")
        return ContractCheck(label, True, "current; initialization completed or was already completed")

    monkeypatch.setattr(doctor, "_initialize_database", initialize)

    checks = _by_name(collect_checks(_settings(tmp_path), init_schema=True))

    assert checks["session_schema"].ok is True
    assert checks["landscape_schema"].ok is False
    assert events[-2:] == ["init:session_schema", "init:landscape_schema"]


def test_task2_order_remains_exact_and_unique_after_database_inspection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    _patch_auxiliary_checks_green(monkeypatch)
    _patch_database_states(monkeypatch, SchemaState.CURRENT, SchemaState.CURRENT, events)

    names = [check.name for check in collect_checks(_settings(tmp_path))]

    assert names == [
        "deployment_target",
        "deployment_state_mode",
        "session_db_url",
        "landscape_url",
        "separate_db_targets",
        "data_dir",
        "payload_store_path",
        "host",
        "secret_key",
        "shareable_link_signing_key",
        "operator_telemetry",
        "operator_telemetry_environment",
        "operator_telemetry_release",
        "operator_telemetry_ecs_cluster",
        "operator_telemetry_ecs_service",
        "operator_telemetry_task_definition_family",
        "operator_telemetry_task_definition_revision",
        "data_dir_writable",
        "payload_store_writable",
        "blob_writable",
        "aws_s3_plugin",
        "bedrock_provider",
        "aws_operator_telemetry",
        "bedrock_guardrail_plugins",
        "aws_textract_plugin",
        "psycopg_dependency",
        "psycopg2_dependency",
        "boto3_dependency",
        "ijson_dependency",
        "jinja2_dependency",
        "rds_trust_root",
        "session_tls",
        "landscape_tls",
        "landscape_commit_route",
        "session_schema",
        "landscape_schema",
    ]
    assert len(names) == len(set(names))
