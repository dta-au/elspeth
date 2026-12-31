"""Tests for shared database URL validation."""

from types import MappingProxyType

import pytest

from elspeth.contracts.database_url import validate_database_url_format
from elspeth.contracts.url import SQLiteArguments


def test_database_url_bad_port_is_wrapped_as_invalid_format() -> None:
    with pytest.raises(ValueError, match=r"^invalid database URL format:") as exc_info:
        validate_database_url_format("postgresql://host:portx/db")

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_sqlite_arguments_keep_the_admitted_connection_options() -> None:
    options = {"timeout": 3}
    arguments = SQLiteArguments("audit.db", options)
    options["timeout"] = 10

    assert arguments.kwargs == {"timeout": 3}
    assert isinstance(arguments.kwargs, MappingProxyType)
