"""Safe, redacted deployment preflight checks.

The default doctor path creates no persistent application state.  Its only
filesystem write is an unlinked temporary probe operated through one file
descriptor.  Database inspection and optional initialization are added by the
second Plan 03 task.
"""

from __future__ import annotations

import importlib
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, cast, get_args, get_origin

from pydantic import BaseModel, ValidationError
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.database_url import InvalidDatabaseURL, parse_database_url
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.landscape.database import SchemaCompatibilityError, additive_index_upgrade_guidance
from elspeth.core.payload_ledger.durability import PayloadDurabilityError, postgres_commit_profile
from elspeth.core.sqlite import install_sqlite_full_sync
from elspeth.web import aws_rds_trust
from elspeth.web.config import WebSettings
from elspeth.web.deployment_contract import (
    DEPLOYMENT_TARGET_AWS_ECS,
    ContractCheck,
    validate_aws_ecs_settings,
    validate_external_postgresql_settings,
)
from elspeth.web.paths import managed_blob_directory
from elspeth.web.schema_probe import (
    DatabaseTargetConflictError,
    SchemaInitBusyError,
    SchemaLockCleanupError,
    SchemaState,
    init_landscape_schema,
    init_session_schema,
    postgres_engine_kwargs,
    probe_landscape_schema,
    probe_session_schema,
    require_distinct_postgres_targets,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import SessionSchemaError

_PROBE_SENTINEL = b"elspeth-doctor-probe"


def sanitize_error(context: str, exc: BaseException) -> str:
    """Include only declared settings fields, sequence indices and database URL categories."""
    if isinstance(exc, InvalidDatabaseURL):
        return f"{context} (InvalidDatabaseURL: {exc.reason.value})"
    if isinstance(exc, ValidationError):
        locations = []
        for issue in exc.errors(include_input=False, include_url=False):
            # Mapping keys and unknown fields in loc can be supplied by the operator.
            annotation: object = WebSettings
            path = []
            for part in issue["loc"]:
                if isinstance(part, int) and get_origin(annotation) in (tuple, list):
                    annotation = get_args(annotation)[0]
                elif isinstance(annotation, type) and issubclass(annotation, BaseModel) and part in annotation.model_fields:
                    annotation = annotation.model_fields[part].annotation
                else:
                    break
                path.append(str(part))
            locations.append(".".join(path) or "settings")
            if "ctx" in issue and "error" in issue["ctx"]:
                error = issue["ctx"]["error"]
                if isinstance(error, InvalidDatabaseURL):
                    locations.append(error.reason.value)
        return f"{context} (ValidationError: {', '.join(locations)})"
    return f"{context} ({type(exc).__name__})"


def probe_directory_writable(label: str, path: Path | None) -> ContractCheck:
    """Prove an existing private directory is safe and writable."""
    name = f"{label}_writable"
    if path is None:
        return ContractCheck(name, False, f"{label} directory is required and must already exist")
    try:
        path_stat = path.lstat()
        if stat.S_ISLNK(path_stat.st_mode):
            return ContractCheck(name, False, f"{label} directory must not be a symlink")
        if not stat.S_ISDIR(path_stat.st_mode):
            return ContractCheck(name, False, f"{label} directory is required and must already exist")
        if path_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            return ContractCheck(name, False, f"{label} group/world-writable directory is not allowed")
        directory = path.resolve(strict=True)
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error(f"{label} directory validation failed", exc))

    fd: int | None = None
    probe_name: str | None = None
    unlinked = False
    probe_error: Exception | None = None
    cleanup_error: Exception | None = None
    try:
        fd, probe_name = tempfile.mkstemp(prefix=".doctor-probe-", dir=directory)
        os.unlink(probe_name)
        unlinked = True
        with os.fdopen(fd, "w+b") as probe:
            fd = None  # ownership transferred to ``probe``
            probe.write(_PROBE_SENTINEL)
            probe.flush()
            os.fsync(probe.fileno())
            probe.seek(0)
            if probe.read() != _PROBE_SENTINEL:
                raise OSError("doctor probe readback did not match")
    except Exception as exc:
        probe_error = exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception as exc:
                cleanup_error = exc
        if probe_name is not None and not unlinked:
            try:
                Path(probe_name).unlink(missing_ok=True)
            except Exception as exc:
                cleanup_error = cleanup_error or exc

    if cleanup_error is not None:
        return ContractCheck(name, False, sanitize_error(f"{label} directory probe cleanup failed", cleanup_error))
    if probe_error is not None:
        return ContractCheck(name, False, sanitize_error(f"{label} directory probe failed", probe_error))
    return ContractCheck(name, True, f"{label} directory is writable")


