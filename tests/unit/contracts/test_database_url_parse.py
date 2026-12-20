"""Database URL categories, exception chains and validation records."""

from collections.abc import Iterator

import pytest
from sqlalchemy.engine import URL

from elspeth.contracts.database_url import DatabaseURLRejection, InvalidDatabaseURL, parse_database_url, validate_database_url_format

_PASSWORD = "SyntheticPasswordQ729"
_PORT = "SyntheticPortR846"
_HOST = "synthetic-target.invalid"
_USER = "SyntheticRoleJ257"
_DATABASE = "SyntheticDatabaseK156"
_AUTHORITY = f"{_USER}:{_PASSWORD}@{_HOST}"
_BAD_PORT = f"postgresql://{_AUTHORITY}:{_PORT}/{_DATABASE}"


def _chain(error: BaseException) -> Iterator[BaseException]:
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(link for link in (current.__cause__, current.__context__) if link is not None)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (" \t\n", DatabaseURLRejection.BLANK),
        (f"bad-driver://{_AUTHORITY}/{_DATABASE}", DatabaseURLRejection.MALFORMED),
        (f"://{_AUTHORITY}/{_DATABASE}", DatabaseURLRejection.MISSING_DRIVER),
        (_BAD_PORT, DatabaseURLRejection.BAD_PORT),
        (f"postgresql://{_AUTHORITY}:/{_DATABASE}", DatabaseURLRejection.BAD_PORT),
        (f"postgresql://{_USER}@{_HOST}:{_PORT}/{_DATABASE}", DatabaseURLRejection.BAD_PORT),
        (f"postgresql://{_AUTHORITY}:{_PORT}@second.invalid/{_DATABASE}", DatabaseURLRejection.BAD_PORT),  # secret-scan: allow-this-line
    ],
)
@pytest.mark.parametrize("ambient", [False, True])
def test_rejection_carries_only_category(raw: str, reason: DatabaseURLRejection, ambient: bool) -> None:
    outer = RuntimeError("ambient")
    with pytest.raises(InvalidDatabaseURL) as caught:
        if ambient:
            try:
                raise outer
            except RuntimeError:
                parse_database_url(raw)
        else:
            parse_database_url(raw)

    error = caught.value
    assert error.reason is reason
    assert vars(error) == {"reason": reason}
    assert error.args == (str(error),)
    assert reason.value in str(error)
    assert error.__cause__ is None
    assert error.__context__ is (outer if ambient else None)
    chain = list(_chain(error))
    assert chain == ([error, outer] if ambient else [error])
    for link in chain:
        assert not type(link).__module__.startswith("sqlalchemy")
        for rendered in (str(link), repr(link), repr(link.args), repr(vars(link))):
            for fragment in (raw, _PASSWORD, _PORT, _HOST, _USER, _DATABASE):
                assert fragment not in rendered

    with pytest.raises(InvalidDatabaseURL) as invalid:
        validate_database_url_format(raw)
    assert invalid.value.reason is reason
    assert invalid.value.args == error.args
    assert list(_chain(invalid.value)) == [invalid.value]


@pytest.mark.parametrize("raw", ["sqlite:///:memory:", "sqlite:///relative.db", f"postgresql://{_AUTHORITY}:5432/{_DATABASE}"])
def test_valid_database_url_round_trip(raw: str) -> None:
    parsed = parse_database_url(raw)
    assert isinstance(parsed, URL)
    assert parsed.render_as_string(hide_password=False) == raw
    assert validate_database_url_format(raw) == raw


def test_unexpected_parser_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.contracts import database_url

    failure = TypeError("unexpected parser failure")

    def fail(_url: str) -> URL:
        raise failure

    monkeypatch.setattr(database_url, "make_url", fail)
    with pytest.raises(TypeError) as caught:
        parse_database_url("sqlite:///relative.db")
    assert caught.value is failure


def test_persisted_preflight_failure_records_class_only() -> None:
    from elspeth.web.composer.state import ValidationSummary
    from elspeth.web.sessions.routes import _capture_runtime_preflight_failure, _composer_persisted_validation

    captured = _capture_runtime_preflight_failure(RuntimeError(f"{_PASSWORD}\n{_PORT}"))
    valid, entries = _composer_persisted_validation(ValidationSummary(is_valid=True, errors=()), captured)
    assert valid is False
    assert entries is not None
    assert [entry.message for entry in entries] == ["runtime_preflight_failed", "exception_class=RuntimeError"]
    assert _PASSWORD not in repr(entries)
    assert _PORT not in repr(entries)
