"""A source error can pass through the same bound during live ingest and replay."""

import pytest

from elspeth.engine.orchestrator.quarantine_router import QUARANTINE_ERROR_MAX_CHARS, _bound_quarantine_error


@pytest.mark.parametrize("extra", [0, 1, 79, 80, 979, 500])
def test_bounded_quarantine_error_is_idempotent(extra):
    original = "e" * (QUARANTINE_ERROR_MAX_CHARS + extra)
    bounded = _bound_quarantine_error(original)
    assert _bound_quarantine_error(bounded) == bounded
    if not extra:
        assert bounded == original
        return
    prefix, marker = bounded.split(" [truncated ")
    assert len(bounded) <= QUARANTINE_ERROR_MAX_CHARS
    assert original.startswith(prefix)
    assert marker == f"{len(original) - len(prefix)} chars]"
