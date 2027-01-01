from __future__ import annotations

import pickle

import pytest

from elspeth.contracts.known_sent_values import KnownSentValues
from elspeth.contracts.secrets import ResolvedSecret


def test_known_sent_values_has_no_value_bearing_projection() -> None:
    known_text = "invented-contract-key-123456789"
    known = KnownSentValues((known_text,))

    assert known_text not in repr(known)
    assert known_text not in str(known)
    with pytest.raises(TypeError):
        iter(known)
    with pytest.raises(TypeError):
        pickle.dumps(known)
    assert known.replaced_text(f"before {known_text} after") == "before <redacted-secret> after"
    assert known.replaced(f"before {known_text} after".encode()) == b"before <redacted-secret> after"


def test_a_value_that_contains_another_one_is_replaced_whole() -> None:
    inner = "invented-contract-key-123456789"
    both = KnownSentValues((inner,)).combined(KnownSentValues((f"{inner}-longer",)))
    assert both.replaced_text(f"{inner}-longer and {inner}") == "<redacted-secret> and <redacted-secret>"


def test_a_short_value_is_ordinary_text() -> None:
    assert KnownSentValues(("fifteen-bytes-x",)).replaced_text("fifteen-bytes-x stays") == "fifteen-bytes-x stays"


def test_control_resolved_secret_already_has_value_free_text_forms() -> None:
    known_text = "invented-control-key-123456789"
    held = ResolvedSecret(name="INVENTED", value=known_text, scope="user", fingerprint="a" * 64)

    assert known_text not in repr(held)
    assert known_text not in str(held)
