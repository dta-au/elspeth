from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from elspeth.contracts import SourceRow
from tests.fixtures.plugins import ListSource


class _SharedContractListSource(ListSource):
    """Reuse one contract as CSV, JSON, and Text sources do for stable fields.

    See csv_source.py, json_source.py, and text_source.py. This models the
    default source path only. With ``snapshot_for_resume`` enabled the engine
    decodes a contract per row (source_snapshot.py), and a JSON source whose
    later rows add fields changes its contract; these pins cover neither.
    """

    def load(self, ctx: Any) -> Iterator[SourceRow]:
        if not self._data:
            return
        yield from self.wrap_rows(self._data[:1])
        contract = self._schema_contract
        assert contract is not None
        for source_row_index, row in enumerate(self._data[1:], start=1):
            yield SourceRow.valid(row, contract=contract, source_row_index=source_row_index)


def cost_source(rows: int, *, blob_ref: str | None = None) -> _SharedContractListSource:
    """Keep the row count and contract lifetime equal across the two cost profiles."""
    data: list[dict[str, Any]] = [{"value": index} for index in range(rows)]
    if blob_ref is not None:
        for row in data:
            row["blob_ref"] = blob_ref
    return _SharedContractListSource(data, on_success="gate_in")
