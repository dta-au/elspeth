"""Regression tests for audit-safe database URL query credential handling."""

from urllib.parse import quote_plus

import pytest

from elspeth.contracts.security import secret_fingerprint
from elspeth.contracts.url import SanitizedDatabaseUrl


@pytest.mark.parametrize("delimiter", ["/", "?", "#", "@"])
def test_database_password_delimiters(monkeypatch: pytest.MonkeyPatch, delimiter: str) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    canary = "SyntheticTailQ729"
    password = f"prefix{delimiter}{canary}"  # secret-scan: allow-this-line
    raw = f"postgresql://role:{password}@host/db"  # secret-scan: allow-this-line
    result = SanitizedDatabaseUrl.from_raw_url(raw)
    assert canary not in result.sanitized_url
    assert canary not in repr(result)
    if delimiter == "@":
        assert result.sanitized_url == "<invalid database URL (malformed)>"
        assert result.fingerprint is None
    else:
        assert result.sanitized_url == "postgresql://role@host/db"
        assert result.fingerprint == secret_fingerprint(password)
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(raw, None)


def test_database_rejection_marker() -> None:
    result = SanitizedDatabaseUrl.from_raw_url("bad-driver://SyntheticTailQ729/db")
    assert "SyntheticTailQ729" not in repr(result)
    assert result.sanitized_url == "<invalid database URL (malformed)>"
    assert result.fingerprint is None


def test_database_authority_in_recorded_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    raw = "postgresql://role:prefix@SyntheticTailQ729@host/db"  # secret-scan: allow-this-line
    assert "SyntheticTailQ729" not in _sanitize_dsn(raw)[0]
    assert "SyntheticTailQ729" not in _safe_database_descriptor(raw)


def test_database_recorded_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    raw = (
        "postgresql://role:prefix?%2540@host/db"  # secret-scan: allow-this-line
        "?sslmode=require&token=QueryQ729#password=FragmentQ729&keep=1"  # secret-scan: allow-this-line
    )
    audit, fingerprint, removed = _sanitize_dsn(raw)
    assert "QueryQ729" not in audit
    assert "FragmentQ729" not in audit
    assert audit == "postgresql://role@host/db?sslmode=require"
    assert removed and fingerprint == secret_fingerprint("prefix?%40")
    assert SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url == audit
    assert _safe_database_descriptor(raw) == audit


