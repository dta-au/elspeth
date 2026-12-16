"""Tests for SourceRow with SchemaContract integration."""

import inspect
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.testing import make_field

_HEADER_FIELDS = (make_field("id", original_name="Customer ID", nullable=True),)
_HEADERS = SchemaContract(mode="OBSERVED", fields=_HEADER_FIELDS)


@pytest.mark.parametrize(
    ("row", "headers", "error", "message"),
    [
        (MappingProxyType({"id": "bad"}), _HEADERS, ValueError, "dict"),
        ({"id": "bad"}, SimpleNamespace(mode="OBSERVED", fields=_HEADER_FIELDS, locked=False), TypeError, "SchemaContract"),
        ({"id": "bad"}, SchemaContract(mode="OBSERVED", fields=()), ValueError, "empty"),
    ],
    ids=["raw-wrapped-mapping", "lookalike-contract", "empty-contract"],
)
def test_quarantine_refuses_unusable_header_metadata(row: object, headers: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=message):
        SourceRow.quarantined(row, "invalid", "quarantine", source_row_index=0, header_contract=headers)


def test_quarantine_preserves_usable_headers_and_accepts_raw_rows_without_them() -> None:
    rejected = SourceRow.quarantined({"id": "bad"}, "invalid", "quarantine", source_row_index=0, header_contract=_HEADERS)
    assert rejected.quarantine_header_contract is _HEADERS
    raw = SourceRow.quarantined(42, "invalid", "quarantine", source_row_index=1)
    assert raw.quarantine_header_contract is None
    assert raw.row == 42


class TestSourceRowContractInvariant:
    """Valid SourceRow must have a contract — catches bugs at construction, not tokenization."""

    @pytest.fixture
    def sample_contract(self) -> SchemaContract:
        """Sample locked contract."""
        return SchemaContract(
            mode="FIXED",
            fields=(
                make_field("id", int, original_name="ID", required=True, source="declared"),
                make_field("name", str, original_name="Name", required=True, source="declared"),
            ),
            locked=True,
        )

    def test_valid_signature_requires_contract_without_default(self) -> None:
        """SourceRow.valid() should mechanically require contract at the API boundary."""
        contract_param = inspect.signature(SourceRow.valid).parameters["contract"]

        assert contract_param.kind is inspect.Parameter.KEYWORD_ONLY
        assert contract_param.default is inspect.Parameter.empty

    def test_valid_signature_requires_source_row_index_without_default(self) -> None:
        """SourceRow.valid() should require source-authored row identity at the API boundary."""
        source_row_index_param = inspect.signature(SourceRow.valid).parameters["source_row_index"]

        assert source_row_index_param.kind is inspect.Parameter.KEYWORD_ONLY
        assert source_row_index_param.default is inspect.Parameter.empty

    def test_quarantined_signature_requires_source_row_index_without_default(self) -> None:
        """SourceRow.quarantined() should require source-authored row identity at the API boundary."""
        source_row_index_param = inspect.signature(SourceRow.quarantined).parameters["source_row_index"]

        assert source_row_index_param.kind is inspect.Parameter.KEYWORD_ONLY
        assert source_row_index_param.default is inspect.Parameter.empty

    def test_non_quarantined_row_rejects_missing_contract_at_construction(self) -> None:
        """The construction guard rejects contract=None before tokenization."""
        with pytest.raises(ValueError, match=r"^Valid SourceRow must have a contract\."):
            SourceRow(row={"id": 1}, is_quarantined=False, contract=None, source_row_index=0)

    def test_valid_row_rejects_missing_source_row_index_at_construction(self, sample_contract: SchemaContract) -> None:
        """The construction guard rejects a valid row with no source-authored index."""
        with pytest.raises(ValueError, match=r"^Valid SourceRow must have source_row_index\."):
            SourceRow(row={"id": 1, "name": "a"}, is_quarantined=False, contract=sample_contract, source_row_index=None)

    def test_quarantined_row_rejects_missing_source_row_index_at_construction(self) -> None:
        """The construction guard rejects a quarantined row with no source-authored index."""
        with pytest.raises(ValueError, match=r"^Quarantined SourceRow must have source_row_index\."):
            SourceRow(
                row={"id": "bad"},
                is_quarantined=True,
                quarantine_error="invalid",
                quarantine_destination="quarantine",
                source_row_index=None,
            )

    def test_valid_with_contract(self, sample_contract: SchemaContract) -> None:
        """SourceRow.valid() with contract succeeds and carries the contract reference."""
        row_data = {"id": 1, "name": "Alice"}
        source_row = SourceRow.valid(row_data, contract=sample_contract, source_row_index=42)

        assert source_row.is_quarantined is False
        assert source_row.contract is sample_contract
        assert source_row.source_row_index == 42

    def test_quarantined_no_contract(self) -> None:
        """Quarantined rows don't carry contracts (they failed validation)."""
        source_row = SourceRow.quarantined(
            row={"bad": "data"},
            error="validation failed",
            destination="quarantine",
            source_row_index=0,
        )

        assert source_row.is_quarantined
        assert source_row.contract is None

    @pytest.mark.parametrize("error", ["", "   "])
    def test_quarantined_requires_non_empty_error(self, error: str) -> None:
        """Quarantined rows must carry a real plugin-authored failure reason."""
        with pytest.raises(ValueError, match="quarantine_error must be non-empty"):
            SourceRow.quarantined(
                row={"bad": "data"},
                error=error,
                destination="quarantine",
                source_row_index=0,
            )

    def test_quarantined_without_source_row_index_raises(self) -> None:
        """SourceRow.quarantined() without source_row_index raises TypeError."""
        with pytest.raises(TypeError, match="source_row_index"):
            SourceRow.quarantined(
                row={"bad": "data"},
                error="validation failed",
                destination="quarantine",
            )  # type: ignore[call-arg]

    def test_to_pipeline_row(self, sample_contract: SchemaContract) -> None:
        """SourceRow can convert to PipelineRow."""
        row_data = {"id": 1, "name": "Alice"}
        source_row = SourceRow.valid(row_data, contract=sample_contract, source_row_index=42)

        pipeline_row = source_row.to_pipeline_row()

        assert isinstance(pipeline_row, PipelineRow)
        assert pipeline_row["id"] == 1
        assert pipeline_row["name"] == "Alice"

    def test_to_pipeline_row_raises_if_quarantined(self) -> None:
        """to_pipeline_row() raises for quarantined rows."""
        source_row = SourceRow.quarantined(
            row={"bad": "data"},
            error="failed",
            destination="quarantine",
            source_row_index=0,
        )

        with pytest.raises(ValueError, match="quarantined"):
            source_row.to_pipeline_row()