def _probe_payload_store(path: Path | None) -> ContractCheck:
    """Apply the shared private-directory contract to the payload store."""
    return probe_directory_writable("payload_store", path)


def _aws_s3_plugin_check() -> ContractCheck:
    name = "aws_s3_plugin"
    try:
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        manager = get_shared_plugin_manager()
        sources = {plugin.name for plugin in manager.get_sources()}
        sinks = {plugin.name for plugin in manager.get_sinks()}
        ok = "aws_s3" in sources and "aws_s3" in sinks
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error("AWS S3 plugin discovery failed", exc))
    return ContractCheck(
        name,
        ok,
        "aws_s3 source and sink are registered" if ok else "aws_s3 source and sink must both be registered",
    )


def _aws_textract_plugin_check() -> ContractCheck:
    name = "aws_textract_plugin"
    try:
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        transforms = {plugin.name for plugin in get_shared_plugin_manager().get_transforms()}
        ok = "aws_textract_document_analysis" in transforms
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error("AWS Textract transform discovery failed", exc))
    return ContractCheck(
        name,
        ok,
        "aws_textract_document_analysis transform is registered" if ok else "aws_textract_document_analysis transform must be registered",
    )


def _bedrock_provider_check() -> ContractCheck:
    name = "bedrock_provider"
    try:
        provider_module = importlib.import_module("elspeth.plugins.transforms.llm.transform")
        providers = provider_module._PROVIDERS  # deliberate narrow private-registry read
        ok = "bedrock" in providers
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error("Bedrock provider discovery failed", exc))
    return ContractCheck(name, ok, "bedrock provider is registered" if ok else "bedrock provider must be registered")


def _aws_operator_telemetry_check(settings: WebSettings | None) -> ContractCheck:
    name = "aws_operator_telemetry"
    if settings is None:
        return ContractCheck(name, False, "AWS operator telemetry settings are required for policy validation")
    try:
        from elspeth.web.operator_telemetry import build_aws_operator_pipeline_telemetry

        effective = build_aws_operator_pipeline_telemetry(settings)
        exporters = effective.exporters
        expected_options: dict[str, object] = {
            "endpoint": "http://127.0.0.1:4317",
            "headers": {},
            "service_name": settings.operator_telemetry_service_name,
            "service_version": settings.operator_telemetry_release,
            "deployment_environment": settings.operator_telemetry_environment,
            "cloud_provider": "aws",
            "aws_ecs_cluster_name": settings.operator_telemetry_ecs_cluster,
            "aws_ecs_service_name": settings.operator_telemetry_ecs_service,
            "aws_ecs_task_family": settings.operator_telemetry_task_definition_family,
            "aws_ecs_task_revision": settings.operator_telemetry_task_definition_revision,
            "batch_size": 100,
        }
        identity_values = (
            settings.operator_telemetry_service_name,
            settings.operator_telemetry_environment,
            settings.operator_telemetry_release,
            settings.operator_telemetry_ecs_cluster,
            settings.operator_telemetry_ecs_service,
            settings.operator_telemetry_task_definition_family,
            settings.operator_telemetry_task_definition_revision,
        )
        ok = (
            settings.deployment_target == "aws-ecs"
            and settings.operator_telemetry == "aws-otlp"
            # ``WebSettings`` types every identity field ``str | None``; the
            # doctor re-checks the length policy so this report stands alone.
            and all(value is not None and 0 < len(value) <= 128 for value in identity_values)
            and effective.enabled is True
            and effective.granularity in ("lifecycle", "rows")
            and effective.granularity == settings.operator_pipeline_telemetry_granularity
            and effective.backpressure_mode == "drop"
            and effective.fail_on_total_exporter_failure is False
            and len(exporters) == 1
            and exporters[0].name == "otlp"
            and exporters[0].options == expected_options
        )
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error("AWS operator telemetry policy discovery failed", exc))
    return ContractCheck(
        name,
        ok,
        "AWS task-local OTLP operator policy is registered" if ok else "AWS task-local OTLP operator policy must be registered",
    )


