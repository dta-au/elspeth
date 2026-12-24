"""Provider-neutral external PostgreSQL startup contract."""

from __future__ import annotations

import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import structlog
from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from elspeth.contracts.database_url import DatabaseURLRejection, InvalidDatabaseURL, parse_database_url
from elspeth.core.landscape.database import SchemaCompatibilityError
from elspeth.web.config import WebSettings
from elspeth.web.deployment_contract import ResolvedDeploymentStateMode, validate_external_postgresql_settings
from elspeth.web.paths import managed_blob_directory
from elspeth.web.schema_probe import SchemaState, postgres_engine_kwargs, probe_landscape_schema, probe_session_schema
from elspeth.web.sessions.schema import SessionSchemaError

_slog = structlog.get_logger(__name__)

SchemaLabel = Literal["session_schema", "landscape_schema"]

_CONNECT_TIMEOUT_SECONDS = 10
_CONNECT_RETRY_BUDGET_SECONDS = 45
_INITIAL_RETRY_BACKOFF_SECONDS = 1.0
_MAX_RETRY_BACKOFF_SECONDS = 8.0
_DOCTOR_GUIDANCE = "Run 'elspeth doctor deployment' for full diagnostics."


class ExternalStateStartupContractError(RuntimeError):
    """Raised when the external-state startup contract is not satisfied."""


class ExternalStateSchemaNotReadyError(RuntimeError):
    """Raised when an external database cannot prove its current schema."""

    def __init__(self, detail: str, *, label: SchemaLabel, reason: DatabaseURLRejection | None = None) -> None:
        self.label = label
        self.reason = reason
        super().__init__(detail if reason is None else f"{detail} Invalid database URL ({reason.value}).")


def _contract_error(detail: str) -> ExternalStateStartupContractError:
    return ExternalStateStartupContractError(f"{detail} {_DOCTOR_GUIDANCE}")


def _schema_error(label: SchemaLabel, *, reason: DatabaseURLRejection | None = None) -> ExternalStateSchemaNotReadyError:
    return ExternalStateSchemaNotReadyError(
        f"External-state {label} is not ready and startup repair is disabled. {_DOCTOR_GUIDANCE}", label=label, reason=reason
    )


def enforce_external_state_contract(
    settings: WebSettings,
    *,
    resolved_state_mode: ResolvedDeploymentStateMode | None = None,
) -> None:
    """Enforce the external-state settings contract."""
    checks = (
        validate_external_postgresql_settings(settings)
        if resolved_state_mode is None
        else validate_external_postgresql_settings(settings, resolved_state_mode=resolved_state_mode)
    )
    failed_names = [check.name for check in checks if not check.ok]
    if failed_names:
        raise _contract_error(
            "External-state deployment settings failed checks: "
            f"{', '.join(failed_names)}. Set the named ELSPETH_WEB environment variables to valid production values."
        )


def _require_safe_directory(path: Path, *, label: str, env_var: str) -> None:
    """Require an existing, non-symlink, non-group/world-writable directory.

    This is the same private-directory mode gate the deployment doctor
    (``probe_directory_writable``) and the payload store apply: a directory
    that another principal can write to (or replace via a symlink) is not a
    safe place to keep the auth database or managed blob files.
    """
    try:
        directory_stat = path.lstat()
        if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
            raise ValueError("invalid directory shape")
        if directory_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ValueError("unsafe directory mode")
        path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise _contract_error(f"External-state runtime directory {label} ({env_var}) is missing or invalid.") from None


