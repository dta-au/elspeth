"""Provider error audit text uses only the shared credential authority."""

import time
from datetime import UTC, datetime

import pytest

from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
from elspeth.contracts.credential_material import CREDENTIAL_PATTERNS
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from tests.unit.contracts.test_credential_material import _token_examples


def _stored_error(message: str) -> str:
    call = build_llm_call_record(
        model_requested="provider/model",
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        status=ComposerLLMCallStatus.API_ERROR,
        started_at=datetime.now(UTC),
        started_ns=time.monotonic_ns(),
        temperature=None,
        seed=None,
        response=None,
        error_class="ProviderError",
        error_message=message,
    )
    assert call.error_message is not None
    return call.error_message


@pytest.mark.parametrize(
    "detail",
    [
        "rows=3 failed validation for header customer_id",
        "See https://status.example.test/incidents/42 for updates",
        "Field invoice.longitude.street is missing",
        "bedrock/global.anthropic.claude-sonnet-4-6 rejected the request",
        "bedrock/apac.amazon.nova-micro-v1:0 is unavailable",
        "example-resource.openai.azure.com returned 429",
        "prompt_template=missing required variable",
        "messages.0000.content exceeded the provider limit",
        "request 123e4567-e89b-12d3-a456-426614174000 failed",
        "upstream reset at epoch 1731628800; retry after 4 seconds",
    ],
)
def test_ordinary_provider_error_text_remains_whole(detail: str) -> None:
    """Any restored word/link/dotted heuristic makes this regression set red."""
    assert _stored_error(detail) == detail


@pytest.mark.parametrize(("name", "candidate"), sorted(_token_examples().items()))
def test_every_shared_maker_form_is_hidden_in_provider_error(name: str, candidate: str) -> None:
    registered = {pattern.name for pattern in CREDENTIAL_PATTERNS}
    assert name in registered

    stored = _stored_error(f"Provider detail before {candidate} after")

    assert candidate not in stored
    assert "raw_error_hash=" in stored


@pytest.mark.parametrize(
    "message",
    [
        "-----BEGIN PRIVATE KEY-----\nsynthetic-value\n-----END PRIVATE KEY-----",  # secret-scan: allow-this-line
        "https://synthetic-user:synthetic-pass@example.test/path",
        '{"url":"https://synthetic-user:synthetic-pass@example.test/path"}',
        "postgresql://synthetic-user:synthetic-pass@db.example.test/data",  # secret-scan: allow-this-line
        "https://example.test/path?sig=synthetic-value",
    ],
)
def test_non_token_credential_forms_hide_the_whole_provider_detail(message: str) -> None:
    stored = _stored_error("Provider detail before " + message + " after")

    assert message not in stored
    assert "provider error detail redacted" in stored
    assert "raw_error_hash=" in stored


def test_maker_form_preserves_nonsecret_context_and_is_bounded() -> None:
    candidate = _token_examples()["openai_project_key"]
    stored = _stored_error("ordinary context " + candidate + " " + "x" * 900)

    assert candidate not in stored
    assert stored.startswith("ordinary context <redacted-sensitive:openai_project_key>")
    assert stored.endswith("]")
    assert len(stored) == 512