def _bedrock_guardrail_plugins_check() -> ContractCheck:
    name = "bedrock_guardrail_plugins"
    try:
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        transforms = {plugin.name: plugin for plugin in get_shared_plugin_manager().get_transforms()}
        prompt = transforms["aws_bedrock_prompt_shield"]
        content = transforms["aws_bedrock_content_safety"]

        prompt_declarations = cast(Any, prompt).policy_capabilities
        content_declarations = cast(Any, content).policy_capabilities
        prompt_ok = any(
            declaration.capability is PluginCapability.PROMPT_SHIELD
            and declaration.control_role is ControlRole.INPUT
            and declaration.blocks_positive_detection is True
            for declaration in prompt_declarations
        )
        content_ok = any(
            declaration.capability is PluginCapability.CONTENT_SAFETY
            and declaration.control_role is ControlRole.OUTPUT
            and declaration.blocks_positive_detection is True
            for declaration in content_declarations
        )
        ok = prompt_ok and content_ok
    except Exception as exc:
        return ContractCheck(name, False, sanitize_error("Bedrock Guardrail plugin discovery failed", exc))
    return ContractCheck(
        name,
        ok,
        "Bedrock Guardrail plugins and typed capabilities are registered"
        if ok
        else "Bedrock Guardrail plugins require provider-neutral typed capabilities",
    )


def _dependency_check(module_name: str, check_name: str) -> ContractCheck:
    try:
        importlib.import_module(module_name)
    except Exception as exc:
        return ContractCheck(check_name, False, sanitize_error(f"{module_name} dependency import failed", exc))
    return ContractCheck(check_name, True, f"{module_name} dependency is importable")


def _aws_rds_trust_root_check() -> ContractCheck:
    try:
        report = aws_rds_trust.verify_aws_rds_trust_bundle()
    except aws_rds_trust.AwsRdsTrustBundleError as exc:
        actual = f", actual_sha256={exc.actual_sha256}" if exc.actual_sha256 is not None else ""
        return ContractCheck(
            "rds_trust_root",
            False,
            "immutable RDS trust root verification failed "
            f"({exc.code}, path={aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_PATH}, "
            f"expected_sha256={aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_SHA256}"
            f"{actual})",
        )
    return ContractCheck(
        "rds_trust_root",
        True,
        f"immutable RDS trust root verified (path={report.path}, sha256={report.actual_sha256}, certificates={report.certificate_count})",
    )


def plugin_and_dependency_checks(
    *,
    settings: WebSettings | None = None,
    include_aws_checks: bool = True,
) -> list[ContractCheck]:
    """Return isolated capability checks in stable report order."""
    shared_checks = [
        _dependency_check("psycopg", "psycopg_dependency"),
        _dependency_check("psycopg2", "psycopg2_dependency"),
        _dependency_check("jinja2", "jinja2_dependency"),
    ]
    if not include_aws_checks:
        return shared_checks
    return [
        _aws_s3_plugin_check(),
        _bedrock_provider_check(),
        _aws_operator_telemetry_check(settings),
        _bedrock_guardrail_plugins_check(),
        _aws_textract_plugin_check(),
        *shared_checks[:2],
        _dependency_check("boto3", "boto3_dependency"),
        _dependency_check("ijson", "ijson_dependency"),
        shared_checks[-1],
    ]


def database_target_check(session_url: str | None, landscape_url: str | None) -> ContractCheck:
    """Prove the two PostgreSQL URLs resolve to distinct logical targets."""
    try:
        require_distinct_postgres_targets(session_url, landscape_url)  # type: ignore[arg-type]
    except DatabaseTargetConflictError as exc:
        detail = "session and Landscape PostgreSQL targets must be provably distinct"
        if exc.reason is not None:
            detail += f" ({exc.reason.value})"
        return ContractCheck("separate_db_targets", False, detail)
    return ContractCheck("separate_db_targets", True, "session and Landscape targets are provably distinct")


def schema_check(label: str, state: SchemaState) -> ContractCheck:
    """Render one schema state using static, redacted guidance."""
    if state is SchemaState.CURRENT:
        return ContractCheck(label, True, "current")
    if state is SchemaState.MISSING:
        return ContractCheck(label, False, "missing; rerun with --init-schema")
    if state is SchemaState.PARTIAL and label == "landscape_schema":
        return ContractCheck(
            label, False, "partial; preserve the Landscape database; select an explicitly new compatible store, then rerun doctor"
        )
    database = "session" if label == "session_schema" else "Landscape"
    return ContractCheck(
        label, False, f"stale; preserve the {database} database; select an explicitly new compatible store, then rerun doctor"
    )


def _human_schema_label(label: str) -> str:
    return "session schema" if label == "session_schema" else "Landscape schema"


