"""Ordinary text passes every consumer of the credential check unchanged.

The check names known credential formats. The words around a value and shapes of
personal data are no part of it, and must not become part of it again.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import time

import pytest

from elspeth.contracts import credential_material as credential_material_module
from elspeth.contracts.credential_material import (
    DEFAULT_CREDENTIAL_TRAVERSAL_POLICY,
    REDACTED_CREDENTIAL_TEXT,
    redact_credential_urls,
    scrub_credential_material,
)
from elspeth.contracts.credential_material import (
    find_credential_material as _find_credential_material,
)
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


def find_credential_material_without_declared_paths(value):
    return _find_credential_material(value, DEFAULT_CREDENTIAL_TRAVERSAL_POLICY)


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
    assert find_credential_material_without_declared_paths(text) is None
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
        assert find_credential_material_without_declared_paths(value) is None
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

    finding = find_credential_material_without_declared_paths(text)

    assert finding is not None and finding.category == "token_shape"
    assert key not in str(scrub_credential_material(text))
    assert key not in scrub_text_for_audit(text)
    assert _redact_sensitive_content(text) == "The password: <redacted-sensitive:aws_akia_access_key> is what the field held"
    with pytest.raises(ValueError, match="credential-free"):
        _freeze_bounded_evidence({"target": text}, "evidence")


@pytest.mark.parametrize("header", ["Authorization", "Proxy-Authorization"])
def test_authorization_header_bearer_is_found_and_redacted_by_the_shared_table(header: str) -> None:
    text = header + ":" + " Bearer " + "aB3x" * 10

    finding = find_credential_material_without_declared_paths(text)

    assert finding is not None
    assert finding.pattern_name == "authorization_bearer"
    assert _redact_sensitive_content(text) == "<redacted-sensitive:authorization_bearer>"


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        ('{"Authorization": "Bearer <token>", "z": 1}', '{"<hidden>", "z": 1}'),
        ('{"Proxy-Authorization": "Bearer <token>", "z": 1}', '{"<hidden>", "z": 1}'),
        ("{'Authorization': 'Bearer <token>', 'z': 1}", "{'<hidden>', 'z': 1}"),
        (r'"{\"Authorization\": \"Bearer <token>\", \"z\": 1}"', r'"{\"<hidden>\", \"z\": 1}"'),
    ],
)
def test_a_quoted_authorization_header_is_redacted_with_its_name(shown: str, expected: str) -> None:
    text = shown.replace("<token>", "aB3xC7dE9fG2hJ5kL8mNpQ4r")
    assert _redact_sensitive_content(text) == expected.replace("<hidden>", "<redacted-sensitive:authorization_bearer>")


def test_authorization_header_match_work_grows_linearly_with_backslash_runs() -> None:
    pattern = next(item.pattern for item in credential_material_module.CREDENTIAL_PATTERNS if item.name == "authorization_bearer")

    def measured_cpu_seconds(size: int) -> float:
        # The best of several runs, so that a busy machine does not decide the ratio.
        runs = []
        for _ in range(7):
            started = time.process_time()
            assert pattern.search("\\" * size) is None
            runs.append(time.process_time() - started)
        return min(runs)

    short_seconds = measured_cpu_seconds(20_000)
    long_seconds = measured_cpu_seconds(40_000)

    assert long_seconds < short_seconds * 3.5, (short_seconds, long_seconds)


@pytest.mark.parametrize("host", ["example.test", "[::1", "exam]ple.test"])
def test_an_address_with_a_password_stays_hidden_also_when_the_url_parser_rejects_it(host: str) -> None:
    password = secrets.token_hex(8)
    text = f"The request to https://alice:{password}@{host}/x did not work"

    assert find_credential_material_without_declared_paths(text) is not None
    assert password not in str(scrub_credential_material(text))
    assert password not in _redact_sensitive_content(text)
    assert password not in str(safe_failure_text(text, 2048))


@pytest.mark.parametrize("address", [*(f"{scheme}://alice:" for scheme in DATABASE_ADDRESSES), "redis://:", "rediss://:"])
def test_a_database_address_with_a_password_is_found_and_hidden(address: str) -> None:
    password = secrets.token_hex(8)
    text = f"The step could not reach {address}{password}@db.example.test:6379/0 at noon"

    finding = find_credential_material_without_declared_paths(text)

    assert finding is not None and finding.category == "credential_url"
    assert scrub_credential_material(text) == REDACTED_CREDENTIAL_TEXT
    assert _redact_sensitive_content(text) == "The step could not reach <redacted-sensitive:credential_url> at noon"
    with pytest.raises(ValueError, match="credential-free"):
        _freeze_bounded_evidence({"target": text}, "evidence")


@pytest.mark.parametrize("address", [*(f"{scheme}://alice:" for scheme in DATABASE_ADDRESSES), "redis://:", "rediss://:"])
def test_a_password_in_an_address_inside_json_text_is_found(address: str) -> None:
    password = secrets.token_hex(8)
    text = f'{{"store":"{address}{password}@cache:6379","owner":"ops@example.test"}}'

    finding = find_credential_material_without_declared_paths(text)

    assert finding is not None and finding.category == "credential_url"
    assert _redact_sensitive_content(text) == '{"store":"<redacted-sensitive:credential_url>","owner":"ops@example.test"}'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "postgresql://reader:invented@db.example.test/app?again=invented",  # secret-scan: allow-this-line
            "<redacted-sensitive:credential_url>",
        ),
        (
            'postgresql://reader:invented@db.example.test/app"tail',  # secret-scan: allow-this-line
            '<redacted-sensitive:credential_url>"tail',
        ),
        (
            'postgresql://reader:invented@db.example.test/app\\"tail',  # secret-scan: allow-this-line
            '<redacted-sensitive:credential_url>\\"tail',
        ),
        (
            "See postgresql://reader:invented@db.example.test/app.)",  # secret-scan: allow-this-line
            "See <redacted-sensitive:credential_url>.)",
        ),
        (
            "See postgresql://reader:invented@db.example.test/app",  # secret-scan: allow-this-line
            "See <redacted-sensitive:credential_url>",
        ),
        (
            "redis://:invented@cache.example.test/0",
            "<redacted-sensitive:credential_url>",
        ),
        (
            "postgresql+psycopg://reader:invented@db.example.test/app",
            "<redacted-sensitive:credential_url>",
        ),
        (
            "First postgresql://reader:invented@db.example.test/a then redis://:invented@cache.example.test/0.",  # secret-scan: allow-this-line
            "First <redacted-sensitive:credential_url> then <redacted-sensitive:credential_url>.",
        ),
        ("postgresql://reader:invented@", "<redacted-sensitive:credential_url>"),  # secret-scan: allow-this-line
        ("redis://:invented@", "<redacted-sensitive:credential_url>"),
        ("postgresql://reader:in'vented@db.example.test/app", "<redacted-sensitive:credential_url>"),  # secret-scan: allow-this-line
        ("postgresql://reader:in<vented@db.example.test/app", "<redacted-sensitive:credential_url>"),  # secret-scan: allow-this-line
        ("postgresql://reader:in>vented@db.example.test/app", "<redacted-sensitive:credential_url>"),  # secret-scan: allow-this-line
        (
            "postgresql://a:b@h1,postgresql://c:Kiwi'Plum7@h2/x",  # secret-scan: allow-this-line
            "<redacted-sensitive:credential_url>,<redacted-sensitive:credential_url>",
        ),
        (
            "redis://:Pear1@h1;redis://:Kiwi<Plum7@h2",
            "<redacted-sensitive:credential_url>;<redacted-sensitive:credential_url>",
        ),
    ],
)
def test_database_credential_address_redaction_covers_the_complete_address(text: str, expected: str) -> None:
    assert redact_credential_urls(text) == expected


@pytest.mark.parametrize("ending", (".", ",", ";", ":", "!", "?", ")", "]", "}", "\\"))
def test_database_credential_address_redaction_keeps_trailing_sentence_text(ending: str) -> None:
    address = "postgresql://reader:invented@db.example.test/app"  # secret-scan: allow-this-line

    assert redact_credential_urls(address + ending) == "<redacted-sensitive:credential_url>" + ending


def test_database_credential_address_redaction_work_grows_linearly_for_a_long_near_miss() -> None:
    def measured_cpu_seconds(size: int) -> float:
        runs = []
        for _ in range(7):
            candidate = "postgresql://reader:" + "a" * size
            started = time.process_time()
            assert redact_credential_urls(candidate) == candidate
            runs.append(time.process_time() - started)
        return min(runs)

    short_seconds = measured_cpu_seconds(100_000)
    long_seconds = measured_cpu_seconds(200_000)

    assert long_seconds < short_seconds * 3.5, (short_seconds, long_seconds)


@pytest.mark.parametrize(
    "address",
    [
        "https://exam]ple.test/x",
        "https://[::1/pkg@1.2.3",
        "https://[your-host]:443/@user",
        "https://[::1/x:foo",
        "https://[broken.example/path@version",
    ],
)
def test_an_address_without_a_credential_that_the_url_parser_rejects_stays_readable_everywhere(address: str) -> None:
    text = f"The request to {address} did not work"

    assert find_credential_material_without_declared_paths(text) is None
    assert scrub_credential_material(text) == text
    assert _redact_sensitive_content(text) == text
    assert safe_failure_text(text, 2048) == text


@pytest.mark.parametrize("separator", ["/", "?", "#"])
def test_a_password_that_breaks_the_address_is_hidden_in_stored_text(separator: str) -> None:
    password = "[" + secrets.token_hex(4) + separator + secrets.token_hex(4)
    text = f"The request to https://alice:{password}@example.test/x did not work"

    assert password not in str(scrub_credential_material(text))
    assert password not in str(safe_failure_text(text, 2048))


@pytest.mark.parametrize(
    "password",
    [
        "[abcd",
        "ab]cd",
        "[ab/cd",
        "[ab?cd",
        "[ab#cd",
        "[ab@cd",
        "[ab:cd",
    ],
)
def test_a_rejected_address_password_is_hidden_by_every_text_projection(password: str) -> None:
    text = f"Before https://alice:{password}@example.test/x after"

    assert password not in str(scrub_credential_material(text))
    assert password not in _redact_sensitive_content(text)
    assert password not in str(safe_failure_text(text, 2048))


def test_rejected_address_passwords_are_hidden_inside_json_and_twice_encoded_json() -> None:
    address = "https://alice:[ab/cd@example.test/x"
    document = {"url": address, "after": "kept"}
    json_text = json.dumps(document)
    nested_json_text = json.dumps(json_text)

    redacted_json = _redact_sensitive_content(json_text)
    redacted_nested_json = _redact_sensitive_content(nested_json_text)

    assert json.loads(redacted_json) == {"url": "<redacted-sensitive:credential_url>", "after": "kept"}
    assert json.loads(json.loads(redacted_nested_json)) == {"url": "<redacted-sensitive:credential_url>", "after": "kept"}


def test_two_rejected_address_passwords_are_hidden_in_one_text() -> None:
    first = "https://alice:[ab/cd@example.test/x"
    second = "https://bob:[ef#gh@example.test/y"
    text = f"First {first}; second {second}."

    redacted = _redact_sensitive_content(text)

    assert first not in redacted
    assert second not in redacted
    assert redacted.count("<redacted-sensitive:credential_url>") == 2
    assert scrub_credential_material(text) == REDACTED_CREDENTIAL_TEXT


def test_ipv6_address_password_remains_hidden_by_every_text_projection() -> None:
    password = secrets.token_hex(8)
    text = f"Before https://alice:{password}@[::1]/x after"

    assert find_credential_material_without_declared_paths(text) is not None
    assert password not in str(scrub_credential_material(text))
    assert password not in _redact_sensitive_content(text)
    assert password not in str(safe_failure_text(text, 2048))


def test_ambiguous_rejected_addresses_are_not_refused() -> None:
    for address in ("https://host:[port]/path@version", "https://example.org:[PORT]/users/@me"):
        assert find_credential_material_without_declared_paths(address) is None


def test_rejected_address_match_work_grows_with_input_length(monkeypatch: pytest.MonkeyPatch) -> None:
    real_matcher = credential_material_module._UNPARSED_URL_LOGIN_RE

    class CountingMatcher:
        def __init__(self) -> None:
            self.calls = 0
            self.characters = 0

        def match(self, value: str) -> object:
            self.calls += 1
            self.characters += len(value)
            return real_matcher.match(value)

    matcher = CountingMatcher()
    monkeypatch.setattr(credential_material_module, "_UNPARSED_URL_LOGIN_RE", matcher)
    short = "https://a:[" + "x" * 100_000
    long = short + "x" * len(short)

    assert credential_material_module._scrubs_text(short) is False
    short_work = (matcher.calls, matcher.characters)
    matcher.calls = 0
    matcher.characters = 0
    assert credential_material_module._scrubs_text(long) is False

    assert short_work == (1, len(short))
    assert (matcher.calls, matcher.characters) == (1, len(long))
    assert len(long) == 2 * len(short)
