"""Pure deployment contract resolution and provider-specific validation.

No I/O, no network, no filesystem. Diagnostics and ``ContractCheck.detail``
are pre-redacted -- never a URL, path, or secret value.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from sqlalchemy.engine.url import URL

from elspeth.contracts.database_dialect import DATABASE_DRIVERS
from elspeth.contracts.database_url import InvalidDatabaseURL, parse_database_url
from elspeth.web import aws_rds_trust
from elspeth.web.config import (
    DeploymentTarget,
    WebSettings,
    is_default_secret_key_placeholder,
    is_undersized_secret_key,
    is_uniform_byte_key,
)
from elspeth.web.schema_probe import DatabaseTargetConflictError, require_distinct_postgres_targets

ResolvedDeploymentStateMode = Literal["sqlite-single", "external-postgresql"]
DEPLOYMENT_TARGET_AWS_ECS = "aws-ecs"
EXTERNAL_POSTGRESQL_TARGETS: frozenset[DeploymentTarget] = frozenset({"aws-ecs", "azure-container-apps", "kubernetes"})
_EXTERNAL_STATE_TARGETS: frozenset[DeploymentTarget] = frozenset(
    {"default", "docker-compose", "linux-systemd", "aws-ecs", "azure-container-apps", "kubernetes"}
)
_CONTAINER_TARGETS: frozenset[DeploymentTarget] = frozenset({"docker-compose", "aws-ecs", "azure-container-apps", "kubernetes"})
# This IS the container-serving check, not a bind-all bug; exact-match only --
# IPv6 dual-stack ("::") is out of scope for this milestone.
_CONTAINER_SERVING_HOST = "0.0.0.0"


@dataclass(frozen=True)
class ContractCheck:
    name: str
    ok: bool
    detail: str


class DeploymentConfigurationError(ValueError):
    """Raised when deployment state settings cannot form a valid contract."""


def _database_dialect(field_name: Literal["session_db_url", "landscape_url"], url: str) -> Literal["sqlite", "postgresql"]:
    try:
        drivername = parse_database_url(url).drivername
    except InvalidDatabaseURL as error:
        raise DeploymentConfigurationError(f"{field_name} could not be parsed as a SQLAlchemy URL ({error.reason.value})") from None

    return DATABASE_DRIVERS[drivername]


def resolve_deployment_state_mode(settings: WebSettings) -> ResolvedDeploymentStateMode:
    """Resolve and validate the deployment's database state mode."""
    requested_mode = settings.deployment_state_mode

    if settings.deployment_target in EXTERNAL_POSTGRESQL_TARGETS and requested_mode == "sqlite-single":
        raise DeploymentConfigurationError(
            "deployment_target requires deployment_state_mode='external-postgresql'; sqlite-single is not supported"
        )

    if settings.deployment_target in EXTERNAL_POSTGRESQL_TARGETS and requested_mode == "auto":
        explicit_urls = {"session_db_url", "landscape_url"}.issubset(settings.model_fields_set)
        if not explicit_urls or settings.session_db_url is None or settings.landscape_url is None:
            raise DeploymentConfigurationError(
                "deployment_state_mode='auto' for this deployment_target requires explicit non-null session_db_url and landscape_url"
            )
        session_db_url = settings.session_db_url
        landscape_url = settings.landscape_url
    else:
        session_db_url = settings.get_session_db_url()
        landscape_url = settings.get_landscape_url()

    session_dialect = _database_dialect("session_db_url", session_db_url)
    landscape_dialect = _database_dialect("landscape_url", landscape_url)

    if requested_mode == "auto":
        if settings.deployment_target in EXTERNAL_POSTGRESQL_TARGETS:
            if session_dialect == landscape_dialect == "postgresql":
                return "external-postgresql"
            raise DeploymentConfigurationError(
                "deployment_target with deployment_state_mode='auto' requires session_db_url and landscape_url to use PostgreSQL"
            )
        if session_dialect == landscape_dialect == "sqlite":
            return "sqlite-single"
        if session_dialect == landscape_dialect == "postgresql":
            return "external-postgresql"
        raise DeploymentConfigurationError(
            "deployment_state_mode='auto' requires session_db_url and landscape_url to use the same supported base SQLAlchemy dialect"
        )

    expected_dialect = "sqlite" if requested_mode == "sqlite-single" else "postgresql"
    if session_dialect == landscape_dialect == expected_dialect:
        return requested_mode
    raise DeploymentConfigurationError("deployment_state_mode does not match session_db_url and landscape_url base SQLAlchemy dialects")


