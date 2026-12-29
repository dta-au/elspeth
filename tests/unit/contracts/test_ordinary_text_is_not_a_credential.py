"""Ordinary text passes every consumer of the credential check unchanged.

The check names known credential formats. The words around a value and shapes of
personal data are no part of it, and must not become part of it again.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import string

import pytest

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT, find_credential_material, scrub_credential_material
from elspeth.contracts.secret_scrub import scrub_payload_for_audit, scrub_text_for_audit
from elspeth.contracts.sink_effects import _freeze_bounded_evidence
from elspeth.core.landscape.execution.sink_effect_identity import compute_sink_effect_target_hash
from elspeth.web.composer.private_diagnostic_facts import safe_failure_text
from elspeth.web.validation import _redact_sensitive_content, reject_credential_material

_WORDS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "access_token",
    "secret",
    "client_secret",
    "key",
    "api_key",
    "private_key",
    "credential",
    "credentials",
    "authorization",
    "connection_string",
)
DATABASE_ADDRESSES = (
    "postgres",
    "postgresql",
    "postgresql+psycopg",
    "postgresql+psycopg2",
    "mysql",
    "mysql+pymysql",
    "mariadb",
    "mongodb",
    "mongodb+srv",
    "mssql",
    "mssql+pyodbc",
    "redis",
    "rediss",
    "amqp",
    "amqps",
    "PostgreSQL",
    "Redis",
)
ORDINARY = (
    *(f"The {word}: Hunter2xyz is what the field held" for word in _WORDS),
    *(f"the form shows {word}=Hunter2xyz in row 3" for word in _WORDS),
    *(f'{{"{word}": "Hunter2xyz"}}' for word in _WORDS),
    "password=hunter2",
    "PWD=hunter2",
    "; password=x",
    "&pwd=x?password=x",
    "host=db password=x",
    "Server=db;Uid=u;Password=Hunter2xyz;Database=app",
    "host=db port=5432 user=u password=Hunter2xyz dbname=app",
    "Authorization: Bearer header is added by the gateway",
    "Contact reader@example.test about row 3",
    "Call +61 2 6123 4567 or 1234567890",
    "Identity 123-45-6789 is missing",
    "Card 4111 1111 1111 1111 was declined",
    *(f"The step could not reach {scheme}://db.example.test:6379/0 at noon" for scheme in DATABASE_ADDRESSES),
    *(f"The step could not reach {scheme}://reader@db.example.test/0 at 10:15" for scheme in DATABASE_ADDRESSES),
    *(f'{{"store":"{scheme}://cache:6379","owner":"ops@example.test"}}' for scheme in DATABASE_ADDRESSES),
    *(f'{{"store":"{scheme}://cache","at":"10:15","owner":"ops@example.test"}}' for scheme in DATABASE_ADDRESSES),
    "The driver postgresql+psycopg: reader@example.test asked about it at 10:15",
    "redis: 6379, mail reader@example.test",
    "3f2b8c1e-7d46-4a90-b5e3-9c0d1f6a2e78",
    "8d41c7e05b9a4f3692ec70b1da5f3846",
    *(hashlib.new(name, b"row").hexdigest() for name in ("md5", "sha1", "sha256", "sha512")),
)


@pytest.mark.parametrize("text", ORDINARY)
def test_ordinary_text_passes_unchanged(text: str) -> None:
    assert find_credential_material(text) is None
    assert scrub_credential_material(text) == text
    assert scrub_text_for_audit(text) == text
    assert scrub_payload_for_audit({"note": text, text: 1}) == {"note": text, text: 1}
    assert _redact_sensitive_content(text) == text
    assert _freeze_bounded_evidence({"target": text}, "evidence")["target"] == text
    reject_credential_material(text)


def test_base64_sha512_and_npm_integrity_pass_every_consumer_unchanged() -> None:
    checksum = base64.b64encode(hashlib.sha512(b"ordinary row value").digest()).decode()
    values = (checksum, f"sha512-{checksum}")

    for value in values:
        assert find_credential_material(value) is None
        assert scrub_credential_material(value) == value
        assert scrub_text_for_audit(value) == value
        assert scrub_payload_for_audit({"note": value}) == {"note": value}
        assert _redact_sensitive_content(value) == value
        assert _freeze_bounded_evidence({"target": value}, "evidence")["target"] == value
        assert len(compute_sink_effect_target_hash({"target": value})) == 64
        reject_credential_material(value)


def test_a_known_key_format_is_still_found_beside_the_same_words() -> None:
    key = "AK" + "IA" + "".join(secrets.choice(string.ascii_uppercase + "234567") for _ in range(16))
    text = f"The password: {key} is what the field held"

    finding = find_credential_material(text)

    assert finding is not None and finding.category == "token_shape"
    assert key not in str(scrub_credential_material(text))
    assert key not in scrub_text_for_audit(text)
    assert _redact_sensitive_content(text) == "The password: <redacted-sensitive:aws_akia_access_key> is what the field held"
    with pytest.raises(ValueError, match="credential-free"):
        _freeze_bounded_evidence({"target": text}, "evidence")


@pytest.mark.parametrize("header", ["Authorization", "Proxy-Authorization"])
def test_authorization_header_bearer_is_found_and_redacted_by_the_shared_table(header: str) -> None:
    text = header + ":" + " Bearer " + "aB3x" * 10

    finding = find_credential_material(text)

    assert finding is not None
    assert finding.pattern_name == "authorization_bearer"
    assert _redact_sensitive_content(text) == "<redacted-sensitive:authorization_bearer>"


@pytest.mark.parametrize("host", ["example.test", "[::1", "exam]ple.test"])
def test_an_address_with_a_password_stays_hidden_also_when_the_url_parser_rejects_it(host: str) -> None:
    password = secrets.token_hex(8)
    text = f"The request to https://alice:{password}@{host}/x did not work"

    assert find_credential_material(text) is not None
    assert password not in str(scrub_credential_material(text))
    assert password not in _redact_sensitive_content(text)
    assert password not in str(safe_failure_text(text, 2048))


@pytest.mark.parametrize("address", [*(f"{scheme}://alice:" for scheme in DATABASE_ADDRESSES), "redis://:", "rediss://:"])
def test_a_database_address_with_a_password_is_found_and_hidden(address: str) -> None:
    password = secrets.token_hex(8)
    text = f"The step could not reach {address}{password}@db.example.test:6379/0 at noon"

    finding = find_credential_material(text)

    assert finding is not None and finding.category == "credential_url"
    assert scrub_credential_material(text) == REDACTED_CREDENTIAL_TEXT
    assert _redact_sensitive_content(text) == "The step could not reach <redacted-sensitive:credential_url>db.example.test:6379/0 at noon"
    with pytest.raises(ValueError, match="credential-free"):
        _freeze_bounded_evidence({"target": text}, "evidence")


@pytest.mark.parametrize("address", [*(f"{scheme}://alice:" for scheme in DATABASE_ADDRESSES), "redis://:", "rediss://:"])
def test_a_password_in_an_address_inside_json_text_is_found(address: str) -> None:
    password = secrets.token_hex(8)
    text = f'{{"store":"{address}{password}@cache:6379","owner":"ops@example.test"}}'

    finding = find_credential_material(text)

    assert finding is not None and finding.category == "credential_url"
    assert _redact_sensitive_content(text) == '{"store":"<redacted-sensitive:credential_url>cache:6379","owner":"ops@example.test"}'


def test_an_address_without_a_credential_that_the_url_parser_rejects_is_hidden_in_stored_text_only() -> None:
    text = "The request to https://exam]ple.test/x did not work"

    assert find_credential_material(text) is None
    assert scrub_credential_material(text) == REDACTED_CREDENTIAL_TEXT
    assert _redact_sensitive_content(text) == text


def test_a_password_that_breaks_the_address_is_hidden_in_stored_text() -> None:
    password = "[" + secrets.token_hex(4) + "/" + secrets.token_hex(4)
    text = f"The request to https://alice:{password}@example.test/x did not work"

    assert password not in str(scrub_credential_material(text))
    assert password not in str(safe_failure_text(text, 2048))