@pytest.mark.parametrize("surface", ["factory", "invariant", "artifact", "admission", "audit", "option", "landscape", "location", "mcp"])
@pytest.mark.parametrize(
    ("template", "canary", "expected"),
    [
        ("postgresql://a@b?x@host/db?password={}", "UserQ729", "postgresql://a%40b%3Fx@host/db"),  # secret-scan: allow-this-line
        ("postgresql://a@b#x@host/db?password={}", "NameQ729", "postgresql://a%40b%23x@host/db"),  # secret-scan: allow-this-line
        ("postgresql://a@b@host/db?password={}", "DoubleQ729", "postgresql://a%40b@host/db"),  # secret-scan: allow-this-line
        ("postgresql://u@?x@h/db?password={}", "ShortQ729", "postgresql://u%40%3Fx@h/db"),  # secret-scan: allow-this-line
        ("postgresql://u:pw@h/db#frag?password={}", "HashQ729", "postgresql://u@h/db#frag"),  # secret-scan: allow-this-line
        ("postgresql://h/db#f?password={}", "BareQ729", "postgresql://h/db#f"),  # secret-scan: allow-this-line
        ("postgresql://h/db?a=1\npassword={}", "LineQ729", "postgresql://h/db"),
        ("postgresql://h/db#f?Token%5B0%5D={}", "IndexQ729", "postgresql://h/db#f"),  # secret-scan: allow-this-line
        ("postgresql://h/db#f?API_KEY.value={}", "DotQ729", "postgresql://h/db#f"),  # secret-scan: allow-this-line
    ],
)
def test_database_recorded_forms(surface: str, template: str, canary: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.database_url import parse_database_url
    from elspeth.contracts.results import ArtifactDescriptor, require_no_artifact_uri_credentials
    from elspeth.core.config import _sanitize_dsn, _sanitize_dsn_option_for_audit
    from elspeth.core.landscape.database import _safe_database_descriptor

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    raw = template.format(canary)
    if surface == "invariant":
        with pytest.raises(ValueError) as caught:
            SanitizedDatabaseUrl(raw, None)
        assert canary not in str(caught.value)
        return
    if surface == "admission":
        with pytest.raises(ValueError) as caught:
            require_no_artifact_uri_credentials(f"db://t@{raw}")
        assert canary not in str(caught.value)
        return
    if surface == "factory":
        record = SanitizedDatabaseUrl.from_raw_url(raw)
        assert canary not in repr(record)
        actual = record.sanitized_url
    elif surface == "artifact":
        record = SanitizedDatabaseUrl.from_raw_url(raw)
        actual = ArtifactDescriptor.for_database(record, "t", "ab", 1, 1).path_or_uri
        expected = f"db://t@{expected}"
    elif surface == "audit":
        actual, _, removed = _sanitize_dsn(raw)
        assert removed == ("\n" not in raw)
    elif surface == "option":
        options = {"url": raw}
        _sanitize_dsn_option_for_audit(options, option_name="url", fingerprint_name="fp", redacted_name="removed", fail_if_no_key=True)
        assert canary not in repr(options)
        actual = options["url"]
    else:
        if surface == "landscape":
            actual = _safe_database_descriptor(raw)
        else:
            expected = parse_database_url(expected).set(query={}).render_as_string()
            if surface == "location":
                from elspeth.contracts.database_url import database_url_location

                actual = database_url_location(raw)
            else:
                from elspeth.mcp import server

                assert surface == "mcp"
                actual = server._safe_database_descriptor(raw)
    assert canary not in actual
    assert actual == expected


@pytest.mark.parametrize(
    "key",
    [
        " SECRETKEY",
        "SECRETKEY ",
        "\tSECRETKEY",
        "SECRETKEY\u2003",
        "SECRETKEY=",
        "SECRETKEY;",
        "{SECRETKEY",
        "SECRETKEY}",
        "SECRETKEY\x00",
        "SECRET\x01KEY",
        "SECRET\tKEY",
        "SECRET\x7fKEY",
        "SECRET\x9fKEY",
    ],
)
def test_database_query_key_diagnostic(key: str) -> None:
    from elspeth.contracts import database_url

    raw = f"postgresql://h/db?{quote_plus(key)}=SECRETVALUE"
    with pytest.raises(ValueError) as caught:
        database_url.validate_database_url_format(raw)
    error = caught.value
    assert isinstance(error, database_url.InvalidDatabaseURL)
    assert error.reason is database_url.DatabaseURLRejection.MALFORMED
    assert "SECRET" not in str(error)
    assert "SECRET" not in repr(error)
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.parametrize(
    "raw",
    [
        "postgresql://h/db?%20password=SECRETN",
        "postgresql+psycopg://h/db?%20password=SECRETN",
        "postgresql+psycopg2://h/db?password%20=SECRETN",
        "postgresql+psycopg://h/db?password%00=SECRETN",
        "mssql+pyodbc://h/db?driver=x&PWD%20=SECRETL",
        "mssql+pyodbc://u@h/db?driver=x&Encrypt%3Dyes%3BPWD=SECRETK",
        "mssql+pyodbc://u@h/db?driver=x%7D%3BPWD%3DSECRETDRV",
        "mssql+pyodbc://h/db?driver=x&driver=SECRET%3B",
        "mssql+pyodbc://h/db?DRIVER=SECRET%7B",
        "mssql+pyodbc://h/db?driver=SECRET%7D",
        "mssql+pyodbc://h/db?odbc_connect=DRIVER%3Dx%3B+Password+%3D+%7Balpha%3Bprivate_tail",
        "POSTGRESQL://u@h/db?oauth_client_secret=SECRET",
        "PostgreSQL+psycopg://u@h/db?oauth_client_secret=SECRET",
        "synthetic_missing_dialect://h/db?option=SECRET",
        "mssql+__name__://h/db?option=SECRET",
        "mssql+aioodbc+extra://h/db?option=SECRET",
        *[
            f"{driver}://u@h/db?{query}"
            for driver in ("mssql", "mssql+aioodbc", "mssql+pyodbc")
            for query in (
                "driver=x%7D%3BPWD%3DSECRET",
                "odbc_connect=DRIVER%3Dx%3BAPP%3D+%7Ba%3BPWD%3DSECRET%3BZ%3D%7D",
                "odbc_connect=DRIVER%3Dx&odbc_connect=APP%253D%2509%257BSECRET%257D",
            )
        ],
        *[
            f"{driver}://u@h/db?{query}"
            for driver in ("MSSQL+PYODBC", "mssql+PyODBC", "Mssql+pyodbc", "MSSQL", "MSSQL+AIOODBC")
            for query in (
                "driver=x&KeyStoreSecret=SECRET",
                "odbc_connect=DRIVER%3Dx%3BKeyStoreSecret%3DSECRET",
                "driver=x&ClientKey=file%3A%2Fk.pem%2CSECRET",
                "driver=x%7D%3BPWD%3DSECRET",
            )
        ],
    ],
)
def test_database_recorded_forms_for_malformed_parameters(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts import database_url
    from elspeth.contracts.results import ArtifactDescriptor, require_no_artifact_uri_credentials
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor
    from elspeth.mcp import server

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "SECRETKEY")
    reason = (
        database_url.DatabaseURLRejection.MALFORMED
        if raw.startswith("postgresql")
        else database_url.DatabaseURLRejection.UNSUPPORTED_DRIVER
    )
    marker = reason.marker
    record = SanitizedDatabaseUrl.from_raw_url(raw)
    assert (record.sanitized_url, record.fingerprint) == (marker, None)
    with pytest.raises(database_url.InvalidDatabaseURL) as caught:
        database_url.parse_database_url(raw)
    assert caught.value.reason is reason
    assert "SECRET" not in repr(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    with pytest.raises(database_url.InvalidDatabaseURL) as location:
        database_url.database_url_location(raw)
    assert location.value.reason is reason
    assert server._safe_database_descriptor(raw) == marker
    assert _sanitize_dsn(raw) == (marker, None, False)
    assert _safe_database_descriptor(raw) == f"<unparseable database URL redacted ({reason.value})>"
    assert ArtifactDescriptor.for_database(record, "t", "ab", 1, 1).path_or_uri == f"db://t@{marker}"
    with pytest.raises(database_url.InvalidDatabaseURL):
        SanitizedDatabaseUrl(raw, None)
    with pytest.raises(ValueError):
        require_no_artifact_uri_credentials(f"db://t@{raw}")


@pytest.mark.parametrize(
    ("raw", "canary", "expected"),
    [
        ("postgresql+psycopg2://u@h/db?dsn=password%3DSECRETF", "SECRETF", "postgresql+psycopg2://u@h/db"),
        ("postgresql://u@h/db?dsn=password%3DSECRETF", "SECRETF", "postgresql://u@h/db"),
        ("postgresql+psycopg://u@h/db?conninfo=password%3DSECRETG", "SECRETG", "postgresql+psycopg://u@h/db"),
        (
            "postgresql+psycopg2://u@h/db?dsn=postgresql%3A%2F%2Fu%3ASECRETH%40h%2Fdb",
            "SECRETH",
            "postgresql+psycopg2://u@h/db",
        ),
        (
            "postgresql+psycopg://u@h/db?conninfo=postgresql%3A%2F%2Fu%3ASECRETH%40h%2Fdb",
            "SECRETH",
            "postgresql+psycopg://u@h/db",
        ),
        ("postgresql://h/db?password=SECRETP&application_name=worker", "SECRETP", "postgresql://h/db?application_name=worker"),
    ],
)
def test_database_recorded_forms_driver_view(raw: str, canary: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from sqlalchemy.engine import make_url

    from elspeth.contracts.results import ArtifactDescriptor, require_no_artifact_uri_credentials
    from elspeth.core.config import _sanitize_dsn, _sanitize_dsn_option_for_audit
    from elspeth.core.landscape.database import _safe_database_descriptor

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "SECRETKEY")
    parsed = make_url(raw)
    dialect = parsed.get_dialect()()
    _, kwargs = dialect.create_connect_args(parsed)
    if dialect.driver == "psycopg":
        assert conninfo_to_dict(make_conninfo(**kwargs))["password"] == canary
        material = kwargs["conninfo"]
    else:
        assert dialect.driver == "psycopg2"
        # psycopg2 merges a nested dsn with keyword arguments as libpq does; psycopg's typed
        # make_conninfo gives the same result on these inputs (measured by a lane parity probe).
        nested = kwargs.pop("dsn", None)
        assert conninfo_to_dict(make_conninfo(nested or "", **kwargs))["password"] == canary
        material = nested if nested is not None else kwargs["password"]

    record = SanitizedDatabaseUrl.from_raw_url(raw)
    audit, fingerprint, removed = _sanitize_dsn(raw)
    options = {"url": raw}
    _sanitize_dsn_option_for_audit(options, option_name="url", fingerprint_name="fp", redacted_name="removed", fail_if_no_key=True)
    descriptor = _safe_database_descriptor(raw)
    artifact = ArtifactDescriptor.for_database(record, "t", "ab", 1, 1)
    for form in (record, audit, options, descriptor, artifact):
        assert canary not in repr(form)
    assert record.sanitized_url == audit == descriptor == options["url"] == expected
    assert artifact.path_or_uri == f"db://t@{expected}"
    assert removed and fingerprint == record.fingerprint == options["fp"] == secret_fingerprint(material)
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(parsed.render_as_string(), None)
    with pytest.raises(ValueError):
        require_no_artifact_uri_credentials(f"db://t@{parsed.render_as_string()}")


@pytest.mark.parametrize("keyed", [False, True])
def test_database_blank_query_spelling(keyed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.config import _sanitize_dsn

    if keyed:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")  # secret-scan: allow-this-line
    else:
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    assert _sanitize_dsn("postgresql://h/db?password=") == ("postgresql://h/db", None, False)  # secret-scan: allow-this-line
    raw = "sqlite:///store#one?timeout=1&cache=&isolation_level=x%20y&other=discard"
    expected = "sqlite:///store#one?timeout=1.0"
    assert _sanitize_dsn(raw) == (expected, None, False)
    assert SanitizedDatabaseUrl.from_raw_url(raw).sanitized_url == expected


def test_repeated_connect_option_is_not_a_scalar() -> None:
    # The URL parses but the driver cannot compile it: every record gets the parse-refusal marker, not an exception.
    from elspeth.contracts.database_url import DatabaseURLRejection
    from elspeth.core.config import _sanitize_dsn

    raw = "sqlite:///store?timeout=1&timeout=2"
    marker = DatabaseURLRejection.MALFORMED.marker
    assert SanitizedDatabaseUrl.from_raw_url(raw) == SanitizedDatabaseUrl(marker, None)
    assert _sanitize_dsn(raw) == (marker, None, False)


def test_database_sqlite_location_preserves_hash() -> None:
    from elspeth.contracts.database_url import database_url_location

    raw = "sqlite:///store#one?z=1&blank=&a=x%20y&z=2"
    assert database_url_location(raw, sqlite_path=True) == "store#one"


def test_database_settings_and_errors_omit_input() -> None:
    from pydantic import SecretBytes, ValidationError

    from elspeth.core.config import DatabaseSettings, LandscapeSettings, SinkSettings
    from elspeth.web.config import WebSettings

    raw = "postgresql://role:prefix/SyntheticTailQ729@host/db"  # secret-scan: allow-this-line
    models = (
        DatabaseSettings(url=raw),
        LandscapeSettings(backend="postgresql", url=raw),
        SinkSettings(plugin="database", options={"url": raw}, on_write_failure="discard"),
        WebSettings.model_construct(
            session_db_url=raw,
            landscape_url=raw,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_planner_max_request_bytes=1_000_000,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=SecretBytes(bytes(range(32))),
        ),
    )
    for model in models:
        assert "SyntheticTailQ729" not in repr(model)
        assert "SyntheticTailQ729" not in str(model)
    with pytest.raises(ValidationError) as caught:
        LandscapeSettings(backend="sqlite", url=raw)
    assert "SyntheticTailQ729" not in str(caught.value)


def test_database_error_locations() -> None:
    from elspeth.mcp.server import _safe_database_descriptor
    from elspeth.web.execution.diagnostics import RunDiagnosticsAuditUnavailableError
    from elspeth.web.execution.outputs import RunOutputsAuditUnavailableError

    raw = "sqlite://?password=SyntheticTailQ729"  # secret-scan: allow-this-line
    for error in (RunDiagnosticsAuditUnavailableError, RunOutputsAuditUnavailableError):
        failure = error(landscape_run_id="run", landscape_url=raw)
        assert "SyntheticTailQ729" not in str(failure)
        assert failure.audit_location == "sqlite://"
    assert _safe_database_descriptor(raw) == "sqlite://"


def test_database_url_query_password_removed_from_audit_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Query-string database passwords are removed before audit storage."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "postgresql://user@host:5432/db?password=supersecret&sslmode=require"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert "supersecret" not in result.sanitized_url
    assert "password=" not in result.sanitized_url
    assert result.sanitized_url == "postgresql://user@host:5432/db?sslmode=require"
    assert result.fingerprint is not None


def test_database_url_sslpassword_query_param_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """libpq sslpassword query params are credentials and must be scrubbed."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "postgresql://user@host/db?sslpassword=pkpass&sslmode=verify-full"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert "pkpass" not in result.sanitized_url
    assert "sslpassword=" not in result.sanitized_url
    assert result.sanitized_url == "postgresql://user@host/db?sslmode=verify-full"
    assert result.fingerprint is not None


@pytest.mark.parametrize(
    "driver",
    [
        "mssql",
        "mssql+pyodbc",
        "mssql+aioodbc",
        "mssql+pymssql",
        "mysql",
        "oracle",
        "third_party",
        "sqlite+other",
        "sqlite+aiosqlite",
        "sqlite+pysqlcipher",
        "sqlite+base",
        "postgresql+asyncpg",
        "postgresql+pg8000",
    ],
)
def test_unsupported_database_records(driver: str) -> None:
    from elspeth.contracts.database_url import DatabaseURLRejection, InvalidDatabaseURL, database_url_location, parse_database_url
    from elspeth.contracts.results import require_no_artifact_uri_credentials
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import LandscapeDB, _safe_database_descriptor
    from elspeth.mcp import server

    raw = f"{driver}://u@h/db?odbc_connect=PWD%3DFAKE0&odbc_connect=PWD%3DFAKE1"
    reason = DatabaseURLRejection.UNSUPPORTED_DRIVER
    for operation in (parse_database_url, database_url_location, LandscapeDB.from_url):
        with pytest.raises(InvalidDatabaseURL) as caught:
            operation(raw)
        assert caught.value.reason is reason
        assert "FAKE" not in repr(caught.value)
    assert SanitizedDatabaseUrl.from_raw_url(raw) == SanitizedDatabaseUrl(reason.marker, None)
    assert _sanitize_dsn(raw) == (reason.marker, None, False)
    assert _safe_database_descriptor(raw) == f"<unparseable database URL redacted ({reason.value})>"
    assert server._safe_database_descriptor(raw) == reason.marker
    with pytest.raises(ValueError):
        require_no_artifact_uri_credentials(f"db://t@{raw}")


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_password_omitted_in_all_records(driver: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts.database_url import database_url_location
    from elspeth.contracts.results import ArtifactDescriptor
    from elspeth.core.config import _sanitize_dsn
    from elspeth.core.landscape.database import _safe_database_descriptor
    from elspeth.mcp import server

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-test-key")
    raw = f"{driver}://u:FAKE@host/db"
    expected = f"{driver}://u@host/db"
    record = SanitizedDatabaseUrl.from_raw_url(raw)
    assert record.sanitized_url == _sanitize_dsn(raw)[0] == _safe_database_descriptor(raw) == expected
    assert database_url_location(raw) == server._safe_database_descriptor(raw) == expected
    assert ArtifactDescriptor.for_database(record, "t", "ab", 1, 1).path_or_uri == f"db://t@{expected}"


def test_database_url_hash_in_query_value() -> None:
    """The hash belongs to the decoded query value."""
    url = "postgresql://user@host/db?application_name=worker#one&keep=me"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert result.sanitized_url == "postgresql://user@host/db?application_name=worker%23one"
    assert result.fingerprint is None


def test_database_url_preserves_empty_authority_sqlite_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stripping a query credential must not collapse the ``//`` of a no-host DSN.

    ``urlunparse`` drops the authority introducer for schemes outside urllib's
    ``uses_netloc`` set (sqlite, postgresql) when the netloc is empty. The
    sanitizer must preserve ``sqlite:///`` so the audited DSN keeps its shape.
    """
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "sqlite:///:memory:?password=supersecret&timeout=1"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert "supersecret" not in result.sanitized_url
    assert "password=" not in result.sanitized_url
    assert result.sanitized_url == "sqlite:///:memory:?timeout=1.0"
    assert result.fingerprint is not None


def test_database_url_preserves_empty_authority_postgresql_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host-in-query postgresql socket DSN keeps its ``///`` after scrubbing."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "postgresql:///db?password=supersecret&host=/var/run/postgresql"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert "supersecret" not in result.sanitized_url
    assert result.sanitized_url == "postgresql:///db?host=%2Fvar%2Frun%2Fpostgresql"
    assert result.fingerprint is not None


def test_database_url_preserves_absolute_path_slash_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absolute-path sqlite DSN must keep all four slashes.

    ``sqlite:////var/lib/app.db`` is an *absolute* path; collapsing one slash to
    ``sqlite:///var/lib/app.db`` silently reinterprets it as a relative path.
    """
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "sqlite:////var/lib/app.db?password=supersecret"

    result = SanitizedDatabaseUrl.from_raw_url(url)

    assert "supersecret" not in result.sanitized_url
    assert result.sanitized_url == "sqlite:////var/lib/app.db"
    assert result.fingerprint is not None


def test_database_url_no_host_sanitized_output_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sanitized no-host DSN is a stable, accepted ``SanitizedDatabaseUrl`` input."""
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
    url = "sqlite:///:memory:?password=supersecret&timeout=1"

    once = SanitizedDatabaseUrl.from_raw_url(url)
    # Re-sanitizing the output must not mutate it further (idempotent) and must
    # pass __post_init__ (no ValueError).
    twice = SanitizedDatabaseUrl.from_raw_url(once.sanitized_url)

    assert twice.sanitized_url == once.sanitized_url == "sqlite:///:memory:?timeout=1.0"


def test_database_url_direct_construction_rejects_query_password() -> None:
    """Direct construction rejects sensitive query parameters."""
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url="postgresql://user@host/db?password=leaked",
            fingerprint=None,
        )


def test_database_url_direct_construction_rejects_password_after_database_hash() -> None:
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url="postgresql://user@host/db#name?sslpassword=leaked",  # secret-scan: allow-this-line
            fingerprint=None,
        )


def test_database_url_direct_construction_rejects_odbc_connect_password() -> None:
    """Direct construction rejects ODBC passwords embedded in odbc_connect."""
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url="mssql+pyodbc:///?odbc_connect=DRIVER%3D%7BSQL+Server%7D%3BPWD%3Dleaked",
            fingerprint=None,
        )


