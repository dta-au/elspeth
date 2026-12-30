"""Initialize a fresh managed CLI deployment offline on one Linux host.

Run python -m elspeth.enroll --settings PATH with the managed CLI's working
directory and operator environment. Hold exclusive custody of all destinations.
Preserve a failed installation offline. This command cannot resume enrollment.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import yaml
from dynaconf.vendor.ruamel.yaml.error import YAMLError as DynaconfYamlError
from sqlalchemy.exc import SQLAlchemyError

from elspeth.cli_helpers import resolve_audit_passphrase
from elspeth.config_loading import declared_cli_secret_env_paths, declared_cli_secret_override_env_names, load_settings
from elspeth.contracts.database_url import parse_database_url
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.payload_ledger.activation import ActivationError, ActivationTarget
from elspeth.core.payload_ledger.provisioning import _sync_ancestors, provision_payload_root
from elspeth.core.security.command_accesses import CommandSecretAccesses, command_accesses
from elspeth.managed import activation_target


def enroll(settings: Path, target: ActivationTarget) -> None:
    """Publish ACTIVE only after the new Landscape and parent root are durable."""
    if sys.platform != "linux":
        raise ActivationError("Managed enrollment requires Linux")
    with command_accesses("enroll") as accesses:
        _enroll(settings, target, accesses)


def _enroll(settings: Path, target: ActivationTarget, accesses: CommandSecretAccesses) -> None:
    """Keep base enrollment order and add its declared accesses to the new store."""
    secret_paths = declared_cli_secret_env_paths(settings)
    for name in sorted(declared_cli_secret_override_env_names(secret_paths)):
        accesses.environment(name)
    config = load_settings(settings, secret_env_paths=secret_paths, secret_env_reader=accesses.environment)
    store = config.payload_store
    if store.shared or store.backend != "filesystem":
        raise ActivationError("Managed enrollment requires local filesystem storage")
    root = store.base_path.expanduser()
    url = config.landscape.url
    passphrase = resolve_audit_passphrase(config.landscape)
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

    with target.provision(url, root, fresh_only=True) as cold:
        if database is not None:
            database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with LandscapeDB.from_url(url, passphrase=passphrase) as db:
            accesses.store_accesses(db)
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
