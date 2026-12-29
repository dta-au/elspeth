"""Initialize a fresh managed CLI deployment offline on one Linux host.

Run python -m elspeth.enroll --settings PATH with the managed CLI's working
directory and operator environment. Hold exclusive custody of all destinations.
Preserve a failed installation offline. This command cannot resume enrollment.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import yaml
from dynaconf.vendor.ruamel.yaml.error import YAMLError as DynaconfYamlError
from sqlalchemy.exc import SQLAlchemyError

from elspeth.config_loading import declared_cli_secret_env_paths, load_settings, load_store_settings
from elspeth.contracts.audit import BootstrapSecretAccess, SecretAuditActivity, SecretDeclaration
from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.config import SecretsConfig
from elspeth.core.ids import generate_id
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.secret_use_repository import SecretUseRepository
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
from elspeth.core.payload_ledger.provisioning import _sync_ancestors, provision_payload_root
from elspeth.core.security.config_secrets import load_bootstrap_secret, load_secrets_from_config
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.managed import activation_target


def enroll(settings: Path, target: ActivationTarget) -> None:
    """Publish ACTIVE only after the new Landscape and parent root are durable."""
    if sys.platform != "linux":
        raise ActivationError("Managed enrollment requires Linux")
    with settings.open(encoding="utf-8") as stream:
        raw_document = yaml.safe_load(stream)
    raw_config = {} if raw_document is None else raw_document
    if not isinstance(raw_config, dict):
        raise ValueError(f"Configuration file {settings.name} must be a YAML mapping")
    secrets_obj = raw_config.get("secrets", {})
    if secrets_obj is None:
        secrets_config = SecretsConfig()
    elif isinstance(secrets_obj, Mapping):
        secrets_config = SecretsConfig(**dict(secrets_obj))
    else:
        raise ValueError("'secrets' must be a mapping/object")
    bootstrap_accesses: list[BootstrapSecretAccess] = []

    def bootstrap_reader(name: str) -> str | None:
        try:
            access = load_bootstrap_secret(secrets_config, name)
        except Exception:
            import structlog

            structlog.get_logger(__name__).error("landscape_secret_access", secret_name=name, outcome="failure")
            raise
        bootstrap_accesses.append(access)
        return access.value

    try:
        landscape, store = load_store_settings(settings, landscape_secret_reader=bootstrap_reader)
    except Exception:
        import structlog

        log = structlog.get_logger(__name__)
        for access in bootstrap_accesses:
            log.error(
                "landscape_secret_access",
                secret_name=access.declaration.env_var_name,
                outcome="success" if access.value is not None else "failure",
            )
        raise
    if store.shared or store.backend != "filesystem":
        raise ActivationError("Managed enrollment requires local filesystem storage")
    root = store.base_path.expanduser()
    url = landscape.url
    passphrase: str | None = None
    if landscape.backend == "sqlcipher":
        passphrase = bootstrap_reader(landscape.encryption_key_env)
        if passphrase is None or not passphrase.strip():
            import structlog

            structlog.get_logger(__name__).error(
                "landscape_secret_access",
                secret_name=landscape.encryption_key_env,
                outcome="failure",
            )
            raise RuntimeError(f"SQLCipher backend requires environment secret {landscape.encryption_key_env!r}")
    parsed = parse_database_url(url)
    database = None
    if parsed.get_backend_name() == "sqlite":
        if not parsed.database or Path(parsed.database).is_symlink():
            raise ActivationError("Expected a persistent SQLite file")
        database = Path(parsed.database).resolve()
        # SQLite may create or unlink these siblings while opening the database.
        payloads = root.resolve()
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = database.with_name(database.name + suffix)
            if payloads.is_relative_to(path) or path.is_relative_to(payloads):
                raise ActivationError("Enrollment requires disjoint storage destinations")

    bootstrap_persisted = False

    @contextmanager
    def report_unpersisted_bootstrap_accesses() -> Iterator[None]:
        try:
            yield
        except Exception:
            if not bootstrap_persisted:
                import structlog

                log = structlog.get_logger(__name__)
                for access in bootstrap_accesses:
                    log.error(
                        "landscape_secret_access",
                        secret_name=access.declaration.env_var_name,
                        outcome="success" if access.value is not None else "failure",
                    )
            raise

    with report_unpersisted_bootstrap_accesses(), target.provision(url, root, fresh_only=True) as cold:
        if database is not None:
            database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        landscape_db = LandscapeDB.from_url(url, passphrase=passphrase)
        with landscape_db as db:
            recorder = SecretAccessRecorder(
                SecretUseRepository(db),
                SecretAuditActivity(occurrence_id=generate_id(), occurrence_kind="enroll", run_id=None),
            )
            for access in bootstrap_accesses:
                attempt = recorder.begin(access.declaration)
                if access.value is None:
                    attempt.failure("not_found", source=access.declaration.source)
                else:
                    assert access.declaration.source is not None
                    attempt.success(source=access.declaration.source)
            bootstrap_persisted = True
            loaded_bootstrap_names = frozenset(
                access.declaration.env_var_name
                for access in bootstrap_accesses
                if access.value is not None and access.declaration.source == "keyvault"
            )
            load_secrets_from_config(secrets_config, recorder=recorder, skip_env_vars=loaded_bootstrap_names)

            def declared_environment_reader(name: str) -> str | None:
                attempt = recorder.begin(SecretDeclaration(env_var_name=name, source="env"))
                value = os.environ.get(name)
                if value is None:
                    attempt.failure("not_found", source="env")
                else:
                    attempt.success(source="env")
                return value

            config = load_settings(
                settings,
                secret_env_paths=declared_cli_secret_env_paths(settings),
                secret_env_reader=declared_environment_reader,
            )
            if config.landscape.url != url or config.payload_store != store:
                raise ValueError("Enrollment store settings changed after declared secret expansion")
            parent = provision_payload_root(db, root)
        if database is not None:
            _sync_ancestors(database)
        cold.bind(parent)


def main() -> None:
    """Read the deployment pin from the operator environment before loading settings."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--settings", required=True, type=Path, help="Managed pipeline settings file.")
    args = parser.parse_args()
    try:
        enroll(args.settings, activation_target())
    except (
        PayloadLedgerError,
        SchemaCompatibilityError,
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        SQLAlchemyError,
        sqlite3.Error,
        yaml.YAMLError,
        DynaconfYamlError,
    ) as exc:
        # Configuration and driver exceptions may include credentials.
        parser.exit(1, f"CLI enrollment failed ({type(exc).__name__}). Preserve the installation and check the operator configuration.\n")


if __name__ == "__main__":
    main()
