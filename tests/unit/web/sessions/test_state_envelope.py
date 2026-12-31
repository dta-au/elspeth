"""Current session column envelopes round-trip without normalization."""

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.state_envelope import envelope_state_column, unwrap_state_column


@pytest.mark.parametrize("data", [[], {}, "", 0, False, {"primary": {"options": {"enabled": False}}}])
def test_state_column_preserves_current_payload(data: object) -> None:
    envelope = envelope_state_column(data)
    assert envelope == {"_version": 1, "data": data}
    restored = unwrap_state_column(envelope)
    assert type(restored) is type(data)
    assert restored == data


def test_empty_state_column_is_bare_null() -> None:
    assert envelope_state_column(None) is None
    assert unwrap_state_column(None) is None


@pytest.mark.parametrize(
    "value",
    [
        pytest.param([], id="array"),
        pytest.param({"data": []}, id="missing-version"),
        pytest.param({"_version": 1}, id="missing-data"),
        pytest.param({"_version": 1, "data": [], "extra": None}, id="extra-field"),
        pytest.param({"_version": True, "data": []}, id="boolean-version"),
        pytest.param({"_version": 1.0, "data": []}, id="float-version"),
        pytest.param({"_version": "1", "data": []}, id="string-version"),
        pytest.param({"_version": 0, "data": []}, id="zero-version"),
        pytest.param({"_version": 2, "data": []}, id="different-version"),
        pytest.param({"_version": 1, "data": None}, id="wrapped-null"),
    ],
)
def test_state_column_rejects_noncanonical_envelope(value: object) -> None:
    with pytest.raises(AuditIntegrityError, match="Saved composition state column has"):
        unwrap_state_column(value)
