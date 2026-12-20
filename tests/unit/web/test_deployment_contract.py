"""Tests for the pure AWS ECS deployment contract validator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretBytes, ValidationError
from sqlalchemy.engine import URL

from elspeth.contracts.database_url import parse_database_url
from elspeth.web import deployment_contract
from elspeth.web.aws_rds_trust import AWS_RDS_GLOBAL_BUNDLE_PATH
from elspeth.web.config import WebSettings
from elspeth.web.deployment_contract import ContractCheck, validate_aws_ecs_settings, validate_external_postgresql_settings

_SQLITE_SESSION_URL = "sqlite+pysqlite:///session.db"
_SQLITE_LANDSCAPE_URL = "sqlite:///landscape.db"
_POSTGRESQL_SESSION_URL = "postgresql://session_user:session_password@db/session"  # secret-scan: allow-this-line
_POSTGRESQL_LANDSCAPE_URL = "postgresql+psycopg://landscape_user:landscape_password@db/landscape"
_AWS_TLS_QUERY = f"?sslmode=verify-full&sslrootcert={AWS_RDS_GLOBAL_BUNDLE_PATH}"


def _base_kwargs() -> dict[str, Any]:
    return {
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "secret_key": "this-non-loopback-secret-is-long-enough",
        "shareable_link_signing_key": bytes(range(32)),
    }


def _checks(**overrides: Any) -> dict[str, ContractCheck]:
    settings = WebSettings(**(_base_kwargs() | overrides))
    return {check.name: check for check in validate_aws_ecs_settings(settings)}


def _settings(**overrides: Any) -> WebSettings:
    return WebSettings(**(_base_kwargs() | overrides))


def _external_settings(tmp_path: Path, *, target: str = "docker-compose", **overrides: Any) -> WebSettings:
    tls_query = _AWS_TLS_QUERY if target == "aws-ecs" else ""
    if target == "azure-container-apps":
        tls_query = "?sslmode=verify-full&sslrootcert=system"
    values: dict[str, Any] = {
        "deployment_target": target,
        "deployment_state_mode": "external-postgresql",
        "session_db_url": f"postgresql+psycopg://session_user:session_password@db.example/session_database{tls_query}",
        "landscape_url": f"postgresql+psycopg2://landscape_user:landscape_password@db.example/landscape_database{tls_query}",
        "data_dir": tmp_path / "private-data-path",
        "payload_store_path": tmp_path / "private-payload-path",
        "host": "0.0.0.0",
    }
    values.update(overrides)
    return _settings(**values)


_EXTERNAL_CHECK_NAMES = [
    "deployment_target",
    "deployment_state_mode",
    "session_db_url",
    "landscape_url",
    "separate_db_targets",
    "data_dir",
    "payload_store_path",
    "host",
    "secret_key",
    "shareable_link_signing_key",
]


def test_external_postgresql_targets_are_the_cloud_and_orchestrated_targets() -> None:
    assert frozenset({"aws-ecs", "azure-container-apps", "kubernetes"}) == deployment_contract.EXTERNAL_POSTGRESQL_TARGETS


@pytest.mark.parametrize("validator", [validate_external_postgresql_settings, validate_aws_ecs_settings])
def test_validators_accept_pre_resolved_mode_without_resolving_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    validator: Any,
) -> None:
    settings = _external_settings(tmp_path, target="aws-ecs")
    monkeypatch.setattr(
        deployment_contract,
        "resolve_deployment_state_mode",
        lambda *_args, **_kwargs: pytest.fail("pre-resolved validation must not resolve again"),
    )

    checks = validator(settings, resolved_state_mode="external-postgresql")

    assert {check.name: check for check in checks}["deployment_state_mode"].ok is True


@pytest.mark.parametrize(
    ("target", "overrides", "expected"),
    [
        pytest.param("default", {}, "sqlite-single", id="default-neither-url"),
        pytest.param("default", {"session_db_url": _SQLITE_SESSION_URL}, "sqlite-single", id="default-session-sqlite"),
        pytest.param("default", {"landscape_url": _SQLITE_LANDSCAPE_URL}, "sqlite-single", id="default-landscape-sqlite"),
        pytest.param(
            "default",
            {"session_db_url": _SQLITE_SESSION_URL, "landscape_url": _SQLITE_LANDSCAPE_URL},
            "sqlite-single",
            id="default-both-sqlite",
        ),
        pytest.param("docker-compose", {}, "sqlite-single", id="docker-compose-neither-url"),
        pytest.param("linux-systemd", {}, "sqlite-single", id="linux-systemd-neither-url"),
        pytest.param(
            "default",
            {"session_db_url": _POSTGRESQL_SESSION_URL, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
            "external-postgresql",
            id="default-both-postgresql",
        ),
        pytest.param(
            "aws-ecs",
            {"session_db_url": _POSTGRESQL_SESSION_URL, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
            "external-postgresql",
            id="aws-ecs-both-postgresql",
        ),
        pytest.param(
            "azure-container-apps",
            {"session_db_url": _POSTGRESQL_SESSION_URL, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
            "external-postgresql",
            id="azure-container-apps-both-postgresql",
        ),
        pytest.param(
            "kubernetes",
            {"session_db_url": _POSTGRESQL_SESSION_URL, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
            "external-postgresql",
            id="kubernetes-both-postgresql",
        ),
    ],
)
def test_auto_mode_resolves_from_target_and_database_dialects(
    target: str,
    overrides: dict[str, str],
    expected: str,
) -> None:
    settings = _settings(deployment_target=target, **overrides)

    assert deployment_contract.resolve_deployment_state_mode(settings) == expected


@pytest.mark.parametrize(
    ("target", "state_mode", "urls"),
    [
        pytest.param(
            "default",
            "sqlite-single",
            {"session_db_url": _SQLITE_SESSION_URL, "landscape_url": _SQLITE_LANDSCAPE_URL},
            id="default-sqlite-single",
        ),
        pytest.param("docker-compose", "sqlite-single", {}, id="docker-compose-sqlite-single"),
        pytest.param("linux-systemd", "sqlite-single", {}, id="linux-systemd-sqlite-single"),
        *[
            pytest.param(
                target,
                "external-postgresql",
                {"session_db_url": _POSTGRESQL_SESSION_URL, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
                id=f"{target}-external-postgresql",
            )
            for target in (
                "default",
                "docker-compose",
                "linux-systemd",
                "aws-ecs",
                "azure-container-apps",
                "kubernetes",
            )
        ],
    ],
)
def test_explicit_mode_with_matching_urls_resolves_to_that_mode(
    target: str,
    state_mode: str,
    urls: dict[str, str],
) -> None:
    settings = _settings(deployment_target=target, deployment_state_mode=state_mode, **urls)

    assert deployment_contract.resolve_deployment_state_mode(settings) == state_mode


@pytest.mark.parametrize("target", ["aws-ecs", "azure-container-apps", "kubernetes"])
def test_external_targets_reject_sqlite_single_mode(target: str) -> None:
    settings = _settings(
        deployment_target=target,
        deployment_state_mode="sqlite-single",
        session_db_url=_SQLITE_SESSION_URL,
        landscape_url=_SQLITE_LANDSCAPE_URL,
    )

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "deployment_target" in detail
    assert "deployment_state_mode" in detail
    assert _SQLITE_SESSION_URL not in detail
    assert _SQLITE_LANDSCAPE_URL not in detail


@pytest.mark.parametrize("target", ["aws-ecs", "azure-container-apps", "kubernetes"])
def test_external_target_auto_rejects_explicit_sqlite_urls(target: str) -> None:
    settings = _settings(
        deployment_target=target,
        session_db_url=_SQLITE_SESSION_URL,
        landscape_url=_SQLITE_LANDSCAPE_URL,
    )

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "deployment_target" in detail
    assert "deployment_state_mode" in detail
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert _SQLITE_SESSION_URL not in detail
    assert _SQLITE_LANDSCAPE_URL not in detail


@pytest.mark.parametrize("target", ["aws-ecs", "azure-container-apps", "kubernetes"])
@pytest.mark.parametrize(
    "urls",
    [
        pytest.param({}, id="neither"),
        pytest.param({"session_db_url": _POSTGRESQL_SESSION_URL}, id="session-only"),
        pytest.param({"landscape_url": _POSTGRESQL_LANDSCAPE_URL}, id="landscape-only"),
        pytest.param(
            {"session_db_url": None, "landscape_url": _POSTGRESQL_LANDSCAPE_URL},
            id="session-explicit-none",
        ),
    ],
)
def test_external_target_auto_requires_two_raw_explicit_urls(target: str, urls: dict[str, str | None]) -> None:
    settings = _settings(deployment_target=target, **urls)

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert _POSTGRESQL_SESSION_URL not in detail
    assert _POSTGRESQL_LANDSCAPE_URL not in detail


@pytest.mark.parametrize(
    "url_field",
    [
        pytest.param("session_db_url", id="session-explicit"),
        pytest.param("landscape_url", id="landscape-explicit"),
    ],
)
def test_local_auto_rejects_one_explicit_postgresql_url(url_field: str) -> None:
    settings = _settings(**{url_field: _POSTGRESQL_SESSION_URL})

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert _POSTGRESQL_SESSION_URL not in detail
    assert "session_password" not in detail


@pytest.mark.parametrize(
    ("session_url", "landscape_url"),
    [
        pytest.param(_SQLITE_SESSION_URL, _POSTGRESQL_LANDSCAPE_URL, id="sqlite-postgresql"),
        pytest.param(_POSTGRESQL_SESSION_URL, _SQLITE_LANDSCAPE_URL, id="postgresql-sqlite"),
    ],
)
def test_auto_rejects_mixed_sqlite_and_postgresql_urls(session_url: str, landscape_url: str) -> None:
    settings = _settings(session_db_url=session_url, landscape_url=landscape_url)

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert session_url not in detail
    assert landscape_url not in detail
    assert "session_password" not in detail
    assert "landscape_password" not in detail


@pytest.mark.parametrize("url_field", ["session_db_url", "landscape_url"])
def test_sqlite_single_rejects_either_postgresql_url(url_field: str) -> None:
    settings = _settings(deployment_state_mode="sqlite-single", **{url_field: _POSTGRESQL_SESSION_URL})

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert _POSTGRESQL_SESSION_URL not in detail
    assert "session_password" not in detail


@pytest.mark.parametrize("unsupported_base", ["mysql+pymysql", "postgres"])
def test_auto_rejects_two_urls_with_unsupported_dialect(unsupported_base: str) -> None:
    session_url = f"{unsupported_base}://session_user:session_password@db/session"
    landscape_url = f"{unsupported_base}://landscape_user:landscape_password@db/landscape"
    with pytest.raises(ValidationError) as caught:
        _settings(session_db_url=session_url, landscape_url=landscape_url)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert session_url not in detail
    assert landscape_url not in detail
    assert "session_password" not in detail
    assert "landscape_password" not in detail


@pytest.mark.parametrize("malformed_driver", ["postgresql+", "postgresql+psycopg+extra"])
def test_auto_rejects_malformed_postgresql_driver_suffixes_and_redacts(malformed_driver: str) -> None:
    session_url = f"{malformed_driver}://session_user:session_password@db/session"
    landscape_url = f"{malformed_driver}://landscape_user:landscape_password@db/landscape"
    with pytest.raises(ValidationError) as caught:
        _settings(session_db_url=session_url, landscape_url=landscape_url)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert "landscape_url" in detail
    assert session_url not in detail
    assert landscape_url not in detail
    assert "session_password" not in detail
    assert "landscape_password" not in detail


def test_url_parse_failure_is_caught_and_redacted() -> None:
    raw_url = "not a url containing secret_password"
    settings = _settings(
        session_db_url=_POSTGRESQL_SESSION_URL,
        landscape_url=_POSTGRESQL_LANDSCAPE_URL,
    ).model_copy(update={"session_db_url": raw_url})

    with pytest.raises(deployment_contract.DeploymentConfigurationError) as caught:
        deployment_contract.resolve_deployment_state_mode(settings)

    detail = str(caught.value)
    assert "session_db_url" in detail
    assert raw_url not in detail
    assert "secret_password" not in detail


@pytest.mark.parametrize(
    "target",
    ["docker-compose", "linux-systemd", "aws-ecs", "azure-container-apps", "kubernetes"],
)
def test_external_postgresql_check_names_are_exact_ordered_and_all_pass(tmp_path: Path, target: str) -> None:
    checks = validate_external_postgresql_settings(_external_settings(tmp_path, target=target))

    assert [check.name for check in checks] == _EXTERNAL_CHECK_NAMES
    assert all(check.ok for check in checks)
    rendered = repr(checks)
    for fragment in (
        "psycopg2",
        "session_user",
        "session_password",
        "db.example",
        "session_database",
        "landscape_user",
        "landscape_password",
        "landscape_database",
        str(tmp_path),
    ):
        assert fragment not in rendered


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_external_postgresql_accepts_only_supported_sync_driver_forms(tmp_path: Path, driver: str) -> None:
    settings = _external_settings(
        tmp_path,
        session_db_url=f"{driver}://session_user:session_password@db.example/session_database",
        landscape_url=f"{driver}://landscape_user:landscape_password@db.example/landscape_database",
    )

    checks = {check.name: check for check in validate_external_postgresql_settings(settings)}

    assert checks["session_db_url"].ok
    assert checks["landscape_url"].ok
    assert checks["separate_db_targets"].ok


@pytest.mark.parametrize("field", ["session_db_url", "landscape_url"])
@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize(
    "query",
    [
        "",
        "sslmode=verify-full",
        "sslrootcert=system",
        "sslmode=verify-full&sslrootcert=",
        "sslmode=verify-full&sslrootcert=relative.pem",
        "sslmode=verify-ca&sslrootcert=/private/ca.pem",
        "sslmode=require&sslrootcert=/private/ca.pem",
        "sslmode=prefer&sslrootcert=system",
        "sslmode=disable&sslrootcert=system",
        "sslmode=allow&sslrootcert=system",
        "sslmode=verify-full&sslmode=verify-full&sslrootcert=system",
        "sslmode=verify-full&sslrootcert=system&sslrootcert=system",
        "sslmode=verify-full&%73slmode=verify-full&sslrootcert=system",
        "sslmode=verify-full&sslrootcert=system&requiressl=1",
        "requiressl=0&sslmode=verify-full&sslrootcert=/private/ca.pem",
        "sslmode=verify-full&sslrootcert=system&application_name=example#&requiressl=1",
        "sslmode=verify-full&sslrootcert=system&gssencmode=require",
        "sslmode=verify-full&sslrootcert=system&gssencmode=prefer",
        "sslmode=verify-full&sslrootcert=system&gssencmode=disable&gssencmode=disable",
        "sslmode=verify-full&sslrootcert=system&application_name=example#&gssencmode=require",
    ],
)
def test_aca_rejects_unverified_or_ambiguous_tls_and_redacts(tmp_path: Path, field: str, driver: str, query: str) -> None:
    url = f"{driver}://tls_user:tls_password@private-db/private_database?{query}"
    settings = _external_settings(tmp_path, target="azure-container-apps").model_copy(update={field: url})

    checks = {item.name: item for item in validate_external_postgresql_settings(settings)}

    assert checks[field].ok is False
    assert "must use one sslmode=verify-full and one sslrootcert=" in checks[field].detail
    for fragment in ("tls_user", "tls_password", "private-db", "private_database", "/private/ca.pem"):
        assert fragment not in checks[field].detail


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize("root", ["system", "/operator/trust.pem"])
@pytest.mark.parametrize("extra", ["", "&gssencmode=disable"])
def test_aca_accepts_explicit_authenticated_tls(tmp_path: Path, driver: str, root: str, extra: str) -> None:
    query = f"?sslmode=verify-full&sslrootcert={root}{extra}"
    settings = _external_settings(
        tmp_path,
        target="azure-container-apps",
        session_db_url=f"{driver}://user:password@db/session{query}",
        landscape_url=f"{driver}://user:password@db/landscape{query}",
    )

    checks = validate_external_postgresql_settings(settings)

    assert all(check.ok for check in checks)


@pytest.mark.parametrize(
    ("userinfo", "reason"),
    [
        ("u@?x", "decoded userinfo disagrees with the SQLAlchemy URL"),  # secret-scan: allow-this-line
        ("u@x", "must percent-encode delimiters in userinfo"),  # secret-scan: allow-this-line
        ("u#x", "decoded userinfo disagrees with the SQLAlchemy URL"),
        ("u?x", "decoded userinfo disagrees with the SQLAlchemy URL"),
        ("u:p/x", "decoded userinfo disagrees with the SQLAlchemy URL"),  # secret-scan: allow-this-line
        ("u:p#x", "decoded userinfo disagrees with the SQLAlchemy URL"),
        ("u:p?x", "decoded userinfo disagrees with the SQLAlchemy URL"),  # secret-scan: allow-this-line
    ],
)
def test_aca_requires_escaped_userinfo(userinfo: str, reason: str) -> None:
    raw = f"postgresql://{userinfo}@db/session?other=one&sslmode=verify-full&sslrootcert=system"  # secret-scan: allow-this-line
    check = deployment_contract._check_external_postgres_url("session", "SESSION", raw, deployment_target="azure-container-apps")
    assert not check.ok
    assert check.detail == f"SESSION {reason}"


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize(
    "option",
    [
        "%20sslmode=disable",
        "%20gssencmode=require",
        "%20sslrootcert=/x&%20gssencmode=require",
        "dsn=requiressl%3D1",
        "conninfo=requiressl%3D1",
        "dsn=gssencmode%3Drequire",
        "conninfo=gssencmode%3Drequire",
    ],
)
def test_aca_requires_direct_tls_options(driver: str, option: str) -> None:
    raw = f"{driver}://app@db.example:5432/state?sslmode=verify-full&sslrootcert=system&{option}"
    check = deployment_contract._check_external_postgres_url("session", "SESSION", raw, deployment_target="azure-container-apps")
    assert not check.ok
    if option.startswith("%20"):
        assert check.detail == "SESSION must be a supported synchronous PostgreSQL SQLAlchemy URL (malformed)"
    else:
        assert check.detail.startswith("SESSION must use one sslmode=verify-full")


@pytest.mark.parametrize("control", ["\t", "\n", "\r"])
def test_aca_rejects_literal_query_controls(control: str) -> None:
    raw = f"postgresql://db/session?sslmode=verify-full&sslrootcert=system&other=one{control}&extra=two"
    check = deployment_contract._check_external_postgres_url("session", "SESSION", raw, deployment_target="azure-container-apps")
    assert not check.ok
    assert check.detail == "SESSION must not contain literal tabs or line breaks"


def test_aca_accepts_blank_application_name() -> None:
    raw = (
        "postgresql+psycopg://user%40example.org@db:5432/session"  # secret-scan: allow-this-line
        "?sslmode=verify-full&sslrootcert=system&application_name="
    )
    check = deployment_contract._check_external_postgres_url("session", "SESSION", raw, deployment_target="azure-container-apps")
    assert check.ok is True


@pytest.mark.parametrize("field", ["session_db_url", "landscape_url"])
@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize(
    "query",
    [
        "sslmode=&sslmode=verify-full&sslrootcert=system",
        "sslmode=verify-full&sslmode=&sslrootcert=system",
        "sslmode&sslmode=verify-full&sslrootcert=system",
        "sslmode=verify-full&sslrootcert=&sslrootcert=system",
        "sslmode=verify-full&sslrootcert=system&sslrootcert=",
        "sslmode=verify-full&sslrootcert=system&%72equiressl=",
        "sslmode=verify-full&sslrootcert=system&other=",
        "sslmode=verify-full&sslrootcert=system&other=one&other=",
    ],
)
def test_aca_accepts_blank_occurrences_with_valid_parsed_tls(tmp_path: Path, field: str, driver: str, query: str) -> None:
    url = f"{driver}://db/session?{query}"
    parsed = parse_database_url(url)
    assert parsed.query["sslmode"] == "verify-full"
    assert parsed.query["sslrootcert"] == "system"
    settings = _external_settings(tmp_path, target="azure-container-apps").model_copy(update={field: url})
    checks = {item.name: item for item in validate_external_postgresql_settings(settings)}
    assert checks[field].ok is True


def test_aca_requires_nonblank_query_agreement(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "postgresql://db/session?sslmode=verify-full&sslrootcert=system&other=one&other=two"

    # Keep userinfo and TLS identical and reverse only the non-blank values.
    def parse_reordered_query(url: str) -> URL:
        return parse_database_url(url).update_query_dict({"other": ["two", "one"]})

    monkeypatch.setattr(deployment_contract, "parse_database_url", parse_reordered_query)
    check = deployment_contract._check_external_postgres_url("session", "SESSION", raw, deployment_target="azure-container-apps")
    assert check.ok is False
    assert check.detail == "SESSION non-blank query parameters disagree with the SQLAlchemy query"


def test_aca_retains_connection_target_override_refusal(tmp_path: Path) -> None:
    settings = _external_settings(
        tmp_path,
        target="azure-container-apps",
        session_db_url="postgresql+psycopg://user:password@db/session?sslmode=verify-full&sslrootcert=system&host=other-db",
    )

    checks = {item.name: item for item in validate_external_postgresql_settings(settings)}

    assert checks["session_db_url"].ok is True
    assert checks["separate_db_targets"].ok is False
    assert checks["separate_db_targets"].detail == "session and Landscape database targets must be statically provable as distinct"


@pytest.mark.parametrize("option", ["gssencmode=require", "requiressl=1", "sslmode=", "sslrootcert="])
def test_aca_rejects_transport_overrides_hidden_from_standard_url_parser(tmp_path: Path, option: str) -> None:
    settings = _external_settings(
        tmp_path,
        target="azure-container-apps",
        session_db_url=f"postgresql+psycopg://user:pw?marker@db/session?{option}&sslmode=verify-full&sslrootcert=/tmp/ca.pem",
    )

    check = {item.name: item for item in validate_external_postgresql_settings(settings)}["session_db_url"]

    assert check.ok is False
    assert check.detail == "ELSPETH_WEB__SESSION_DB_URL decoded userinfo disagrees with the SQLAlchemy URL"


@pytest.mark.parametrize("field", ["session_db_url", "landscape_url"])
@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
@pytest.mark.parametrize("extra", ["", "&gssencmode=disable"])
@pytest.mark.parametrize(
    "userinfo",
    ["user:pw%3Fmarker", "user:pw%23marker", "u%3Fser:password", "user:pw%2540marker", "u%40%3A%23%25%2B:pw%3F%40%3A%23%25%2B"],
)
def test_aca_accepts_canonical_percent_escaped_credentials(tmp_path: Path, userinfo: str, field: str, driver: str, extra: str) -> None:
    settings = _external_settings(tmp_path, target="azure-container-apps").model_copy(
        update={field: f"{driver}://{userinfo}@db/escaped_credentials?sslmode=verify-full&sslrootcert=system{extra}"}
    )

    check = {item.name: item for item in validate_external_postgresql_settings(settings)}[field]

    assert check.ok is True


@pytest.mark.parametrize("sslmode", ["disable", "allow", "prefer", "require", "verify-ca"])
def test_aws_ecs_rejects_explicit_postgresql_tls_downgrades_and_redacts(
    tmp_path: Path,
    sslmode: str,
) -> None:
    secret_url = f"postgresql+psycopg://tls_user:tls_password@private-db/session?sslmode={sslmode}&sslrootcert=/private/ca.pem"
    settings = _external_settings(tmp_path, target="aws-ecs").model_copy(update={"session_db_url": secret_url})

    check = {item.name: item for item in validate_aws_ecs_settings(settings)}["session_db_url"]

    assert check.ok is False
    assert secret_url not in check.detail
    for fragment in ("tls_user", "tls_password", "private-db", "/private/ca.pem"):
        assert fragment not in check.detail


@pytest.mark.parametrize("driver", ["postgresql", "postgresql+psycopg2", "postgresql+psycopg"])
def test_aws_ecs_accepts_verified_postgresql_tls_across_supported_drivers(
    tmp_path: Path,
    driver: str,
) -> None:
    settings = _external_settings(
        tmp_path,
        target="aws-ecs",
        session_db_url=(
            f"{driver}://session_user:session_password@db.example/session_database"
            f"?sslmode=verify-full&sslrootcert={AWS_RDS_GLOBAL_BUNDLE_PATH}"
        ),
        landscape_url=(
            f"{driver}://landscape_user:landscape_password@db.example/landscape_database"
            f"?sslrootcert={AWS_RDS_GLOBAL_BUNDLE_PATH}&sslmode=verify-full"
        ),
    )

    checks = {item.name: item for item in validate_aws_ecs_settings(settings)}

    assert checks["session_db_url"].ok is True
    assert checks["landscape_url"].ok is True


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("", id="missing-all"),
        pytest.param("sslmode=verify-full", id="missing-ca"),
        pytest.param("sslrootcert=system", id="missing-mode"),
        pytest.param("sslmode=verify-full&sslrootcert=", id="blank-ca"),
        pytest.param("sslmode=verify-full&sslmode=disable&sslrootcert=system", id="duplicate-mode"),
        pytest.param("sslmode=verify-full&sslrootcert=system&sslrootcert=/other/ca.pem", id="duplicate-ca"),
    ],
)
def test_aws_ecs_rejects_incomplete_or_conflicting_postgresql_tls_parameters(
    tmp_path: Path,
    query: str,
) -> None:
    settings = _external_settings(tmp_path, target="aws-ecs").model_copy(
        update={"session_db_url": f"postgresql+psycopg://user:password@db/session?{query}"}
    )

    check = {item.name: item for item in validate_aws_ecs_settings(settings)}["session_db_url"]

    assert check.ok is False


@pytest.mark.parametrize(
    "alternate",
    [
        "system",
        "/var/lib/elspeth/rds-global-bundle.pem",
        "/tmp/rds-global-bundle.pem",
        "/etc/ssl/certs/ca-certificates.crt",
    ],
)
def test_aws_ecs_rejects_every_noncanonical_trust_root(alternate: str) -> None:
    settings = _external_settings(
        Path("/tmp"),
        target="aws-ecs",
        session_db_url=(f"postgresql+psycopg://user:password@db/session?sslmode=verify-full&sslrootcert={alternate}"),
    )
    check = {item.name: item for item in validate_aws_ecs_settings(settings)}["session_db_url"]
    assert check.ok is False
    assert alternate not in check.detail


@pytest.mark.parametrize(
    ("url", "secret_fragments"),
    [
        pytest.param(
            "sqlite:///private-driver-path.db",
            ("sqlite", "private-driver-path.db"),
            id="sqlite",
        ),
        pytest.param(
            "postgresql+asyncpg://driver_user:driver_password@driver-host/driver_database",
            ("asyncpg", "driver_user", "driver_password", "driver-host", "driver_database"),
            id="asyncpg",
        ),
        pytest.param(
            "postgresql+pg8000://driver_user:driver_password@driver-host/driver_database",
            ("pg8000", "driver_user", "driver_password", "driver-host", "driver_database"),
            id="pg8000",
        ),
        pytest.param(
            "postgresql+://driver_user:driver_password@driver-host/driver_database",
            ("postgresql+", "driver_user", "driver_password", "driver-host", "driver_database"),
            id="empty-driver",
        ),
        pytest.param(
            "postgresql+psycopg+extra://driver_user:driver_password@driver-host/driver_database",
            ("psycopg+extra", "driver_user", "driver_password", "driver-host", "driver_database"),
            id="multiple-driver-suffixes",
        ),
        pytest.param(
            "not-a-url-with-private-driver-fragment",
            ("private-driver-fragment",),
            id="unparseable-shape",
        ),
        pytest.param(
            "postgresql+psycopg://driver_user:driver_password@/driver_database",
            ("psycopg", "driver_user", "driver_password", "driver_database"),
            id="missing-host",
        ),
    ],
)
def test_external_postgresql_rejects_unsupported_url_forms_and_redacts(
    tmp_path: Path,
    url: str,
    secret_fragments: tuple[str, ...],
) -> None:
    settings = _external_settings(tmp_path).model_copy(update={"session_db_url": url})

    checks = validate_external_postgresql_settings(settings)

    assert {check.name: check for check in checks}["session_db_url"].ok is False
    rendered = repr(checks)
    assert url not in rendered
    for fragment in secret_fragments:
        assert fragment not in rendered


def test_external_postgresql_missing_url_fails_closed_and_redacts_other_url(tmp_path: Path) -> None:
    settings = _external_settings(tmp_path).model_copy(update={"session_db_url": None})

    checks = validate_external_postgresql_settings(settings)

    by_name = {check.name: check for check in checks}
    assert by_name["deployment_state_mode"].ok is False
    assert by_name["session_db_url"].ok is False
    assert by_name["separate_db_targets"].ok is False
    assert settings.landscape_url is not None
    assert settings.landscape_url not in repr(checks)


def test_external_postgresql_rejects_same_logical_database_through_driver_aliases(tmp_path: Path) -> None:
    settings = _external_settings(
        tmp_path,
        session_db_url="postgresql://first_user:first_password@shared-host/shared_database",  # secret-scan: allow-this-line
        landscape_url="postgresql+psycopg://second_user:second_password@shared-host/shared_database",
    )

    check = {check.name: check for check in validate_external_postgresql_settings(settings)}["separate_db_targets"]

    assert check.ok is False
    for fragment in ("first_user", "first_password", "second_user", "second_password", "shared-host", "shared_database"):
        assert fragment not in check.detail


@pytest.mark.parametrize("field", ["data_dir", "payload_store_path"])
def test_external_postgresql_requires_explicit_paths_and_redacts_values(tmp_path: Path, field: str) -> None:
    values = _external_settings(tmp_path).model_dump()
    values.pop(field)
    settings = _settings(**values)

    checks = validate_external_postgresql_settings(settings)

    assert {check.name: check for check in checks}[field].ok is False
    assert str(tmp_path) not in repr(checks)


def test_external_postgresql_rejects_unsupported_target_mode_pair(tmp_path: Path) -> None:
    settings = _external_settings(
        tmp_path,
        target="aws-ecs",
        deployment_state_mode="sqlite-single",
        session_db_url="sqlite:///private-session-path.db",
        landscape_url="sqlite:///private-landscape-path.db",
    )

    checks = validate_external_postgresql_settings(settings)

    assert {check.name: check for check in checks}["deployment_state_mode"].ok is False
    assert "private-session-path.db" not in repr(checks)
    assert "private-landscape-path.db" not in repr(checks)


def test_external_postgresql_rejects_unsafe_secrets(tmp_path: Path) -> None:
    settings = _external_settings(tmp_path).model_copy(
        update={"secret_key": "unsafe-secret-sentinel", "shareable_link_signing_key": SecretBytes(b"x" * 32)}
    )

    checks = {check.name: check for check in validate_external_postgresql_settings(settings)}

    assert checks["secret_key"].ok is False
    assert checks["shareable_link_signing_key"].ok is False
    assert "unsafe-secret-sentinel" not in repr(checks)


def test_default_deployment_target_fails() -> None:
    assert _checks()["deployment_target"].ok is False


def test_aws_ecs_deployment_target_passes() -> None:
    assert _checks(deployment_target="aws-ecs")["deployment_target"].ok is True


def test_missing_session_db_url_fails() -> None:
    assert _checks()["session_db_url"].ok is False


def test_missing_landscape_url_fails() -> None:
    assert _checks()["landscape_url"].ok is False


def test_sqlite_session_db_url_rejected() -> None:
    assert _checks(session_db_url="sqlite:///x.db")["session_db_url"].ok is False


def test_sqlite_landscape_url_rejected() -> None:
    assert _checks(landscape_url="sqlite:///x.db")["landscape_url"].ok is False


def test_postgresql_psycopg_driver_accepted() -> None:
    assert _checks(session_db_url="postgresql+psycopg://u:p@host/db")["session_db_url"].ok is True


@pytest.mark.parametrize(
    ("url", "operator_fragment"),
    [
        ("postgresql+://host/db", "postgresql+"),
        ("postgresql+psycopg+extra://host/db", "psycopg+extra"),
    ],
)
def test_malformed_postgresql_driver_rejected_and_redacted(url: str, operator_fragment: str) -> None:
    check = deployment_contract._check_external_postgres_url("session_db_url", "SESSION", url, deployment_target="aws-ecs")

    assert check.ok is False
    assert operator_fragment not in check.detail


def test_unknown_driver_and_credentials_are_redacted() -> None:
    check = deployment_contract._check_external_postgres_url(
        "session_db_url", "SESSION", "x_secret_123://user:hunter2@host/db", deployment_target="aws-ecs"
    )

    assert check.ok is False
    assert "x_secret_123" not in check.detail
    assert "hunter2" not in check.detail


def test_missing_payload_store_path_fails() -> None:
    assert _checks()["payload_store_path"].ok is False


def test_missing_data_dir_fails() -> None:
    assert _checks()["data_dir"].ok is False


def test_non_container_host_fails() -> None:
    assert _checks()["host"].ok is False


def test_container_host_passes() -> None:
    assert _checks(host="0.0.0.0")["host"].ok is True


def test_placeholder_secret_key_fails() -> None:
    assert _checks(secret_key="change-me-in-production", host="127.0.0.1")["secret_key"].ok is False


def test_undersized_secret_key_fails() -> None:
    assert _checks(secret_key="short", host="127.0.0.1")["secret_key"].ok is False


def test_uniform_byte_signing_key_fails() -> None:
    check = _checks(shareable_link_signing_key=b"\x00" * 32, host="127.0.0.1")

    assert check["shareable_link_signing_key"].ok is False


def test_check_names_are_exact_ordered_and_unique() -> None:
    names = [check.name for check in validate_aws_ecs_settings(WebSettings(**_base_kwargs()))]

    assert names == [
        "deployment_target",
        "deployment_state_mode",
        "session_db_url",
        "landscape_url",
        "separate_db_targets",
        "data_dir",
        "payload_store_path",
        "host",
        "secret_key",
        "shareable_link_signing_key",
        "operator_telemetry",
        "operator_telemetry_environment",
        "operator_telemetry_release",
        "operator_telemetry_ecs_cluster",
        "operator_telemetry_ecs_service",
        "operator_telemetry_task_definition_family",
        "operator_telemetry_task_definition_revision",
    ]
    assert len(names) == len(set(names))


def test_all_checks_pass_for_fully_valid_ecs_settings(tmp_path: Path) -> None:
    settings = WebSettings(
        **(
            _base_kwargs()
            | {
                "deployment_target": "aws-ecs",
                "operator_telemetry": "aws-otlp",
                "operator_telemetry_environment": "test",
                "operator_telemetry_release": "git-deadbeef",
                "operator_telemetry_ecs_cluster": "elspeth-test",
                "operator_telemetry_ecs_service": "elspeth-web",
                "operator_telemetry_task_definition_family": "elspeth-web-task",
                "operator_telemetry_task_definition_revision": "42",
                "host": "0.0.0.0",
                "session_db_url": f"postgresql://u:p@host/session{_AWS_TLS_QUERY}",
                "landscape_url": f"postgresql://u:p@host/landscape{_AWS_TLS_QUERY}",
                "data_dir": tmp_path / "data",
                "payload_store_path": tmp_path / "payloads",
            }
        )
    )

    checks = validate_aws_ecs_settings(settings)

    assert all(check.ok for check in checks)
    assert all(check.detail for check in checks)


@pytest.mark.parametrize(
    ("field", "env_var"),
    [
        ("operator_telemetry_release", "ELSPETH_WEB__OPERATOR_TELEMETRY_RELEASE"),
        ("operator_telemetry_ecs_cluster", "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_CLUSTER"),
        ("operator_telemetry_ecs_service", "ELSPETH_WEB__OPERATOR_TELEMETRY_ECS_SERVICE"),
        ("operator_telemetry_task_definition_family", "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_FAMILY"),
        ("operator_telemetry_task_definition_revision", "ELSPETH_WEB__OPERATOR_TELEMETRY_TASK_DEFINITION_REVISION"),
    ],
)
def test_aws_ecs_requires_bounded_operator_deployment_identity(field: str, env_var: str) -> None:
    check = _checks()[field]

    assert check.ok is False
    assert env_var in check.detail
