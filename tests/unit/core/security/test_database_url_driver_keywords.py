"""Database URL keyword compatibility with installed drivers."""

import ast
import importlib.util
import inspect
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from urllib.parse import urlencode

import psycopg
import pytest
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite

from elspeth.contracts.database_url import parse_database_url


def _libpq_keywords() -> set[str]:
    # libpq's connection keywords through psycopg's public PQconndefaults
    # wrapper. Parsing does not depend on the driver, so both PostgreSQL
    # drivers are checked against the libpq keyword list.
    return {option.keyword.decode("ascii") for option in psycopg.pq.Conninfo.get_defaults()}


def _psycopg2_function(filename: str, name: str) -> ast.FunctionDef:
    """A psycopg2 function's definition read from its installed source, without importing psycopg2."""
    spec = importlib.util.find_spec("psycopg2")
    assert spec is not None and spec.origin is not None
    tree = ast.parse((Path(spec.origin).parent / filename).read_text(encoding="utf-8"))
    found = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    assert len(found) == 1
    return found[0]


def _pysqlite_keywords(source: str) -> set[str]:
    """Read the (name, type) pairs the dialect forwards from the URL query to sqlite3.connect."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if (
            isinstance(node, ast.Assign)
            and [target.id for target in node.targets if isinstance(target, ast.Name)] == ["pysqlite_args"]
            and isinstance(node.value, ast.List)
        ):
            for item in node.value.elts:
                assert isinstance(item, ast.Tuple) and isinstance(item.elts[0], ast.Constant)
                key = item.elts[0].value
                assert isinstance(key, str)
                names.add(key)
    return names


def _connector_keywords(source: str) -> set[str]:
    """Read named arguments and templates from psycopg2 source."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "pop" and node.args:
            key = node.args[0]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                names.add(key.value)
        elif isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
            names.update(item.value for item in node.iter.elts if isinstance(item, ast.Constant) and isinstance(item.value, str))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name, separator, _ = node.value.partition("=")
            if separator and name.isidentifier():
                names.add(name)
    return names


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg", "sqlite"])
def test_database_url_driver_keywords(driver: str) -> None:
    if driver == "sqlite":
        names = _pysqlite_keywords(inspect.getsource(SQLiteDialect_pysqlite.create_connect_args))
        assert "check_same_thread" in names
    else:
        names = _libpq_keywords()
        if driver == "postgresql+psycopg":
            names.update(p.name for p in inspect.signature(psycopg.connect).parameters.values() if p.kind != inspect.Parameter.VAR_KEYWORD)
        else:
            connect = _psycopg2_function("__init__.py", "connect")
            names.update(_connector_keywords(ast.unparse(connect)))
            names.update(arg.arg for arg in connect.args.args + connect.args.kwonlyargs)
            names.update(_connector_keywords(ast.unparse(_psycopg2_function("extensions.py", "make_dsn"))))
            assert {"database", "async_", "dsn"} <= names
        assert {"password", "sslmode", "host"} <= names

    for name in sorted(names):
        parsed = parse_database_url(f"{driver}:///db?{urlencode({name: 'SECRETCONTROL'})}")
        assert parsed.query == {name: "SECRETCONTROL"}


# SQLiteDialect_pysqlite forwards arbitrary URI options. Source: SQLite URI Filenames,
# "Recognized Query Parameters" (https://www.sqlite.org/uri.html).
@pytest.mark.parametrize(
    ("name", "value"),
    [("vfs", "unix"), ("mode", "ro"), ("modeof", "reference.db"), ("cache", "private"), ("psow", "1"), ("nolock", "1"), ("immutable", "1")],
)
def test_sqlite_uri_keyword(name: str, value: str) -> None:
    parsed = parse_database_url(f"sqlite:///file:db?uri=true&{name}={value}")
    assert parsed.query == {"uri": "true", name: value}
    args, kwargs = SQLiteDialect_pysqlite().create_connect_args(parsed)
    assert kwargs["uri"] is True
    assert args[0] == f"file:db?{name}={value}"


