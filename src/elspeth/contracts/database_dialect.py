"""Database URL spellings admitted for configuration and recording."""

from types import MappingProxyType
from typing import Literal

type DatabaseDialect = Literal["sqlite", "postgresql"]

# What the release runs: SQLite through its default pysqlite driver
# (SQLCipher audit databases use the same sqlite scheme) and PostgreSQL
# through psycopg2 or psycopg. Every other spelling is refused at the parse.
DATABASE_DRIVERS: MappingProxyType[str, DatabaseDialect] = MappingProxyType(
    {
        "sqlite": "sqlite",
        "sqlite+pysqlite": "sqlite",
        "postgresql": "postgresql",
        "postgresql+psycopg2": "postgresql",
        "postgresql+psycopg": "postgresql",
    }
)