def require_runtime_directories_mounted(settings: WebSettings) -> None:
    """Require external-state runtime directories."""
    _require_safe_directory(settings.data_dir, label="data_dir", env_var="ELSPETH_WEB__DATA_DIR")

    raw_payload_path = settings.payload_store_path
    if raw_payload_path is None:
        raise _contract_error("External-state runtime directory payload_store (ELSPETH_WEB__PAYLOAD_STORE_PATH) is missing or invalid.")
    _require_safe_directory(raw_payload_path.expanduser(), label="payload_store", env_var="ELSPETH_WEB__PAYLOAD_STORE_PATH")

    try:
        blob_root = managed_blob_directory(str(settings.data_dir))
    except (OSError, RuntimeError, ValueError):
        raise _contract_error("External-state runtime directory blob (derived from ELSPETH_WEB__DATA_DIR) is missing or invalid.") from None
    _require_safe_directory(blob_root, label="blob", env_var="ELSPETH_WEB__DATA_DIR")


def _probe_with_connection_budget(
    engine: Engine,
    probe: Callable[[Engine | Connection], SchemaState],
    *,
    label: SchemaLabel,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> SchemaState:
    """Probe on one connection per attempt within the connection-failure budget."""
    started = monotonic()
    deadline = started + _CONNECT_RETRY_BUDGET_SECONDS
    attempt = 0
    backoff = _INITIAL_RETRY_BACKOFF_SECONDS

    while True:
        attempt += 1
        try:
            with engine.connect() as conn:
                return probe(conn)
        except OperationalError as exc:
            now = monotonic()
            _slog.warning(
                "external_state_schema_probe_retry",
                label=label,
                attempt=attempt,
                elapsed_seconds=max(0.0, now - started),
                exc_class=type(exc).__name__,
            )
            remaining = deadline - now
            if remaining <= 0 or remaining < _CONNECT_TIMEOUT_SECONDS:
                raise _schema_error(label) from None

            sleep_for = min(backoff, remaining - _CONNECT_TIMEOUT_SECONDS)
            sleep(sleep_for)
            remaining = deadline - monotonic()
            if remaining <= 0 or remaining < _CONNECT_TIMEOUT_SECONDS:
                raise _schema_error(label) from None
            backoff = min(backoff * 2, _MAX_RETRY_BACKOFF_SECONDS)
        except (SQLAlchemyError, SessionSchemaError, SchemaCompatibilityError):
            raise _schema_error(label) from None


def _dispose_owned_engine(engine: Engine, *, label: SchemaLabel, original: BaseException | None) -> None:
    try:
        engine.dispose()
    except BaseException as cleanup_error:
        _slog.error(
            "external_state_engine_disposal_failed",
            label=label,
            original_exc_class=type(original).__name__ if original is not None else None,
            cleanup_exc_class=type(cleanup_error).__name__,
        )
        if original is None:
            raise _schema_error(label) from None


def validate_only_schema_or_raise(
    settings: WebSettings,
    session_engine: Engine,
    *,
    _probe: Callable[..., SchemaState] | None = None,
) -> None:
    """Validate external database schemas without repair."""
    probe_with_budget = _probe or _probe_with_connection_budget

    session_state = probe_with_budget(
        session_engine,
        probe_session_schema,
        label="session_schema",
    )
    if session_state is not SchemaState.CURRENT:
        raise _schema_error("session_schema")

    raw_landscape_url = settings.landscape_url
    assert raw_landscape_url is not None
    try:
        parsed = parse_database_url(raw_landscape_url)
        landscape_engine = create_engine(
            parsed,
            connect_args={"connect_timeout": _CONNECT_TIMEOUT_SECONDS},
            **postgres_engine_kwargs(parsed),
        )
    except InvalidDatabaseURL as error:
        raise _schema_error("landscape_schema", reason=error.reason) from None
    except SQLAlchemyError:
        raise _schema_error("landscape_schema") from None

    primary_error: BaseException | None = None
    try:
        landscape_state = probe_with_budget(
            landscape_engine,
            probe_landscape_schema,
            label="landscape_schema",
        )
        if landscape_state is not SchemaState.CURRENT:
            raise _schema_error("landscape_schema")
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        _dispose_owned_engine(landscape_engine, label="landscape_schema", original=primary_error)
