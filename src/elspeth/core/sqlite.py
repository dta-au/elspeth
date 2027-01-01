"""Connection settings for SQLite engines without a dedicated PRAGMA policy."""

from sqlalchemy import Engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection

from elspeth.core.sqlite_files import create_private_sqlite_file


def install_sqlite_full_sync(engine: Engine) -> None:
    """Apply SQLite commit durability before each new connection is used."""
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _set_full_sync)
        create_private_sqlite_file(engine.url)


def _set_full_sync(dbapi_connection: DBAPIConnection, connection_record: object) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA synchronous=FULL")
    finally:
        cursor.close()
