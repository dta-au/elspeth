"""Session admission treats a planner call's raw and projected identities as one call."""

import pytest

from elspeth.web.composer.diagnostic_evidence import diagnostic_evidence_identity
from elspeth.web.composer.pipeline_planner import is_durable_tool_call_id

_RAW = "p" * 557
_PROJECTED = diagnostic_evidence_identity("planner-candidate", _RAW)


@pytest.mark.parametrize(
    ("stored", "incoming", "refused"),
    [
        pytest.param(_RAW, _PROJECTED, True, id="raw-then-projected"),
        pytest.param(_PROJECTED, _RAW, True, id="projected-then-raw"),
        pytest.param(_RAW, _RAW, True, id="raw-repeat"),
        pytest.param(_RAW, "fresh-call", False, id="fresh"),
        pytest.param(_RAW, diagnostic_evidence_identity("planner-candidate", "q" * 557), False, id="fresh-projected"),
    ],
)
def test_f5_durable_admission_compares_both_id_forms(stored: str, incoming: str, refused: bool) -> None:
    assert is_durable_tool_call_id(incoming, frozenset({stored})) is refused