def _has_approved_aws_ecs_tls_query(parsed: URL) -> bool:
    # Operator-supplied URL query string: an absent parameter is a policy
    # failure (not-approved), reported through the ``False`` return below.
    sslmode = parsed.query["sslmode"] if "sslmode" in parsed.query else None
    sslrootcert = parsed.query["sslrootcert"] if "sslrootcert" in parsed.query else None
    return (
        type(sslmode) is str
        and sslmode == "verify-full"
        and type(sslrootcert) is str
        and sslrootcert == str(aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_PATH)
    )


class _ACAURLSpellingError(ValueError):
    """A fixed diagnostic for an unsupported ACA database URL spelling."""


def _check_external_postgres_url(
    name: str,
    env_var: str,
    url: str | None,
    *,
    deployment_target: DeploymentTarget,
) -> ContractCheck:
    if url is None:
        return ContractCheck(name, False, f"{env_var} must be explicitly set for external PostgreSQL state")
    try:
        parsed = parse_database_url(url)
        aca_tls_approved = deployment_target != "azure-container-apps" or _has_approved_aca_tls_query(url, parsed)
    except InvalidDatabaseURL as error:
        return ContractCheck(name, False, f"{env_var} must be a supported synchronous PostgreSQL SQLAlchemy URL ({error.reason.value})")
    except _ACAURLSpellingError as error:
        return ContractCheck(name, False, f"{env_var} {error}")
    except (TypeError, ValueError):
        return ContractCheck(name, False, f"{env_var} must be a supported synchronous PostgreSQL SQLAlchemy URL")
    if DATABASE_DRIVERS[parsed.drivername] != "postgresql" or not parsed.host or not parsed.database:
        return ContractCheck(
            name,
            False,
            f"{env_var} must be a supported synchronous PostgreSQL SQLAlchemy URL",
        )
    if deployment_target == DEPLOYMENT_TARGET_AWS_ECS and not _has_approved_aws_ecs_tls_query(parsed):
        return ContractCheck(
            name,
            False,
            f"{env_var} must require authenticated PostgreSQL TLS with sslmode=verify-full and the immutable ELSPETH AWS RDS trust root",
        )
    if not aca_tls_approved:
        return ContractCheck(
            name,
            False,
            f"{env_var} must use one sslmode=verify-full and one sslrootcert=system or absolute CA path; "
            "dsn, conninfo, requiressl and competing GSS encryption options are not supported",
        )
    return ContractCheck(name, True, f"{env_var} is configured for supported synchronous PostgreSQL access")


def _has_approved_aca_tls_query(raw_url: str, parsed: URL) -> bool:
    # Check spelling only. Refuse characters stripped by urlsplit and require
    # both decoded userinfo fields to match the connection parser.
    if any(character in raw_url for character in "\t\n\r"):
        raise _ACAURLSpellingError("must not contain literal tabs or line breaks")
    parts = urlsplit(raw_url, allow_fragments=False)
    userinfo = parts.netloc.rpartition("@")[0]
    if any(character in userinfo for character in "@?#/"):
        raise _ACAURLSpellingError("must percent-encode delimiters in userinfo")
    username = None if parts.username is None else unquote(parts.username)
    password = None if parts.password is None else unquote(parts.password)
    if username != parsed.username or password != parsed.password:
        raise _ACAURLSpellingError("decoded userinfo disagrees with the SQLAlchemy URL")

    # SQLAlchemy drops blank values before passing parameters to the driver.
    query = parse_qs(parts.query, keep_blank_values=False)
    if {key: tuple(values) for key, values in query.items()} != parsed.normalized_query:
        raise _ACAURLSpellingError("non-blank query parameters disagree with the SQLAlchemy query")
    if "sslmode" not in parsed.query or parsed.query["sslmode"] != "verify-full" or "sslrootcert" not in parsed.query:
        return False
    root = parsed.query["sslrootcert"]
    return (
        isinstance(root, str)
        and (root == "system" or Path(root).is_absolute())
        and not {"dsn", "conninfo", "requiressl"}.intersection(parsed.query)
        and ("gssencmode" not in parsed.query or parsed.query["gssencmode"] == "disable")
    )