def _build_engine(label: str, raw_url: str) -> Engine:
    parsed = parse_database_url(raw_url)
    kwargs: dict[str, Any] = dict(postgres_engine_kwargs(parsed))
    if parsed.drivername.split("+", 1)[0] == "postgresql":
        kwargs["connect_args"] = {"connect_timeout": 10}
    if label == "session_schema":
        return create_session_engine(raw_url, **kwargs)
    if label == "landscape_schema":
        engine = create_engine(parsed, **kwargs)
        install_sqlite_full_sync(engine)
        return engine
    raise ValueError("unknown doctor schema label")


@observation_boundary(
    tier=3,
    source="live PostgreSQL server's pg_stat_ssl row for the doctor's own backend connection",
    source_param="connection",
    suppresses=("R5",),
    invariant="returns a failed ContractCheck when TLS evidence is absent, malformed, or below policy; never raises on row content",
)
def postgres_tls_check(label: str, connection: Connection) -> ContractCheck:
    """Prove the live PostgreSQL backend connection is authenticated over TLS."""
    name = "session_tls" if label == "session_schema" else "landscape_tls"
    row = connection.execute(text("SELECT ssl, version, bits FROM pg_catalog.pg_stat_ssl WHERE pid = pg_backend_pid()")).one_or_none()
    if row is None:
        return ContractCheck(name, False, "authenticated PostgreSQL TLS is not active")
    version, bits = row[1], row[2]
    ok = row[0] is True and isinstance(version, str) and version.startswith("TLSv") and isinstance(bits, int) and bits >= 128
    if not ok:
        return ContractCheck(name, False, "authenticated PostgreSQL TLS is not active")
    return ContractCheck(
        name,
        True,
        f"authenticated PostgreSQL TLS is active ({version}, {bits} bits)",
    )


def landscape_commit_route_check(connection: Connection) -> ContractCheck:
    """Report the commit settings a run start will meet, by the run's own rule."""
    try:
        return ContractCheck("landscape_commit_route", True, postgres_commit_profile(connection))
    except PayloadDurabilityError as exc:
        # The refusal prints only known setting words, never server text.
        return ContractCheck("landscape_commit_route", False, str(exc))
    except SQLAlchemyError as exc:
        # The settings are unread, but the schema is not at fault. End the
        # failed transaction so that the schema gets a result of its own.
        connection.rollback()
        return ContractCheck("landscape_commit_route", False, sanitize_error("commit settings could not be read", exc))


class _Inspection(NamedTuple):
    """One database's evidence. A check that was not reached is None."""

    state: SchemaState | None
    schema: ContractCheck
    tls: ContractCheck | None = None
    commit_route: ContractCheck | None = None


def _inspect_via_engine(
    label: str,
    engine: Engine,
    probe_fn: Callable[[Engine | Connection], SchemaState],
    *,
    require_authenticated_tls: bool,
) -> _Inspection:
    """Connect and probe one schema; every outcome is an explicit return."""
    tls_result: ContractCheck | None = None
    route_result: ContractCheck | None = None
    try:
        with engine.connect() as connection:
            if require_authenticated_tls:
                tls_result = postgres_tls_check(label, connection)
                if not tls_result.ok:
                    return _Inspection(
                        None,
                        ContractCheck(
                            label,
                            False,
                            f"{_human_schema_label(label)} inspection was blocked because authenticated PostgreSQL TLS was not active",
                        ),
                        tls_result,
                    )
            else:
                connection.execute(text("SELECT 1"))
            if label == "landscape_schema" and engine.dialect.name == "postgresql":
                route_result = landscape_commit_route_check(connection)
            state = probe_fn(connection)
            if label == "landscape_schema" and state is SchemaState.PARTIAL:
                guidance = additive_index_upgrade_guidance(connection)
                if guidance is not None:
                    return _Inspection(state, ContractCheck(label, False, guidance), tls_result, route_result)
            return _Inspection(state, schema_check(label, state), tls_result, route_result)
    except (SessionSchemaError, SchemaCompatibilityError):
        return _Inspection(SchemaState.STALE, schema_check(label, SchemaState.STALE), tls_result, route_result)
    except Exception as exc:
        if require_authenticated_tls and tls_result is None:
            # The exception precedes TLS capture (a connection-establishment
            # failure); no TLS evidence was ever collected, so report a
            # static failed check rather than silently omitting it.
            tls_result = ContractCheck(
                "session_tls" if label == "session_schema" else "landscape_tls",
                False,
                "authenticated PostgreSQL TLS is not active",
            )
        return _Inspection(
            None,
            ContractCheck(label, False, sanitize_error(f"{_human_schema_label(label)} inspection failed", exc)),
            tls_result,
            route_result,
        )


