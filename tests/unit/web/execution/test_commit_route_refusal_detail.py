"""A run refused for its database commit settings tells the operator which setting to change."""

import pytest

from elspeth.core.payload_ledger.durability import PayloadDurabilityError, require_postgres_route
from elspeth.web.execution.service import _operator_exc_message


@pytest.mark.parametrize(
    "settings",
    [
        ("on", "off", "on", "", False, False),
        ("off", "off", "remote_write", "", True, False),
        ("on", "off", "remote_write", "", True, True),
    ],
)
def test_run_record_keeps_the_whole_refusal(settings: tuple[object, ...]) -> None:
    """The run record scrubs credentials and cuts at 500 characters. Neither may remove a setting."""
    with pytest.raises(PayloadDurabilityError) as refused:
        require_postgres_route(*settings)
    assert _operator_exc_message(refused.value) == str(refused.value)