def _check_required_path(name: str, env_var: str, value: Path | None, *, explicitly_set: bool) -> ContractCheck:
    # `explicitly_set` is `field_name in settings.model_fields_set` at the
    # call site. `payload_store_path` truly defaults to None, so a bare
    # None-check would already catch its omission -- but `data_dir` defaults
    # to `Path("data")` (never None, never blank), so without this flag an
    # omitted ELSPETH_WEB__DATA_DIR would silently report ok=True. Checking
    # explicit-construction presence closes that gap for both fields
    # uniformly.
    if not explicitly_set or value is None or not str(value).strip():
        return ContractCheck(
            name,
            False,
            f"{env_var} must be explicitly set and non-blank for external PostgreSQL state",
        )
    return ContractCheck(name, True, f"{env_var} is set")


def _check_external_host(settings: WebSettings) -> ContractCheck:
    host_ok = settings.deployment_target not in _CONTAINER_TARGETS or settings.host == _CONTAINER_SERVING_HOST
    return ContractCheck(
        "host",
        host_ok,
        (
            "host is suitable for the selected external-state deployment"
            if host_ok
            else "ELSPETH_WEB__HOST must use the container-serving bind address for this deployment target"
        ),
    )


def _check_secret_key(settings: WebSettings) -> ContractCheck:
    secret_ok = not (is_default_secret_key_placeholder(settings.secret_key) or is_undersized_secret_key(settings.secret_key))
    return ContractCheck(
        "secret_key",
        secret_ok,
        (
            "secret_key is production-shaped"
            if secret_ok
            else "ELSPETH_WEB__SECRET_KEY must not be the default placeholder and must meet the length floor"
        ),
    )


def _check_shareable_link_signing_key(settings: WebSettings) -> ContractCheck:
    key_ok = not is_uniform_byte_key(settings.shareable_link_signing_key.get_secret_value())
    return ContractCheck(
        "shareable_link_signing_key",
        key_ok,
        (
            "shareable_link_signing_key is production-shaped"
            if key_ok
            else "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY is a known-weak uniform-byte placeholder"
        ),
    )


def _check_required_operator_identity(name: str, env_var: str, value: str | None) -> ContractCheck:
    if value is None:
        return ContractCheck(name, False, f"{env_var} is required in aws-ecs deployment mode")
    return ContractCheck(name, True, f"{env_var} is set")


def _check_external_deployment_state_mode(
    settings: WebSettings,
    *,
    target_ok: bool,
    resolved_state_mode: ResolvedDeploymentStateMode | None,
) -> ContractCheck:
    if resolved_state_mode is None:
        try:
            resolved_state_mode = resolve_deployment_state_mode(settings)
        except DeploymentConfigurationError:
            return ContractCheck(
                "deployment_state_mode",
                False,
                "ELSPETH_WEB__DEPLOYMENT_STATE_MODE must resolve to external PostgreSQL for this startup contract",
            )

    mode_ok = target_ok and resolved_state_mode == "external-postgresql"
    return ContractCheck(
        "deployment_state_mode",
        mode_ok,
        (
            "deployment state resolves to external PostgreSQL"
            if mode_ok
            else "ELSPETH_WEB__DEPLOYMENT_STATE_MODE must resolve to external PostgreSQL for this startup contract"
        ),
    )


def _check_distinct_postgres_targets(
    settings: WebSettings,
    *,
    session_check: ContractCheck,
    landscape_check: ContractCheck,
) -> ContractCheck:
    failure = ContractCheck(
        "separate_db_targets",
        False,
        "session and Landscape database targets must be statically provable as distinct",
    )
    if not session_check.ok or not landscape_check.ok:
        return failure

    assert settings.session_db_url is not None
    assert settings.landscape_url is not None
    try:
        require_distinct_postgres_targets(settings.session_db_url, settings.landscape_url)
    except DatabaseTargetConflictError:
        return failure
    return ContractCheck(
        "separate_db_targets",
        True,
        "session and Landscape database targets are statically distinct",
    )