def _sqlite_drivers() -> list[str]:
    from elspeth.contracts.database_dialect import DATABASE_DRIVERS

    return sorted(name for name, dialect in DATABASE_DRIVERS.items() if dialect == "sqlite")


@pytest.mark.parametrize("driver", _sqlite_drivers())
@pytest.mark.parametrize("query", ["uri=true", "uri=true&cache=shared", "uri=1&timeout=3"])
def test_sqlite_without_filename_refuses_uri_mode(driver: str, query: str) -> None:
    from elspeth.contracts.url import SQLiteFilenameError, require_sqlite_filename

    parsed = parse_database_url(f"{driver}://?{query}")
    assert parsed.database is None
    with pytest.raises(SQLiteFilenameError, match="uri=true requires a database filename") as caught:
        require_sqlite_filename(parsed)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("driver", _sqlite_drivers())
@pytest.mark.parametrize("suffix", ["", "?timeout=3", "?uri=false&cache=shared"])
def test_sqlite_without_filename_keeps_memory_default(driver: str, suffix: str) -> None:
    from elspeth.contracts.url import require_sqlite_filename

    parsed = parse_database_url(f"{driver}://{suffix}")
    require_sqlite_filename(parsed)
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    assert args[0] == ":memory:"
    if "timeout" in parsed.query:
        assert kwargs["timeout"] == 3.0


@pytest.mark.parametrize("driver", _sqlite_drivers())
def test_sqlite_public_parameters(driver: str) -> None:
    from elspeth.contracts.url import _SQLITE_URI_PARAMS, SQLITE_CONNECT_PARAMS, SanitizedDatabaseUrl
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor

    uri = _documented_uri_names()
    connect = _pysqlite_keywords(inspect.getsource(SQLiteDialect_pysqlite.create_connect_args))
    assert {"uri", "timeout"} <= connect
    assert connect == SQLITE_CONNECT_PARAMS
    assert uri == _SQLITE_URI_PARAMS
    names = uri | connect
    for name in sorted(names):
        raw = f"{driver}:///file:audit.db?{urlencode({'uri': 'true', name: '1'})}"
        record = SanitizedDatabaseUrl.from_raw_url(raw)
        parsed = parse_database_url(raw)
        _, kwargs = parsed.get_dialect()().create_connect_args(parsed)
        # coerce_kw_type skips already-typed strings, such as isolation_level.
        assert (name in parse_database_url(record.sanitized_url).query) == (name in kwargs or name in uri)
        if name in connect:
            # A SQLCipher record keeps a connect option only when the ordinary
            # compiler also passes it on, so the record reads back.
            cipher_record = parse_database_url(_sanitize_dsn(raw, sqlcipher=True)[0])
            assert (name in cipher_record.query) == (name in kwargs or name == "uri")
        assert _sanitize_dsn(raw) == (record.sanitized_url, None, False)
        assert _safe_database_descriptor(raw) == record.sanitized_url


def _documented_uri_names() -> set[str]:
    section = Path(__file__).with_name("sqlite-uri-parameters.txt").read_text(encoding="utf-8")
    entries = section.split("\n\n", 1)[1].splitlines()
    assert len(entries) == len(set(entries)) == 7
    assert {"mode", "modeof", "vfs"} <= set(entries)
    return set(entries)


