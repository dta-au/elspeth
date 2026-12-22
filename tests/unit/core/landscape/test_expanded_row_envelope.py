"""An expanded row read back from its stored bytes is the row the transform returned."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.landscape.data_flow.tokens import _TokenEnvelope

_CONTRACT = SchemaContract(
    mode="OBSERVED",
    fields=(FieldContract(normalized_name="amount", original_name="Amount", python_type=object, required=True, source="inferred"),),
    locked=True,
)

_ROW: dict[str, Any] = {
    "amount": Decimal("10.500"),
    "at": datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC),
    "day": date(2026, 1, 2),
    "count": 2**63,
    "ratio": 0.1,
    "flag": True,
    "nothing": None,
    "text": "snowman \u2603 \U0001f600",
    "nested": {"items": [1, {"d": Decimal("0.1")}, None]},
}


def test_a_stored_row_reads_back_with_its_types_and_contract() -> None:
    written = _TokenEnvelope.encode(_ROW, _CONTRACT)

    read = _TokenEnvelope.decode(written.content, digest=written.digest, token_id="t-1")

    assert read.row.to_dict() == _ROW
    assert {key: type(value) for key, value in read.row.to_dict().items()} == {key: type(value) for key, value in _ROW.items()}
    assert str(read.row["amount"]) == "10.500"
    assert read.row.contract == _CONTRACT
    assert (read.content, read.digest) == (written.content, written.digest)
    # Encoding what was read gives the same bytes, so the replayed expansion matches its committed children.
    again = _TokenEnvelope.encode(read.row.to_dict(), read.row.contract)
    assert (again.content, again.digest) == (written.content, written.digest)


@pytest.mark.parametrize(
    "stored",
    [
        {"data": {}},
        {"data": {}, "contract": {}, "extra": 1},
        [],
        {"data": [], "contract": _CONTRACT.to_checkpoint_format()},
        {"data": {}, "contract": None},
    ],
    ids=["no-contract", "extra-key", "not-a-dict", "data-not-a-dict", "contract-not-a-dict"],
)
def test_bytes_no_expansion_wrote_are_refused(stored: Any) -> None:
    content = checkpoint_dumps(stored).encode()
    with pytest.raises(AuditIntegrityError, match="t-1"):
        _TokenEnvelope.decode(content, digest=sha256(content).hexdigest(), token_id="t-1")


def test_bytes_that_do_not_match_their_address_are_refused() -> None:
    written = _TokenEnvelope.encode(_ROW, _CONTRACT)
    with pytest.raises(AuditIntegrityError, match="content address"):
        _TokenEnvelope.decode(written.content + b" ", digest=written.digest, token_id="t-1")