def validate_aws_ecs_settings(
    settings: WebSettings,
    *,
    resolved_state_mode: ResolvedDeploymentStateMode | None = None,
) -> list[ContractCheck]:
    """Run every strict AWS ECS contract check, including deployment target."""
    target_ok = settings.deployment_target == DEPLOYMENT_TARGET_AWS_ECS
    target_check = ContractCheck(
        "deployment_target",
        target_ok,
        "deployment_target is aws-ecs" if target_ok else "ELSPETH_WEB__DEPLOYMENT_TARGET must be aws-ecs",
    )
    aws_host_ok = settings.host == _CONTAINER_SERVING_HOST
    host_check = ContractCheck(
        "host",
        aws_host_ok,
        (
            "host is suitable for AWS ECS container serving"
            if aws_host_ok
            else "ELSPETH_WEB__HOST must use the container-serving bind address for AWS ECS reachability"
        ),
    )
    external_checks = (
        validate_external_postgresql_settings(settings)
        if resolved_state_mode is None
        else validate_external_postgresql_settings(settings, resolved_state_mode=resolved_state_mode)
    )
    checks = [
        target_check if check.name == "deployment_target" else host_check if check.name == "host" else check for check in external_checks
    ]
    checks.extend(
        [
            ContractCheck(
                "operator_telemetry",
                settings.operator_telemetry == "aws-otlp",
                (
                    "operator telemetry uses the task-local OTLP collector"
                    if settings.operator_telemetry == "aws-otlp"
                    else "ELSPETH_WEB__OPERATOR_TELEMETRY must be aws-otlp in aws-ecs deployment mode"
                ),
            ),
            ContractCheck(
                "operator_telemetry_environment",
                settings.operator_telemetry_environment is not None,
                (
                    "operator telemetry environment is set"
                    if settings.operator_telemetry_environment is not None
                    else "ELSPETH_WEB__OPERATOR_TELEMETRY_ENVIRONMENT is required in aws-ecs deployment mode"
                ),
            ),
            _check_required_operator_identity(
                "operator_telemetry_release",
                "ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE",
                settings.operator_telemetry_release,
            ),
            _check_required_operator_identity(
                "operator_telemetry_ecs_cluster",
                "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_CLUSTER",
                settings.operator_telemetry_ecs_cluster,
            ),
            _check_required_operator_identity(
                "operator_telemetry_ecs_service",
                "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_SERVICE",
                settings.operator_telemetry_ecs_service,
            ),
            _check_required_operator_identity(
                "operator_telemetry_task_definition_family",
                "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_FAMILY",
                settings.operator_telemetry_task_definition_family,
            ),
            _check_required_operator_identity(
                "operator_telemetry_task_definition_revision",
                "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_REVISION",
                settings.operator_telemetry_task_definition_revision,
            ),
        ]
    )
    return checks


def validate_external_postgresql_settings(
    settings: WebSettings,
    *,
    resolved_state_mode: ResolvedDeploymentStateMode | None = None,
) -> list[ContractCheck]:
    """Run redacted checks for the provider-neutral external PostgreSQL contract."""
    target_ok = settings.deployment_target in _EXTERNAL_STATE_TARGETS
    mode_check = _check_external_deployment_state_mode(
        settings,
        target_ok=target_ok,
        resolved_state_mode=resolved_state_mode,
    )

    session_check = _check_external_postgres_url(
        "session_db_url",
        "ELSPETH_WEB__SESSION_DB_URL",
        settings.session_db_url,
        deployment_target=settings.deployment_target,
    )
    landscape_check = _check_external_postgres_url(
        "landscape_url",
        "ELSPETH_WEB__LANDSCAPE_URL",
        settings.landscape_url,
        deployment_target=settings.deployment_target,
    )
    distinct_targets_check = _check_distinct_postgres_targets(
        settings,
        session_check=session_check,
        landscape_check=landscape_check,
    )

    return [
        ContractCheck(
            "deployment_target",
            target_ok,
            (
                "deployment_target supports external PostgreSQL state"
                if target_ok
                else "ELSPETH_WEB__DEPLOYMENT_TARGET does not support external PostgreSQL state"
            ),
        ),
        mode_check,
        session_check,
        landscape_check,
        distinct_targets_check,
        _check_required_path(
            "data_dir",
            "ELSPETH_WEB__DATA_DIR",
            settings.data_dir,
            explicitly_set="data_dir" in settings.model_fields_set,
        ),
        _check_required_path(
            "payload_store_path",
            "ELSPETH_WEB__PAYLOAD_STORE_PATH",
            settings.payload_store_path,
            explicitly_set="payload_store_path" in settings.model_fields_set,
        ),
        _check_external_host(settings),
        _check_secret_key(settings),
        _check_shareable_link_signing_key(settings),
    ]