@pytest.mark.parametrize("driver", _sqlite_drivers())
@pytest.mark.parametrize("name", sorted(_documented_uri_names()))
def test_sqlite_uri_rejoin(driver: str, name: str) -> None:
    from elspeth.contracts.results import ArtifactDescriptor
    from elspeth.contracts.url import SanitizedDatabaseUrl
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor

    raw = f"{driver}:///file:x.db?uri=true&{name}=ro%26hexkey%3DFAKEKEY0"
    parsed = parse_database_url(raw)
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    assert kwargs["uri"] is True
    assert args[0] == f"file:x.db?{name}=ro&hexkey=FAKEKEY0"
    record = SanitizedDatabaseUrl.from_raw_url(raw)
    artifact = ArtifactDescriptor.for_database(record, "t", "ab", 1, 1)
    assert parse_database_url(record.sanitized_url).query == {name: "ro", "uri": "true"}
    assert record.sanitized_url == _sanitize_dsn(raw)[0] == _safe_database_descriptor(raw)
    assert "FAKEKEY0" not in artifact.path_or_uri


@pytest.mark.parametrize("driver", _sqlite_drivers())
@pytest.mark.parametrize("name", ["key", "hexkey", "textkey", "future_option", "odbc_connect"])
def test_sqlite_recorded_parameters(driver: str, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts import database_url
    from elspeth.contracts.results import ArtifactDescriptor, require_no_artifact_uri_credentials
    from elspeth.contracts.url import SanitizedDatabaseUrl
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor
    from elspeth.mcp import server

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    canary = "SyntheticTailQ729"
    target = f"{driver}:///file:audit.db"
    expected = f"{target}?mode=ro&uri=true"
    query = urlencode(sorted([(name, canary), ("mode", "ro"), ("uri", "true")]))
    raw = f"{target}?{query}"
    record = SanitizedDatabaseUrl.from_raw_url(raw)
    audit, fingerprint, removed = _sanitize_dsn(raw)
    landscape = _safe_database_descriptor(raw)
    artifact = ArtifactDescriptor.for_database(record, "t", "ab", 1, 1)
    mcp = server._safe_database_descriptor(raw)
    for form in (record, audit, landscape, artifact, mcp):
        assert canary not in repr(form)
    assert record.sanitized_url == audit == landscape == expected
    assert artifact.path_or_uri == f"db://t@{expected}"
    assert database_url.database_url_location(raw) == mcp == target
    assert not removed
    assert fingerprint is record.fingerprint is None
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(raw, None)
    with pytest.raises(ValueError):
        require_no_artifact_uri_credentials(f"db://t@{raw}")
    parsed = database_url.parse_database_url(raw)
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    assert kwargs["uri"] is True
    assert f"{name}={canary}" in args[0].split("?", 1)[1].split("&")


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg", "postgresql+psycopg2"])
def test_libpq_public_keywords(driver: str) -> None:
    from elspeth.contracts.url import _POSTGRESQL_PUBLIC_PARAMS, SanitizedDatabaseUrl

    public = _libpq_keywords() - set(_private_keywords())
    assert {"host", "sslmode", "application_name"} <= public
    assert public == _POSTGRESQL_PUBLIC_PARAMS
    for name in sorted(public):
        raw = f"{driver}:///db?{name}=1234&future_unknown=FAKE"
        record = SanitizedDatabaseUrl.from_raw_url(raw)
        assert parse_database_url(record.sanitized_url).query == {name: "1234"}


def test_supported_database_drivers() -> None:
    from elspeth.contracts.database_dialect import DATABASE_DRIVERS

    # Exact both ways: no spelling beyond what the release runs, none missing.
    assert dict(DATABASE_DRIVERS) == {
        "sqlite": "sqlite",
        "sqlite+pysqlite": "sqlite",
        "postgresql": "postgresql",
        "postgresql+psycopg2": "postgresql",
        "postgresql+psycopg": "postgresql",
    }


@pytest.mark.parametrize("driver", _sqlite_drivers())
def test_sqlite_record_matches_driver(driver: str) -> None:
    from elspeth.contracts.url import SanitizedDatabaseUrl

    raw = f"{driver}:///file:x?uri=true&mode=ro&mode=rw&MODE=ignored&cache=private&timeout=3&vfs=a%2Bb"
    parsed = parse_database_url(raw)
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    record = parse_database_url(SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url)
    assert record.query == {"mode": "('ro', 'rw')", "cache": "private", "uri": "true", "timeout": "3.0", "vfs": "a+b"}
    uri = dict(part.split("=", 1) for part in args[0].split("?", 1)[1].split("&"))
    assert "MODE" in uri
    assert record.query.items() <= (uri | {key: str(value).lower() for key, value in kwargs.items()}).items()


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg", "postgresql+psycopg2"])
def test_postgresql_record_matches_driver(driver: str) -> None:
    from elspeth.contracts.url import SanitizedDatabaseUrl

    raw = f"{driver}://old@oldhost:123/db?host=a:1&host=b:2&user=new&application_name=x&application_name=y&Application_Name=z"
    parsed = parse_database_url(raw)
    _, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    record = parse_database_url(SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url)
    assert record.username is None
    assert record.host is None
    assert record.port is None
    assert record.query == {"host": "a,b", "port": "1,2", "user": "new", "application_name": ("x", "y")}
    assert record.query.items() <= kwargs.items()


def test_libpq_private_keyword_union(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.url import _libpq_keywords

    class SyntheticConninfo:
        @staticmethod
        def get_defaults() -> list[psycopg.pq.ConninfoOption]:
            return [
                psycopg.pq.ConninfoOption(name, None, None, None, name, marker, 0)
                for name, marker in ((b"future_secret", b"*"), (b"future_debug", b"D"), (b"future_public", b""))
            ]

    monkeypatch.setattr(psycopg.pq, "Conninfo", SyntheticConninfo)
    assert _libpq_keywords() == (frozenset({"future_public"}), frozenset({"future_secret", "future_debug"}))


def test_postgresql_record_without_libpq_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts import url

    raw = "postgresql:///audit?host=a:1234&host=b:2345&sslmode=require"
    actual = parse_database_url(url.SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url)
    assert actual.query == {"host": "a,b", "port": "1234,2345", "sslmode": "require"}

    monkeypatch.setattr(url, "find_spec", lambda name: None)
    public, private = url._libpq_keywords()
    assert public == private == frozenset()
    monkeypatch.setattr(url, "_POSTGRESQL_PUBLIC_PARAMS", public)
    assert url.SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url == "postgresql:///audit"
    direct = "postgresql://primary/audit"
    assert url.SanitizedDatabaseUrl.from_raw_url(direct).sanitized_url == direct


_IMPORT_TIME_PROBE = """
import sys

import psycopg.pq


class SyntheticConninfo:
    @staticmethod
    def get_defaults():
        return [
            psycopg.pq.ConninfoOption(name, None, None, None, name, marker, 0)
            for name, marker in ((b"future_secret", b"*"), (b"future_public", b""))
        ]


psycopg.pq.Conninfo = SyntheticConninfo
from elspeth.contracts.url import SanitizedDatabaseUrl

recorded = SanitizedDatabaseUrl.from_raw_url(sys.argv[1]).sanitized_url
print("C1RESULT", "secret_kept" if "SECRETFUTURE" in recorded else "secret_dropped", "public_kept" if "PUBLICFUTURE" in recorded else "public_dropped")
"""


def test_postgresql_scrub_uses_live_private_keywords_at_import() -> None:
    # The sensitive set is built at import time: probe it in a fresh interpreter whose libpq reports a new keyword.
    environment = dict(os.environ)
    environment["ELSPETH_FINGERPRINT_KEY"] = "synthetic-test-key"
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_TIME_PROBE, "postgresql+psycopg://u@h/db?future_secret=SECRETFUTURE&future_public=PUBLICFUTURE"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert [line for line in result.stdout.splitlines() if line.startswith("C1RESULT ")] == ["C1RESULT secret_dropped public_kept"]


def _private_keywords() -> list[str]:
    names = {option.keyword.decode("ascii") for option in psycopg.pq.Conninfo.get_defaults() if option.dispchar in (b"*", b"D")}
    assert {"password", "replication"} <= names
    return sorted(names)


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize("name", _private_keywords())
def test_libpq_private_keyword_records(driver: str, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.database_url import database_url_location
    from elspeth.contracts.results import ArtifactDescriptor, require_no_artifact_uri_credentials
    from elspeth.contracts.security import secret_fingerprint
    from elspeth.contracts.url import SanitizedDatabaseUrl
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor
    from elspeth.mcp import server

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "SECRETKEY")
    canary = "SyntheticTailQ729"
    target = f"{driver}://u@h/db"
    expected = f"{target}?application_name=worker"
    # Keep the input canonical so the stored-form check cannot reject it for query ordering.
    query = urlencode(sorted([("application_name", "worker"), (name, canary)]))
    raw = f"{target}?{query}"
    record = SanitizedDatabaseUrl.from_raw_url(raw)
    audit, fingerprint, removed = _sanitize_dsn(raw)
    landscape = _safe_database_descriptor(raw)
    artifact = ArtifactDescriptor.for_database(record, "t", "ab", 1, 1)
    location = database_url_location(raw)
    mcp = server._safe_database_descriptor(raw)
    for form in (record, audit, landscape, artifact, location, mcp):
        assert canary not in repr(form)
    assert record.sanitized_url == audit == landscape == expected
    assert artifact.path_or_uri == f"db://t@{expected}"
    assert location == mcp == target
    assert removed and fingerprint == record.fingerprint == secret_fingerprint(canary)
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(raw, None)
    with pytest.raises(ValueError):
        require_no_artifact_uri_credentials(f"db://t@{raw}")


@pytest.mark.parametrize("option", ["timeout", "detect_types", "cached_statements"])
def test_sqlcipher_reports_invalid_numeric_option_without_its_value(option: str) -> None:
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import LandscapeDB

    url = f"sqlite:///audit.db?{option}="
    parsed = parse_database_url(url + "3")
    args = LandscapeDB.sqlcipher_arguments(parsed)
    assert args.kwargs[option] == 3
    assert type(args.kwargs[option]) is (float if option == "timeout" else int)
    with pytest.raises(ValueError) as caught:
        _sanitize_dsn(url + "InvalidSetting123", sqlcipher=True)
    assert option in str(caught.value)
    assert "InvalidSetting123" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(
    "query", ["mode=rw&immutable=1&timeout=2", "isolation_level=IMMEDIATE", "cache=private", "timeout=3&check_same_thread=false"]
)
def test_sqlcipher_record_reads_back(query: str, read_only: bool) -> None:
    # The Landscape SQLCipher record must be accepted by the record type it is read back into.
    from elspeth.contracts.url import SanitizedDatabaseUrl
    from elspeth.core.landscape.database import LandscapeDB

    parsed = parse_database_url(f"sqlite:////audit/x.db?{query}")
    arguments = LandscapeDB.sqlcipher_arguments(parsed, read_only=read_only)
    url, fingerprint, _ = SanitizedDatabaseUrl.record_fields(parsed, fail_if_no_key=False, cipher=arguments)
    assert SanitizedDatabaseUrl(url, fingerprint).sanitized_url == url


def test_sqlite_plain_name_query_is_not_recorded(tmp_path: Path) -> None:
    # SQLite opens a name without "file:" literally, so its "?" part is not applied and must not be recorded.
    import sqlite3

    from elspeth.contracts.url import SanitizedDatabaseUrl

    sqlite3.connect(f"{tmp_path}/x.db?mode=ro", uri=True).close()
    assert (tmp_path / "x.db?mode=ro").exists()
    assert "mode=ro" not in SanitizedDatabaseUrl.from_raw_url(f"sqlite:///{tmp_path}/x.db?mode=ro&uri=true").sanitized_url
    assert "mode=ro" in SanitizedDatabaseUrl.from_raw_url(f"sqlite:///file:{tmp_path}/x.db?mode=ro&uri=true").sanitized_url
