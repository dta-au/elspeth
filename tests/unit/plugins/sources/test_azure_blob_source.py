"""Tests for Azure Blob Storage source plugin."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from azure.core.exceptions import AzureError, HttpResponseError

from elspeth.contracts import CallStatus
from elspeth.contracts.configured_address import CONFIGURED_ADDRESS_ERROR
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from tests.fixtures.factories import make_operation_context
from tests.helpers.source_rows import rows_until_cut_short

# Shared constants
FAKE_CONN_STRING = "DefaultEndpointsProtocol=https;AccountName=fake;AccountKey=ZmFrZQ==;EndpointSuffix=core.windows.net"
DYNAMIC_SCHEMA: dict[str, Any] = {"mode": "observed"}
FIXED_SCHEMA: dict[str, Any] = {
    "mode": "fixed",
    "fields": ["id: int", "name: str", "value: float"],
}
FLEXIBLE_SCHEMA: dict[str, Any] = {
    "mode": "flexible",
    "fields": ["id: int"],
}
QUARANTINE_SINK = "quarantine"
PATCH_AUTH = "elspeth.plugins.infrastructure.azure_auth.AzureAuthConfig.create_blob_service_client"

ACCOUNT_URL = "https://fakestorage.blob.core.windows.net"


@dataclass(frozen=True, slots=True)
class _RecordedCall:
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


class _CallRecorder:
    """Minimal callable fake exposing the call assertions used in this file."""

    def __init__(self, return_value: Any = None, side_effect: BaseException | None = None) -> None:
        self.return_value = return_value
        self.side_effect = side_effect
        self.call_args_list: list[_RecordedCall] = []

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_args_list.append(_RecordedCall(args=args, kwargs=dict(kwargs)))
        if self.side_effect is not None:
            raise self.side_effect
        return self.return_value

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    @property
    def call_args(self) -> _RecordedCall:
        return self.call_args_list[-1]

    def assert_called_once(self) -> None:
        if self.call_count != 1:
            raise AssertionError(f"Expected 1 call, got {self.call_count}")


@dataclass(slots=True)
class _SourceContextFake:
    run_id: str = "test-run"
    node_id: str | None = "source"
    operation_id: str | None = "operation-001"
    call_mode_session: Any = None
    landscape: Any = None
    telemetry_emit: _CallRecorder = field(default_factory=_CallRecorder)
    record_call: _CallRecorder = field(default_factory=_CallRecorder)
    record_validation_error: _CallRecorder = field(default_factory=_CallRecorder)


@dataclass(slots=True)
class _BlobDownloadFake:
    data: object
    offset: int = 0

    def read(self, size: int) -> object:
        if type(self.data) is not bytes:
            return self.data
        chunk = self.data[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk


@dataclass(slots=True)
class _BlobClientFake:
    data: object = b""
    download_error: BaseException | None = None
    closed: int = 0

    def download_blob(self) -> _BlobDownloadFake:
        if self.download_error is not None:
            raise self.download_error
        return _BlobDownloadFake(self.data)

    def close(self) -> None:
        self.closed += 1


@dataclass(slots=True)
class _BlobContainerClientFake:
    blob_client: _BlobClientFake

    def get_blob_client(self, _blob_path: str) -> _BlobClientFake:
        return self.blob_client


@dataclass(slots=True)
class _BlobServiceClientFake:
    container_client: _BlobContainerClientFake

    def get_container_client(self, _container: str) -> _BlobContainerClientFake:
        return self.container_client

    def close(self) -> None:
        """The real service client is closed by source teardown."""


def _fake_blob_service(data: object = b"", *, download_error: BaseException | None = None) -> _BlobServiceClientFake:
    return _BlobServiceClientFake(_BlobContainerClientFake(_BlobClientFake(data=data, download_error=download_error)))


def _base_config(**overrides: Any) -> dict[str, Any]:
    """Build a minimal valid config with connection_string auth."""
    config: dict[str, Any] = {
        "connection_string": FAKE_CONN_STRING,
        "container": "test-container",
        "blob_path": "data/input.csv",
        "schema": DYNAMIC_SCHEMA,
        "on_validation_failure": QUARANTINE_SINK,
    }
    config.update(overrides)
    return config


def _make_source(config: dict[str, Any]) -> Any:
    """Create AzureBlobSource; Azure clients are created lazily during load()."""
    from elspeth.plugins.sources.azure_blob_source import AzureBlobSource

    return AzureBlobSource(config)


# ---------------------------------------------------------------------------
# Task 1: Config Validation
# ---------------------------------------------------------------------------


class TestAzureBlobSourceConfig:
    """Config validation tests -- no Azure SDK calls needed."""

    def test_connection_string_auth(self) -> None:
        """Connection string config sets name and output_schema."""
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSource

        source = AzureBlobSource(_base_config())

        assert source.name == "azure_blob"
        assert source.output_schema is not None

    def test_sas_token_auth(self) -> None:
        """SAS token auth method accepted."""
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSource

        cfg = _base_config(
            connection_string=None,
            sas_token="sv=2021-06-08&ss=b",
            account_url=ACCOUNT_URL,
        )
        source = AzureBlobSource(cfg)

        assert source._auth_config.auth_method == "sas_token"

    def test_managed_identity_auth(self) -> None:
        """Managed identity auth method accepted."""
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSource

        cfg = _base_config(
            connection_string=None,
            use_managed_identity=True,
            account_url=ACCOUNT_URL,
        )
        source = AzureBlobSource(cfg)

        assert source._auth_config.auth_method == "managed_identity"

    def test_service_principal_auth(self) -> None:
        """Service principal auth method accepted."""
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSource

        cfg = _base_config(
            connection_string=None,
            tenant_id="tid",
            client_id="cid",
            client_secret="csec",
            account_url=ACCOUNT_URL,
        )
        source = AzureBlobSource(cfg)

        assert source._auth_config.auth_method == "service_principal"

    def test_no_auth_raises(self) -> None:
        """No auth method configured raises PluginConfigError."""
        cfg = _base_config(connection_string=None)
        with pytest.raises(PluginConfigError, match="authentication"):
            _make_source(cfg)

    def test_multiple_auth_raises(self) -> None:
        """Multiple auth methods configured raises PluginConfigError."""
        cfg = _base_config(
            sas_token="sv=2021",
            account_url=ACCOUNT_URL,
        )
        with pytest.raises(PluginConfigError, match="Multiple"):
            _make_source(cfg)

    def test_empty_container_raises(self) -> None:
        """Empty container raises PluginConfigError."""
        cfg = _base_config(container="")
        with pytest.raises(PluginConfigError, match="container"):
            _make_source(cfg)

    @pytest.mark.parametrize("container", ["<OPERATOR_REQUIRED>", "operator required", "operator_required"])
    def test_placeholder_container_raises(self, container: str) -> None:
        cfg = _base_config(container=container)
        with pytest.raises(PluginConfigError, match="placeholder"):
            _make_source(cfg)

    @pytest.mark.parametrize("container", ["todo", "unknown", "unset", "required"])
    def test_plain_placeholder_words_can_be_container_names(self, container: str) -> None:
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig

        cfg = AzureBlobSourceConfig.from_dict(_base_config(container=container))
        assert cfg.container == container

    def test_empty_blob_path_raises(self) -> None:
        """Empty blob_path raises PluginConfigError."""
        cfg = _base_config(blob_path="")
        with pytest.raises(PluginConfigError, match="blob_path"):
            _make_source(cfg)

    @pytest.mark.parametrize("blob_path", ["<OPERATOR_REQUIRED>", "operator required", "operator_required"])
    def test_placeholder_blob_path_raises(self, blob_path: str) -> None:
        cfg = _base_config(blob_path=blob_path)
        with pytest.raises(PluginConfigError, match="placeholder"):
            _make_source(cfg)

    @pytest.mark.parametrize("blob_path", ["todo", "unknown", "unset", "required"])
    def test_plain_placeholder_words_can_be_blob_paths(self, blob_path: str) -> None:
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig

        cfg = AzureBlobSourceConfig.from_dict(_base_config(blob_path=blob_path))
        assert cfg.blob_path == blob_path

    def test_columns_rejected_for_json(self) -> None:
        """columns option rejected for JSON format."""
        cfg = _base_config(format="json", columns=["a", "b"])
        with pytest.raises(PluginConfigError, match="columns"):
            _make_source(cfg)

    def test_columns_with_has_header_raises(self) -> None:
        """columns with has_header=True raises PluginConfigError."""
        cfg = _base_config(
            columns=["a", "b"],
            csv_options={"has_header": True},
        )
        with pytest.raises(PluginConfigError, match="has_header"):
            _make_source(cfg)

    def test_csv_delimiter_must_be_single_char(self) -> None:
        """Multi-char delimiter raises PluginConfigError."""
        cfg = _base_config(csv_options={"delimiter": "||"})
        with pytest.raises(PluginConfigError, match="delimiter"):
            _make_source(cfg)

    def test_invalid_encoding_raises(self) -> None:
        """Unknown encoding raises PluginConfigError."""
        cfg = _base_config(csv_options={"encoding": "bogus-999"})
        with pytest.raises(PluginConfigError, match="encoding"):
            _make_source(cfg)

    def test_fixed_schema_creates_locked_contract_for_json(self) -> None:
        """Fixed schema for JSON creates a locked contract immediately."""
        source = _make_source(_base_config(format="json", schema=FIXED_SCHEMA))
        contract = source.get_schema_contract()
        assert contract is not None
        assert contract.locked is True

    def test_observed_schema_defers_contract_builder_until_json_field_resolution(self) -> None:
        """Observed JSON defers contract builder until first-row field resolution."""
        source = _make_source(_base_config(format="json", schema=DYNAMIC_SCHEMA))
        assert source.get_schema_contract() is None
        assert source._contract_builder is None

    def test_csv_defers_contract_until_load(self) -> None:
        """CSV format defers contract creation until load() (needs field resolution)."""
        source = _make_source(_base_config(format="csv", schema=DYNAMIC_SCHEMA))
        assert source._contract_builder is None  # Created in load()


# ---------------------------------------------------------------------------
# Task 2: CSV Loading
# ---------------------------------------------------------------------------


class TestAzureBlobSourceCSV:
    """CSV loading from Azure Blob -- mocked Azure SDK."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    def test_load_csv_with_headers(self, ctx: PluginContext) -> None:
        """Load 3-row CSV with headers, verify dict contents."""
        csv_bytes = b"id,name,value\n1,alice,100\n2,bob,200\n3,carol,300\n"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 3
        assert rows[0].is_quarantined is False
        assert rows[0].row == {"id": "1", "name": "alice", "value": "100"}
        assert rows[1].row["name"] == "bob"
        assert rows[2].row["value"] == "300"

    def test_header_normalization_collision_quarantined_not_crash(self, ctx: PluginContext) -> None:
        """External CSV header collision in a blob is Tier-3 bad data: quarantined, not crashed.

        ``"User ID"`` and ``"user-id"`` both normalize to ``user_id``. Like the local CSV
        source, the blob source records the parse-level failure and quarantines a single
        header row rather than raising an uncaught ValueError that aborts the run.
        """
        csv_bytes = b"User ID,user-id,data\n1,2,3\n"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        # The reason is shown to the user, so it holds no column name; the evidence does.
        assert rows[0].quarantine_error == "the CSV header at line 1 gives two columns the same name, or a column no usable name"
        assert "collision" in rows[0].row["__header_error__"].lower()

    def test_custom_delimiter(self, ctx: PluginContext) -> None:
        """CSV with semicolon delimiter."""
        csv_bytes = b"id;name\n1;alice\n"
        source = _make_source(_base_config(csv_options={"delimiter": ";"}))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].row["name"] == "alice"

    def test_latin1_encoding(self, ctx: PluginContext) -> None:
        """CSV with latin-1 encoding."""
        csv_bytes = b"id,name\n1,caf\xe9\n"
        source = _make_source(_base_config(csv_options={"encoding": "latin-1"}))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].row["name"] == "caf\u00e9"

    def test_headerless_with_explicit_columns(self, ctx: PluginContext) -> None:
        """Headerless CSV with explicit columns config."""
        csv_bytes = b"1,alice,100\n2,bob,200\n"
        source = _make_source(
            _base_config(
                columns=["id", "name", "value"],
                csv_options={"has_header": False},
            )
        )

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].row == {"id": "1", "name": "alice", "value": "100"}

    def test_headerless_no_columns_no_schema_rejected_at_config(self) -> None:
        """B4.4: headerless CSV with no columns and no schema fields must be rejected at
        config time, not silently generate non-identifier numeric field names ("0","1",...).

        "0".isidentifier() is False -- numeric names break the all-fields-are-valid-
        Python-identifiers source-boundary invariant, violate validate_field_names
        everywhere, and skip field-resolution audit recording entirely.

        Option B (fail-fast): mirror csv_source which structurally requires 'columns'
        for headerless mode and has no numeric-name fallback.
        """
        cfg = _base_config(csv_options={"has_header": False})
        with pytest.raises(PluginConfigError, match="columns"):
            _make_source(cfg)

    def test_column_count_mismatch_quarantines_row(self, ctx: PluginContext) -> None:
        """Column count mismatch quarantines individual row, continues processing."""
        csv_bytes = b"id,name,value\n1,alice,100\n2,bob\n3,carol,300\n"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        # 3 total rows: 2 valid + 1 quarantined
        assert len(rows) == 3
        valid = [r for r in rows if not r.is_quarantined]
        quarantined = [r for r in rows if r.is_quarantined]
        assert len(valid) == 2
        assert len(quarantined) == 1
        assert "expected" in quarantined[0].quarantine_error
        assert quarantined[0].quarantine_destination == QUARANTINE_SINK

    def test_malformed_quote_quarantined_not_silently_coerced(self, ctx: PluginContext) -> None:
        """A row with broken quoting is quarantined with an audit record, never coerced.

        ``4,"bad"quote,6`` has data after a closing quote. Without strict=True the
        csv module silently merges it into ``badquote`` — a 3-field row whose count
        still matches, so it passed through as valid with NO quarantine and NO audit
        record (silent Tier-3 coercion). strict=True makes it raise csv.Error at the
        source boundary so the existing handler quarantines it (plugins review C1).
        Rows parsed before the fault survive; processing then stops because csv.Error
        leaves the parser state untrustworthy (matching CSVSource).
        """
        csv_bytes = b'id,name,value\n1,alice,100\n4,"bad"quote,6\n7,carol,300\n'
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        valid = [r for r in rows if not r.is_quarantined]
        quarantined = [r for r in rows if r.is_quarantined]

        # The malformed-quote row is quarantined with an audit record, not coerced.
        assert len(quarantined) == 1
        assert "csv parse error" in quarantined[0].quarantine_error.lower()
        assert quarantined[0].quarantine_destination == QUARANTINE_SINK
        # The clean row before the fault survives; none carries the coerced value.
        assert any(r.row.get("name") == "alice" for r in valid)
        assert all(r.row.get("name") != "badquote" for r in valid)

    def test_empty_file_quarantines(self, ctx: PluginContext) -> None:
        """Empty CSV file quarantines (no header row)."""
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(b"")):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "empty" in rows[0].quarantine_error.lower()

    def test_unicode_decode_error_quarantines(self, ctx: PluginContext) -> None:
        """Encoding error quarantines the entire file."""
        # Invalid UTF-8 bytes
        bad_bytes = b"\xff\xfe\x00\x01"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(bad_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "decode" in rows[0].quarantine_error.lower()

    def test_discard_mode_suppresses_quarantine_yield(self, ctx: PluginContext) -> None:
        """on_validation_failure='discard' suppresses quarantine row yield."""
        csv_bytes = b"id,name\n1,alice\n2\n3,carol\n"
        source = _make_source(_base_config(on_validation_failure="discard"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        # Only valid rows yielded; quarantined row discarded
        assert all(not r.is_quarantined for r in rows)
        assert len(rows) == 2

    def test_blank_lines_skipped(self, ctx: PluginContext) -> None:
        """Blank lines in CSV are skipped."""
        csv_bytes = b"id,name\n1,alice\n\n2,bob\n"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        valid = [r for r in rows if not r.is_quarantined]
        assert len(valid) == 2

    def test_field_mapping(self, ctx: PluginContext) -> None:
        """field_mapping overrides normalized header names."""
        csv_bytes = b"ID,Full Name\n1,Alice\n"
        source = _make_source(_base_config(field_mapping={"full_name": "display_name"}))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert "display_name" in rows[0].row

    def test_close_nulls_client(self, ctx: PluginContext) -> None:
        """close() releases the owned blob client and clears it."""
        source = _make_source(_base_config())
        client = _BlobClientFake()
        source._blob_client = client
        source.close()
        assert source._blob_client is None
        assert client.closed == 1
        source.close()
        assert client.closed == 1

    def test_close_idempotent(self, ctx: PluginContext) -> None:
        """close() can be called multiple times without error."""
        source = _make_source(_base_config())
        source.close()
        source.close()  # Should not raise


# ---------------------------------------------------------------------------
# Task 3: JSON Array Loading
# ---------------------------------------------------------------------------


class TestAzureBlobSourceJSON:
    """JSON array loading."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    def test_load_json_array(self, ctx: PluginContext) -> None:
        """Load 2-row JSON array."""
        data = [{"id": 1, "name": "alice"}, {"id": 2, "name": "bob"}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].is_quarantined is False
        assert rows[0].row == {"id": 1, "name": "alice"}
        assert rows[1].row["name"] == "bob"

    def test_data_key_extraction(self, ctx: PluginContext) -> None:
        """data_key extracts nested array from JSON object."""
        data = {"meta": {}, "results": [{"id": 1}, {"id": 2}]}
        blob_bytes = json.dumps(data).encode()
        source = _make_source(
            _base_config(
                format="json",
                json_options={"data_key": "results"},
            )
        )

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].row == {"id": 1}

    def test_data_key_not_found_quarantines(self, ctx: PluginContext) -> None:
        """Missing data_key quarantines."""
        blob_bytes = json.dumps({"other": []}).encode()
        source = _make_source(
            _base_config(
                format="json",
                json_options={"data_key": "results"},
            )
        )

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "not found" in rows[0].quarantine_error

    def test_data_key_on_non_object_quarantines(self, ctx: PluginContext) -> None:
        """data_key on non-object (array) quarantines."""
        blob_bytes = json.dumps([1, 2, 3]).encode()
        source = _make_source(
            _base_config(
                format="json",
                json_options={"data_key": "results"},
            )
        )

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "expected JSON object" in rows[0].quarantine_error

    def test_not_array_quarantines(self, ctx: PluginContext) -> None:
        """Non-array top-level JSON quarantines."""
        blob_bytes = json.dumps({"a": 1}).encode()
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "Expected JSON array" in rows[0].quarantine_error

    def test_invalid_json_quarantines(self, ctx: PluginContext) -> None:
        """Invalid JSON quarantines."""
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(b"{invalid json")):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True

    def test_nonfinite_rejected(self, ctx: PluginContext) -> None:
        """NaN/Infinity in JSON is rejected (quarantined)."""
        # NaN is not valid JSON but Python's json.loads accepts it by default
        blob_bytes = b'[{"value": NaN}]'
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True

    def test_encoding_error_quarantines(self, ctx: PluginContext) -> None:
        """Encoding error quarantines entire file."""
        bad_bytes = b"\xff\xfe\x00\x01"
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(bad_bytes)):
            rows = rows_until_cut_short(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "decode" in rows[0].quarantine_error.lower()

    @pytest.mark.parametrize(
        ("source_format", "blob_bytes"),
        [
            ("json", json.dumps([{"Customer Name": "Alice", "Order ID": 101}]).encode()),
            ("jsonl", b'{"Customer Name": "Alice", "Order ID": 101}\n'),
        ],
    )
    def test_json_formats_normalize_keys_and_expose_field_resolution(
        self,
        source_format: str,
        blob_bytes: bytes,
        ctx: PluginContext,
    ) -> None:
        """JSON and JSONL normalize external keys and retain audit mapping."""
        source = _make_source(_base_config(format=source_format))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is False
        assert rows[0].row == {"customer_name": "Alice", "order_id": 101}

        field_resolution = source.get_field_resolution()
        assert field_resolution is not None
        resolution_mapping, normalization_version = field_resolution
        assert resolution_mapping == {
            "Customer Name": "customer_name",
            "Order ID": "order_id",
        }
        assert normalization_version == "1.0.1"

    def test_json_field_mapping_overrides_normalized_keys(self, ctx: PluginContext) -> None:
        """JSON field_mapping can override names after source-boundary normalization."""
        data = [{"Customer Name": "Alice", "Order ID": 101}]
        source = _make_source(
            _base_config(
                format="json",
                field_mapping={"customer_name": "display_name"},
            )
        )

        with patch(PATCH_AUTH, return_value=_fake_blob_service(json.dumps(data).encode())):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].row == {"display_name": "Alice", "order_id": 101}
        assert source.get_field_resolution() is not None

    def test_non_object_row_in_json_array_quarantines(self, ctx: PluginContext) -> None:
        """A non-object element in a JSON array is Tier-3 bad source data: the row
        is quarantined (recorded + routed), the rest of the array keeps processing.

        Pins the preserved data-fault behaviour after _normalize_row_keys was changed
        to raise ExternalHeaderError (not plain ValueError) for a non-object row, so
        _validate_and_yield still quarantines it rather than crashing the run.
        """
        data = [{"id": 1}, "not_an_object", {"id": 2}]
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(json.dumps(data).encode())):
            rows = list(source.load(ctx))

        valid = [r for r in rows if not r.is_quarantined]
        quarantined = [r for r in rows if r.is_quarantined]
        assert len(valid) == 2
        assert len(quarantined) == 1
        assert "Expected JSON object" in quarantined[0].quarantine_error

    @pytest.mark.parametrize(
        ("data", "quarantine_index"),
        [
            ([{"a": 1, "x": 2}, {"a": 3}], 0),
            ([{"a": 1}, {"a": 2, "x": 3}, {"a": 4}], 1),
        ],
    )
    def test_json_field_mapping_collision_quarantines_not_crashes(
        self,
        data: list[dict[str, int]],
        quarantine_index: int,
        ctx: PluginContext,
    ) -> None:
        """Azure Blob JSON rows are external data, so row-created mapping collisions
        must route through on_validation_failure instead of aborting the run.
        """
        source = _make_source(_base_config(format="json", field_mapping={"a": "x"}))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(json.dumps(data).encode())):
            rows = list(source.load(ctx))

        assert len(rows) == len(data)
        assert rows[quarantine_index].is_quarantined is True
        assert rows[quarantine_index].quarantine_error is not None
        assert "field_mapping creates collision" in rows[quarantine_index].quarantine_error
        assert [row.row for row in rows if not row.is_quarantined] == [{"x": row["a"]} for row in data if "x" not in row]


# ---------------------------------------------------------------------------
# Task 3: JSONL Loading
# ---------------------------------------------------------------------------


class TestAzureBlobSourceJSONL:
    """JSONL (newline-delimited JSON) loading."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    def test_load_jsonl(self, ctx: PluginContext) -> None:
        """Load 2-row JSONL."""
        blob_bytes = b'{"id": 1, "name": "alice"}\n{"id": 2, "name": "bob"}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].row == {"id": 1, "name": "alice"}
        assert rows[1].row["name"] == "bob"

    def test_unsafe_integer_quarantines_and_next_line_survives(self, ctx: PluginContext) -> None:
        """H1 (lane 5887): an integer outside ±(2**53-1) is quarantined, value-free, not passed as valid."""
        blob_bytes = b'{"id": 1, "n": 9007199254740993}\n{"id": 2, "n": 5}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert rows[0].is_quarantined
        assert rows[0].quarantine_error == "1 validation error: <root>: [non_canonical_number]"
        assert rows[1].row == {"id": 2, "n": 5}

    def test_skips_empty_lines(self, ctx: PluginContext) -> None:
        """JSONL skips blank lines."""
        blob_bytes = b'{"id": 1}\n\n{"id": 2}\n\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2

    def test_per_line_quarantine(self, ctx: PluginContext) -> None:
        """Good, bad, good -- all 3 yielded (bad quarantined)."""
        blob_bytes = b'{"id": 1}\n{bad json}\n{"id": 3}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 3
        assert rows[0].is_quarantined is False
        assert rows[1].is_quarantined is True
        assert rows[2].is_quarantined is False

    def test_discard_mode(self, ctx: PluginContext) -> None:
        """Discard mode suppresses quarantine yield for bad JSONL lines."""
        blob_bytes = b'{"id": 1}\n{bad}\n{"id": 3}\n'
        source = _make_source(_base_config(format="jsonl", on_validation_failure="discard"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        # Only valid rows
        assert len(rows) == 2
        assert all(not r.is_quarantined for r in rows)

    def test_nonfinite_per_line(self, ctx: PluginContext) -> None:
        """NaN in individual JSONL line is quarantined."""
        blob_bytes = b'{"id": 1}\n{"value": NaN}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].is_quarantined is False
        assert rows[1].is_quarantined is True

    def test_encoding_error(self, ctx: PluginContext) -> None:
        """Encoding error in a single-line JSONL blob quarantines that line."""
        bad_bytes = b"\xff\xfe\x00\x01"
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(bad_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        assert "encoding" in rows[0].quarantine_error.lower()

    def test_invalid_encoding_line_quarantined_and_neighboring_rows_continue(self, ctx: PluginContext) -> None:
        """A single invalid-encoding line does not drop valid JSONL neighbors."""
        blob_bytes = b'{"id": 1}\n\xff\xfe\n{"id": 3}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 3
        assert rows[0].is_quarantined is False
        assert rows[0].row == {"id": 1}
        assert rows[1].is_quarantined is True
        assert rows[1].quarantine_error is not None
        assert "line 2" in rows[1].quarantine_error
        assert "utf-8" in rows[1].quarantine_error.lower()
        assert rows[1].row["__raw_bytes_hex__"] == "fffe"
        assert rows[1].row["__line_number__"] == 2
        assert rows[2].is_quarantined is False
        assert rows[2].row == {"id": 3}


# ---------------------------------------------------------------------------
# Task 4: Schema Validation
# ---------------------------------------------------------------------------


class TestAzureBlobSourceSchemaValidation:
    """Schema contract locking tests."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    def test_fixed_schema_validates_types(self, ctx: PluginContext) -> None:
        """Fixed schema validates and coerces types."""
        data = [{"id": 1, "name": "alice", "value": 3.14}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json", schema=FIXED_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is False
        assert rows[0].row["id"] == 1
        assert rows[0].row["name"] == "alice"
        assert rows[0].row["value"] == 3.14

    def test_fixed_schema_quarantines_invalid_types(self, ctx: PluginContext) -> None:
        """Fixed schema quarantines rows that fail validation."""
        # "not_a_number" cannot coerce to int
        data = [{"id": "not_a_number", "name": "alice", "value": 3.14}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json", schema=FIXED_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert rows[0].is_quarantined is True
        # The declared field keeps its name; the value and pydantic's msg never appear.
        assert rows[0].quarantine_error == "1 validation error: id: [int_parsing]"

    def test_flexible_schema_locks_on_first_row(self, ctx: PluginContext) -> None:
        """Flexible schema locks contract after first valid row."""
        data = [{"id": 1, "extra": "val"}, {"id": 2, "extra": "val2"}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json", schema=FLEXIBLE_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        contract = source.get_schema_contract()
        assert contract is not None
        assert contract.locked is True
        assert len(rows) == 2

    def test_observed_schema_locks_on_first_row(self, ctx: PluginContext) -> None:
        """Observed schema locks contract after first valid row."""
        data = [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json", schema=DYNAMIC_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        contract = source.get_schema_contract()
        assert contract is not None
        assert contract.locked is True
        assert len(rows) == 2

    def test_no_valid_rows_still_locks_contract(self, ctx: PluginContext) -> None:
        """All-invalid input still locks contract (empty schema)."""
        blob_bytes = b"not valid json"
        source = _make_source(_base_config(format="json", schema=DYNAMIC_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows_until_cut_short(source.load(ctx))

        # Contract should be locked even with no valid rows
        contract = source.get_schema_contract()
        assert contract is not None
        assert contract.locked is True

    def test_source_row_has_contract(self, ctx: PluginContext) -> None:
        """Valid SourceRow includes contract reference."""
        data = [{"id": 1, "name": "alice"}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json", schema=DYNAMIC_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert not rows[0].is_quarantined
        assert rows[0].contract is not None
        assert rows[0].contract.locked is True

    @pytest.mark.parametrize(
        ("source_format", "blob_bytes"),
        [
            ("json", json.dumps([{"a": 1}, {"a": 2, "b": "new"}]).encode()),
            ("jsonl", b'{"a": 1}\n{"a": 2, "b": "new"}\n'),
        ],
    )
    def test_sparse_json_keys_are_added_to_emitted_row_contract(
        self,
        source_format: str,
        blob_bytes: bytes,
        ctx: PluginContext,
    ) -> None:
        """Later sparse JSON/JSONL keys must stay under schema-contract custody."""
        source = _make_source(_base_config(format=source_format, schema=DYNAMIC_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert rows[0].is_quarantined is False
        assert rows[1].is_quarantined is False
        assert rows[1].row == {"a": 2, "b": "new"}

        resolution = source.get_field_resolution()
        assert resolution is not None
        mapping, _version = resolution
        assert mapping == {"a": "a", "b": "b"}

        second_contract = rows[1].contract
        assert second_contract is not None
        assert {field.normalized_name for field in second_contract.fields} == {"a", "b"}
        assert second_contract.get_field("b").original_name == "b"

    def test_rejected_sparse_json_key_does_not_grow_field_resolution(
        self,
        ctx: PluginContext,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import elspeth.contracts.contract_builder as contract_builder

        monkeypatch.setattr(contract_builder, "_MAX_INFERRED_CONTRACT_FIELDS", 2)
        source = _make_source(_base_config(format="jsonl", schema=DYNAMIC_SCHEMA))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(b'{"a":1}\n{"b":2}\n{"c":3}\n')):
            rows = list(source.load(ctx))

        assert [row.is_quarantined for row in rows] == [False, False, True]
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert resolution[0] == {"a": "a", "b": "b"}


class TestAzureBlobSourceFieldResolutionUnion:
    """B4.3: field resolution after heterogeneous sparse rows must be the UNION."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    def test_field_resolution_is_union_across_heterogeneous_rows(self, ctx: PluginContext) -> None:
        """B4.3: get_field_resolution() must be the UNION of all keys seen across rows.

        When row1={id, name} is followed by row2={id, email}, the resolution
        must contain {id, name, email} -- not just {id, email} (the last row).
        Before the fix the rebuild used list(row.keys()) on the NEW row only,
        discarding 'name' from the Landscape field-resolution audit record.
        Mirrors test_field_resolution_is_union_across_heterogeneous_rows in
        test_json_source.py and test_dataverse_source.py.
        """
        blob_bytes = b'{"id": 1, "name": "alice"}\n{"id": 2, "email": "bob@example.com"}\n'
        source = _make_source(_base_config(format="jsonl"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        assert all(not r.is_quarantined for r in rows)

        resolution = source.get_field_resolution()
        assert resolution is not None
        mapping, _version = resolution
        # Union: all keys from both rows must be present
        assert "name" in mapping, "field 'name' from row 1 was lost after row 2 rebuilt the resolution"
        assert "email" in mapping, "field 'email' from row 2 must be present"
        assert "id" in mapping


# ---------------------------------------------------------------------------
# Task 4: Audit Trail and Error Handling
# ---------------------------------------------------------------------------


class TestAzureBlobSourceAuditAndErrors:
    """Audit trail and error handling tests."""

    @pytest.fixture
    def ctx(self) -> PluginContext:
        return make_operation_context(plugin_name="azure_blob")

    @pytest.mark.parametrize("reason", ["missing", "ambiguous"])
    def test_verify_refuses_source_call_before_blob_client_construction(self, reason: str) -> None:
        source = _make_source(_base_config())
        ctx = _SourceContextFake()

        class _VerifySession:
            mode = RunMode.VERIFY

            def preflight_verify_request(self, **_kwargs: Any) -> str:
                raise AuditIntegrityError(f"source call {reason}")

        ctx.call_mode_session = _VerifySession()
        with (
            patch(PATCH_AUTH, side_effect=AssertionError("blob SDK client constructed")),
            pytest.raises(AuditIntegrityError, match=f"source call {reason}"),
        ):
            list(source.load(ctx))

        assert ctx.record_call.call_count == 0

    def test_verify_admits_before_download_and_persists_call_decision(self) -> None:
        source = _make_source(_base_config())
        ctx = _SourceContextFake()
        ctx.record_call = _CallRecorder(return_value=SimpleNamespace(call_index=3, call_id="current-call"))
        events: list[str] = []

        class _VerifySession:
            mode = RunMode.VERIFY

            def preflight_verify_request(self, **kwargs: Any) -> str:
                assert kwargs["current_operation_id"] == "operation-001"
                assert kwargs["request_data"]["operation"] == "download_blob"
                events.append("preflight")
                return "source-call"

            def admit_verify_call(self, **kwargs: Any) -> str:
                assert kwargs["current_call_index"] is None
                events.append("admit")
                return "source-call"

            def verify_call(self, **kwargs: Any) -> None:
                assert kwargs["current_call_index"] == 3
                assert kwargs["current_call_id"] == "current-call"
                assert kwargs["live_status"].value == "success"
                events.append("verify")

        ctx.call_mode_session = _VerifySession()

        def create_service(*_args: Any, **_kwargs: Any) -> Any:
            assert events == ["preflight", "admit"]
            events.append("client")
            return _fake_blob_service(b"id,name\n1,Ada\n")

        with patch(PATCH_AUTH, side_effect=create_service):
            rows = list(source.load(ctx))

        assert len(rows) == 1
        assert events == ["preflight", "admit", "client", "verify"]

    def test_verify_persists_download_error_decision(self) -> None:
        source = _make_source(_base_config())
        ctx = _SourceContextFake()
        ctx.record_call = _CallRecorder(return_value=SimpleNamespace(call_index=2, call_id="current-error"))
        verdicts: list[Any] = []

        class _VerifySession:
            mode = RunMode.VERIFY

            def preflight_verify_request(self, **_kwargs: Any) -> str:
                return "source-error"

            def admit_verify_call(self, **_kwargs: Any) -> str:
                return "source-error"

            def verify_call(self, **kwargs: Any) -> None:
                verdicts.append(kwargs)

        ctx.call_mode_session = _VerifySession()
        fake_service = _fake_blob_service(download_error=AzureError("connection refused"))
        with patch(PATCH_AUTH, return_value=fake_service), pytest.raises(RuntimeError, match="Failed to download blob"):
            list(source.load(ctx))
        assert ctx.record_call.call_count == 1
        assert verdicts[0]["live_status"] is CallStatus.ERROR
        assert verdicts[0]["live_error_data"] == {"type": "AzureError"}
        assert verdicts[0]["current_call_index"] == 2

    def test_download_failure_raises_runtime_error(self, ctx: PluginContext) -> None:
        """Azure download failure raises RuntimeError."""
        source = _make_source(_base_config())
        fake_service = _fake_blob_service(download_error=AzureError("connection refused"))

        with (
            patch(PATCH_AUTH, return_value=fake_service),
            pytest.raises(RuntimeError, match="Failed to download blob"),
        ):
            list(source.load(ctx))

    @pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
    def test_configured_address_response_has_operator_message(self, ctx: PluginContext, status_code: int) -> None:
        source = _make_source(_base_config())
        failure = HttpResponseError("external text")
        failure.status_code = status_code

        with (
            patch(PATCH_AUTH, return_value=_fake_blob_service(download_error=failure)),
            pytest.raises(
                RuntimeError,
                match=re.escape(CONFIGURED_ADDRESS_ERROR),
            ),
        ):
            list(source.load(ctx))

    def test_import_error_propagated(self, ctx: PluginContext) -> None:
        """ImportError from missing azure SDK propagates directly."""
        source = _make_source(_base_config())

        with (
            patch(PATCH_AUTH, side_effect=ImportError("no azure")),
            pytest.raises(ImportError, match="no azure"),
        ):
            list(source.load(ctx))

    @pytest.mark.parametrize(
        "failure",
        [
            TypeError("bad argument"),
            AssertionError("our bug"),
            NotImplementedError("our bug"),
            GeneratorExit(),
        ],
    )
    def test_programming_and_process_control_errors_crash_directly(
        self,
        ctx: PluginContext,
        failure: BaseException,
    ) -> None:
        source = _make_source(_base_config())
        fake_service = _fake_blob_service(download_error=failure)

        with (
            patch(PATCH_AUTH, return_value=fake_service),
            pytest.raises(type(failure)),
        ):
            list(source.load(ctx))

    def test_audit_programmer_failure_escapes_unchanged(self, ctx: PluginContext) -> None:
        source = _make_source(_base_config())

        blob_bytes = b"id,name\n1,alice\n"
        fake_service = _fake_blob_service(blob_bytes)
        failure = RuntimeError("db write failed")

        def failing_record_call(*_args: Any, **_kwargs: Any) -> Any:
            raise failure

        ctx.record_call = failing_record_call  # type: ignore[method-assign,assignment]

        with patch(PATCH_AUTH, return_value=fake_service), pytest.raises(RuntimeError) as exc_info:
            list(source.load(ctx))
        assert exc_info.value is failure

    def test_non_bytes_download_never_records_success(self) -> None:
        source = _make_source(_base_config())
        ctx = _SourceContextFake()

        with patch(PATCH_AUTH, return_value=_fake_blob_service(0)), pytest.raises(TypeError, match="bytes"):
            list(source.load(ctx))
        assert ctx.record_call.call_count == 0

    def test_download_limit_rejects_oversized_blob_before_parsing(self) -> None:
        source = _make_source(_base_config(max_object_bytes=5))
        ctx = _SourceContextFake()

        with patch(PATCH_AUTH, return_value=_fake_blob_service(b"id\n123\n")), pytest.raises(RuntimeError, match="Failed to download blob"):
            list(source.load(ctx))

        ctx.record_call.assert_called_once()
        call = ctx.record_call.call_args.kwargs
        assert call["status"].value == "error"
        assert call["error"] == {"type": "AzureBlobSizeLimitExceeded"}

    def test_download_at_limit_records_distinct_hashes_for_equal_size_blobs(self) -> None:
        responses: list[dict[str, Any]] = []
        for data in (b"id\n1\n", b"id\n2\n"):
            source = _make_source(_base_config(max_object_bytes=len(data)))
            ctx = _SourceContextFake()
            with patch(PATCH_AUTH, return_value=_fake_blob_service(data)):
                list(source.load(ctx))
            responses.append(ctx.record_call.call_args.kwargs["response_data"])

        assert responses[0]["size_bytes"] == responses[1]["size_bytes"] == 5
        assert responses[0]["content_hash"] != responses[1]["content_hash"]

    @pytest.mark.parametrize(
        ("blob_format", "blob_path", "blob_bytes"),
        [
            ("csv", "data/input.csv", b"id,name\n1,Ada\n2,Grace\n"),
            ("json", "data/input.json", b'[{"id": 1, "name": "Ada"}, {"id": 2, "name": "Grace"}]'),
            ("jsonl", "data/input.jsonl", b'{"id": 1, "name": "Ada"}\n{"id": 2, "name": "Grace"}\n'),
        ],
    )
    def test_success_paths_record_audit_without_normal_info_logs(
        self,
        blob_format: str,
        blob_path: str,
        blob_bytes: bytes,
    ) -> None:
        """Normal success paths keep probative facts in audit, not info logs."""
        source = _make_source(_base_config(format=blob_format, blob_path=blob_path))
        ctx = _SourceContextFake()

        with (
            patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)),
            patch("elspeth.plugins.sources.azure_blob_source.logger.info") as mock_info,
        ):
            rows = list(source.load(ctx))

        assert len(rows) == 2
        mock_info.assert_not_called()
        ctx.record_call.assert_called_once()
        call_kwargs = ctx.record_call.call_args.kwargs
        assert call_kwargs["request_data"] == {
            "operation": "download_blob",
            "container": "test-container",
            "blob_path": blob_path,
        }
        assert call_kwargs["response_data"] == {
            "size_bytes": len(blob_bytes),
            "content_hash": hashlib.sha256(blob_bytes).hexdigest(),
        }
        assert call_kwargs["provider"] == "azure_blob_storage"

    def test_field_resolution_returned_for_csv(self, ctx: PluginContext) -> None:
        """get_field_resolution returns mapping for CSV after load."""
        csv_bytes = b"ID,Full Name\n1,Alice\n"
        source = _make_source(_base_config())

        with patch(PATCH_AUTH, return_value=_fake_blob_service(csv_bytes)):
            list(source.load(ctx))

        result = source.get_field_resolution()
        assert result is not None
        resolution_map, _version = result
        assert isinstance(resolution_map, Mapping)
        assert len(resolution_map) > 0

    def test_field_resolution_returned_for_json(self, ctx: PluginContext) -> None:
        """get_field_resolution returns mapping for JSON format after load."""
        data = [{"Customer Name": "Alice"}]
        blob_bytes = json.dumps(data).encode()
        source = _make_source(_base_config(format="json"))

        with patch(PATCH_AUTH, return_value=_fake_blob_service(blob_bytes)):
            list(source.load(ctx))

        result = source.get_field_resolution()
        assert result is not None
        resolution_map, _version = result
        assert resolution_map == {"Customer Name": "customer_name"}


class TestAzureBlobSparseFieldMapping:
    """elspeth-bdcdce6f58: sparse JSON blob rows + field_mapping order-independence.

    The CSV path keeps the strict missing-mapped-column check (regression trap);
    only the JSON _normalize_row_keys path is relaxed for sparse records.
    """

    def test_sparse_json_field_mapping_is_order_independent(self) -> None:
        def make() -> Any:
            return _make_source(
                _base_config(
                    format="json",
                    blob_path="data/input.json",
                    field_mapping={"customer_name": "client_name"},
                )
            )

        # Sparse row first; mapped 'Customer Name' appears only in the later row.
        src = make()
        rows = [{"id": 1}, {"id": 2, "Customer Name": "Alice"}]
        try:
            with patch(PATCH_AUTH, return_value=_fake_blob_service(json.dumps(rows).encode())):
                emitted = list(src.load(_SourceContextFake()))
            assert [row.is_quarantined for row in emitted] == [False, False]
            assert [row.row for row in emitted] == [{"id": 1}, {"id": 2, "client_name": "Alice"}]
        finally:
            src.close()

        # Reversed order must produce identical normalized output.
        src2 = make()
        try:
            with patch(PATCH_AUTH, return_value=_fake_blob_service(json.dumps(list(reversed(rows))).encode())):
                emitted = list(src2.load(_SourceContextFake()))
            assert [row.is_quarantined for row in emitted] == [False, False]
            assert [row.row for row in emitted] == [{"id": 2, "client_name": "Alice"}, {"id": 1}]
        finally:
            src2.close()


class TestDeclaredFieldReachability:
    """Config-time rejection of declared names no row can carry (elspeth-3664e213c4).

    Azure Blob shares the CSV/JSON resolution seam with the csv/json/s3
    sources: headered CSV and JSON object keys are normalized to lowercase
    identifiers while declared schema names are used verbatim.
    """

    def test_headered_csv_mixed_case_declared_names_rejected(self) -> None:
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig

        with pytest.raises(PluginConfigError, match="can never appear"):
            AzureBlobSourceConfig.from_dict(
                _base_config(schema={"mode": "flexible", "fields": [{"name": "TicketID", "field_type": "str"}]})
            )

    def test_json_mixed_case_declared_names_rejected(self) -> None:
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig

        with pytest.raises(PluginConfigError, match="can never appear"):
            AzureBlobSourceConfig.from_dict(
                _base_config(
                    blob_path="data/input.json",
                    format="json",
                    schema={"mode": "flexible", "fields": [{"name": "TicketID", "field_type": "str"}]},
                )
            )

    def test_headered_csv_normalized_declared_names_accepted(self) -> None:
        from elspeth.plugins.sources.azure_blob_source import AzureBlobSourceConfig

        cfg = AzureBlobSourceConfig.from_dict(
            _base_config(schema={"mode": "flexible", "fields": [{"name": "ticketid", "field_type": "str"}]})
        )
        assert cfg.schema_config.fields is not None