def _inspect_database(
    label: str,
    raw_url: str,
    probe_fn: Callable[[Engine | Connection], SchemaState],
    *,
    require_authenticated_tls: bool,
) -> _Inspection:
    """Inspect connectivity, TLS transport, and schema state through one one-shot engine."""
    try:
        engine = _build_engine(label, raw_url)
    except Exception as exc:
        # No engine was ever constructed, so no connection or TLS evidence
        # exists; report static failed checks.
        tls_result = (
            ContractCheck(
                "session_tls" if label == "session_schema" else "landscape_tls",
                False,
                "authenticated PostgreSQL TLS is not active",
            )
            if require_authenticated_tls
            else None
        )
        return _Inspection(
            None,
            ContractCheck(label, False, sanitize_error(f"{_human_schema_label(label)} inspection failed", exc)),
            tls_result,
        )
    result: _Inspection | None = None
    try:
        result = _inspect_via_engine(label, engine, probe_fn, require_authenticated_tls=require_authenticated_tls)
    finally:
        try:
            engine.dispose()
        except Exception as exc:
            # Engine disposal failure downgrades the inspection result while
            # preserving whatever TLS and commit evidence was already collected.
            result = _Inspection(
                None,
                ContractCheck(
                    label,
                    False,
                    sanitize_error(f"{_human_schema_label(label)} engine disposal failed", exc),
                ),
                result.tls if result is not None else None,
                result.commit_route if result is not None else None,
            )
    assert result is not None  # a BaseException would have propagated out of the finally
    return result


def _initialize_via_engine(
    label: str,
    engine: Engine,
    probe_fn: Callable[[Engine | Connection], SchemaState],
    init_fn: Callable[[Engine], None],
) -> ContractCheck:
    """Initialize one schema and verify it; every outcome is an explicit return."""
    try:
        init_fn(engine)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            final_state = probe_fn(connection)
        if final_state is SchemaState.CURRENT:
            return ContractCheck(
                label,
                True,
                "current; initialization completed or was already completed",
            )
        return ContractCheck(
            label,
            False,
            f"{_human_schema_label(label)} final verification did not report current",
        )
    except SchemaInitBusyError:
        return ContractCheck(
            label,
            False,
            "another schema initialization is in progress; wait for it to finish and rerun",
        )
    except SchemaLockCleanupError:
        return ContractCheck(
            label,
            False,
            "initialization may have completed but lock cleanup was not verified; investigate the database connection and rerun",
        )
    except (SessionSchemaError, SchemaCompatibilityError):
        return schema_check(label, SchemaState.STALE)
    except Exception as exc:
        return ContractCheck(
            label,
            False,
            sanitize_error(f"{_human_schema_label(label)} initialization failed", exc),
        )


def _initialize_database(
    label: str,
    raw_url: str,
    probe_fn: Callable[[Engine | Connection], SchemaState],
    init_fn: Callable[[Engine], None],
) -> ContractCheck:
    """Initialize one eligible schema and independently verify it afterward."""
    try:
        engine = _build_engine(label, raw_url)
    except Exception as exc:
        return ContractCheck(
            label,
            False,
            sanitize_error(f"{_human_schema_label(label)} initialization failed", exc),
        )
    result: ContractCheck | None = None
    try:
        result = _initialize_via_engine(label, engine, probe_fn, init_fn)
    finally:
        try:
            engine.dispose()
        except Exception as exc:
            result = ContractCheck(
                label,
                False,
                sanitize_error(f"{_human_schema_label(label)} engine disposal failed", exc),
            )
    assert result is not None  # a BaseException would have propagated out of the finally
    return result


