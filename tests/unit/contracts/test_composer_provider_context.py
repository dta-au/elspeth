"""Constructor admission for private provider context receipts."""

import pytest

from elspeth.contracts.composer_provider_context import PrivateProviderContext


def test_retained_provider_context_requires_no_reasons() -> None:
    assert PrivateProviderContext(disposition="retained", canonical="{}").canonical == "{}"


def test_filtered_provider_context_requires_content_and_reasons() -> None:
    context = PrivateProviderContext(disposition="filtered", canonical="{}", reasons=("recognized_credential",))

    assert context.canonical == "{}"
    assert context.reasons == ("recognized_credential",)

    with pytest.raises(TypeError, match="content is invalid"):
        PrivateProviderContext(disposition="filtered", canonical="{}")


@pytest.mark.parametrize(
    "reason", ["bounds", "unsupported", "malformed_json", "duplicate_keys", "credential_field", "recognized_credential"]
)
def test_unavailable_provider_context_preserves_each_reason(reason) -> None:
    context = PrivateProviderContext(disposition="unavailable", canonical=None, reasons=(reason,))
    assert context.reasons == (reason,)


@pytest.mark.parametrize(
    ("disposition", "reason", "message"),
    [("unlisted", "bounds", "disposition is invalid"), ("unavailable", "unlisted", "reasons are invalid")],
)
def test_provider_context_refuses_unknown_disposition_or_reason(disposition, reason, message: str) -> None:
    with pytest.raises(TypeError, match=message):
        PrivateProviderContext(disposition=disposition, canonical=None, reasons=(reason,))