def test_database_url_direct_construction_rejects_braced_odbc_connect_password() -> None:
    """Direct construction rejects braced ODBC password values containing semicolons."""
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url="mssql+pyodbc:///?odbc_connect=DRIVER%3D%7BSQL+Server%7D%3BPWD%3D%7Bp%3Bass%7D",
            fingerprint=None,
        )


def test_database_url_direct_construction_rejects_stray_brace_odbc_connect_password() -> None:
    """The sanitized URL invariant catches passwords hidden after stray braces."""
    connect = "DRIVER={ODBC Driver 17};SERVER=db;A{B=c;PWD=SuperSecret123;UID=sa"
    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url=f"mssql+pyodbc:///?odbc_connect={quote_plus(connect)}",
            fingerprint=None,
        )


def test_database_url_direct_construction_rejects_unterminated_braced_odbc_connect_password() -> None:
    """Direct construction must fail closed when malformed braces hide PWD."""
    connect = "DRIVER={ODBC Driver 17;SERVER=db;PWD=SuperSecret123;UID=sa"

    with pytest.raises(ValueError):
        SanitizedDatabaseUrl(
            sanitized_url=f"mssql+pyodbc:///?odbc_connect={quote_plus(connect)}",
            fingerprint=None,
        )


@pytest.mark.parametrize("driver", ["sqlite", "sqlite+pysqlite"])
def test_sqlite_password_refused_without_echo(driver: str) -> None:
    # SQLCipher takes its passphrase from the environment, never from the URL.
    from elspeth.contracts.database_url import DatabaseURLRejection

    record = SanitizedDatabaseUrl.from_raw_url(f"{driver}://:FAKEPASS@/db")
    assert record == SanitizedDatabaseUrl(DatabaseURLRejection.MALFORMED.marker, None)