def _collect_deployment_checks(
    settings: WebSettings,
    *,
    init_schema: bool,
    include_aws_checks: bool,
) -> list[ContractCheck]:
    """Collect one external-PostgreSQL report with optional AWS-only checks."""
    require_authenticated_tls = include_aws_checks or settings.deployment_target == "azure-container-apps"
    if include_aws_checks:
        checks = list(validate_aws_ecs_settings(settings))
    else:
        checks = list(validate_external_postgresql_settings(settings))
    by_name = {check.name: check for check in checks}
    url_eligible = by_name["session_db_url"].ok and by_name["landscape_url"].ok
    target_check = by_name["separate_db_targets"]
    checks.extend(
        [
            probe_directory_writable("data_dir", settings.data_dir),
            _probe_payload_store(settings.payload_store_path),
            probe_directory_writable("blob", managed_blob_directory(str(settings.data_dir))),
        ]
    )
    if include_aws_checks:
        checks.extend(plugin_and_dependency_checks(settings=settings))
        checks.append(_aws_rds_trust_root_check())
        by_name = {check.name: check for check in checks}
    else:
        checks.extend(plugin_and_dependency_checks(settings=settings, include_aws_checks=False))

    database_prerequisites_pass = (
        url_eligible
        and by_name["deployment_target"].ok
        and by_name["deployment_state_mode"].ok
        and target_check.ok
        and (not include_aws_checks or by_name["rds_trust_root"].ok)
    )
    if not database_prerequisites_pass:
        blocked_detail = "schema inspection was not attempted because the deployment database prerequisites failed"
        if require_authenticated_tls:
            blocked_tls_detail = "TLS was not verified because the deployment database prerequisites failed"
            checks.extend(
                [
                    ContractCheck("session_tls", False, blocked_tls_detail),
                    ContractCheck("landscape_tls", False, blocked_tls_detail),
                ]
            )
        checks.extend(
            [
                ContractCheck(
                    "landscape_commit_route",
                    False,
                    "commit settings were not checked because the deployment database prerequisites failed",
                ),
                ContractCheck("session_schema", False, blocked_detail),
                ContractCheck("landscape_schema", False, blocked_detail),
            ]
        )
        return checks

    session_url = cast(str, settings.session_db_url)
    landscape_url = cast(str, settings.landscape_url)
    session = _inspect_database(
        "session_schema",
        session_url,
        probe_session_schema,
        require_authenticated_tls=require_authenticated_tls,
    )
    landscape = _inspect_database(
        "landscape_schema",
        landscape_url,
        probe_landscape_schema,
        require_authenticated_tls=require_authenticated_tls,
    )
    session_state, session_result = session.state, session.schema
    landscape_state, landscape_result = landscape.state, landscape.schema
    if require_authenticated_tls:
        checks.extend([cast(ContractCheck, session.tls), cast(ContractCheck, landscape.tls)])
    checks.append(
        landscape.commit_route
        if landscape.commit_route is not None
        else ContractCheck(
            "landscape_commit_route",
            False,
            "commit settings were not checked because the Landscape database inspection failed first",
        )
    )

    if not init_schema:
        checks.extend([session_result, landscape_result])
        return checks

    session_repairable = session_state is SchemaState.MISSING
    landscape_repairable = landscape_state is SchemaState.MISSING
    states_eligible = session_state in (SchemaState.MISSING, SchemaState.CURRENT) and landscape_state in (
        SchemaState.MISSING,
        SchemaState.CURRENT,
    )
    complete_preflight_passed = all(check.ok for check in checks) and states_eligible
    if not complete_preflight_passed:
        blocked_init_detail = "not initialized because the complete preflight failed"
        if session_repairable:
            session_result = ContractCheck("session_schema", False, blocked_init_detail)
        if landscape_repairable:
            landscape_result = ContractCheck("landscape_schema", False, blocked_init_detail)
        checks.extend([session_result, landscape_result])
        return checks

    if session_repairable:
        session_result = _initialize_database(
            "session_schema",
            session_url,
            probe_session_schema,
            init_session_schema,
        )
    if landscape_repairable:
        landscape_result = _initialize_database(
            "landscape_schema",
            landscape_url,
            probe_landscape_schema,
            init_landscape_schema,
        )
    checks.extend([session_result, landscape_result])
    return checks


def collect_deployment_checks(settings: WebSettings, *, init_schema: bool = False) -> list[ContractCheck]:
    """Collect provider-neutral external PostgreSQL deployment checks."""
    return _collect_deployment_checks(
        settings,
        init_schema=init_schema,
        include_aws_checks=False,
    )


def collect_checks(settings: WebSettings, *, init_schema: bool = False) -> list[ContractCheck]:
    """Collect AWS ECS checks through the shared deployment collector."""
    if settings.deployment_target != DEPLOYMENT_TARGET_AWS_ECS:
        return [
            ContractCheck(
                "deployment_target",
                False,
                "ELSPETH_WEB__DEPLOYMENT_TARGET must be aws-ecs",
            )
        ]
    return _collect_deployment_checks(
        settings,
        init_schema=init_schema,
        include_aws_checks=True,
    )
