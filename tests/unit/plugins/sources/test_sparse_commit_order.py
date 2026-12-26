"""Rejected sparse records cannot establish accepted schema or naming metadata."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import elspeth.contracts.contract_builder as contract_builder
from elspeth.contracts.plugin_protocols import SourceProtocol
from elspeth.contracts.results import SourceRow
from elspeth.plugins.sources.json_source import JSONSource
from tests.unit.plugins.sources import test_aws_s3_source as s3
from tests.unit.plugins.sources import test_azure_blob_source as azure
from tests.unit.plugins.sources import test_dataverse_source as dataverse

_LAYOUTS = (
    ("json", "json"),
    ("json", "jsonl"),
    ("s3", "json"),
    ("s3", "jsonl"),
    ("azure", "json"),
    ("azure", "jsonl"),
    ("dataverse", "fetchxml"),
    ("dataverse", "odata"),
)


class _ClosableBlobService(azure._BlobServiceClientFake):
    """The shared blob-service fake, plus the close() that source teardown calls."""

    def close(self) -> None:
        return None


@pytest.fixture(params=_LAYOUTS, ids=["-".join(layout) for layout in _LAYOUTS])
def layout(request: pytest.FixtureRequest) -> tuple[str, str]:
    return request.param


@contextmanager
def _loaded_source(
    layout: tuple[str, str],
    root: Path,
    rows: list[dict[str, Any]],
    *,
    mode: str,
    policy: str,
    fields: list[str] | None = None,
    field_mapping: dict[str, str] | None = None,
    guaranteed_fields: list[str] | None = None,
) -> Iterator[tuple[SourceProtocol, Iterator[SourceRow]]]:
    adapter, format = layout
    schema: dict[str, Any] = {"mode": mode}
    if mode in {"flexible", "fixed"}:
        schema["fields"] = fields if fields is not None else ["known: int"]
    if guaranteed_fields is not None:
        schema["guaranteed_fields"] = guaranteed_fields
    options = {"schema": schema, "on_validation_failure": policy}
    if field_mapping is not None:
        options["field_mapping"] = field_mapping
    data = (json.dumps(rows) if format == "json" else "\n".join(json.dumps(row) for row in rows) + "\n").encode()
    with ExitStack() as stack:
        if adapter == "json":
            path = root / f"rows.{format}"
            path.write_bytes(data)
            source = JSONSource({"path": str(path), "format": format, **options})
            ctx = azure._SourceContextFake()
        elif adapter == "s3":
            source, _, ctx = s3._source_for(data, format=format, **options)
        elif adapter == "azure":
            source = azure._make_source(azure._base_config(format=format, **options))
            service = _ClosableBlobService(azure._fake_blob_service(data).container_client)
            stack.enter_context(patch(azure.PATCH_AUTH, return_value=service))
            ctx = azure._SourceContextFake()
        elif adapter == "dataverse":
            config = dataverse._fetchxml_config(**options) if format == "fetchxml" else dataverse._base_config(**options)
            # Exercise accepted and rejected records across page boundaries.
            source = dataverse._make_source_for_load([dataverse._make_page([row]) for row in rows], config)
            ctx = dataverse._mock_source_context()
        else:
            raise AssertionError(adapter)
        iterator = source.load(ctx)
        try:
            yield source, iterator
        finally:
            iterator.close()
            source.close()


@pytest.mark.parametrize("mode", ("observed", "flexible"))
@pytest.mark.parametrize("policy", ("quarantine", "discard"))
@pytest.mark.parametrize("scenario", ("type", "alias", "budget"))
def test_rejected_sparse_row_not_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: tuple[str, str],
    mode: str,
    policy: str,
    scenario: str,
) -> None:
    # First accepted row occupies two slots. An invalid row must neither
    # consume the third slot nor reserve a raw alias or inferred type.
    monkeypatch.setattr(contract_builder, "_MAX_INFERRED_CONTRACT_FIELDS", 3)
    bad_key, good_key, normalized = {
        "type": ("Late Name", "Late Name", "late_name"),
        "alias": ("Full Name", "full_name", "full_name"),
        "budget": ("Unused", "New Field", "new_field"),
    }[scenario]
    rows = [
        {"known": 0, "id": 1},
        {"known": 0, "id": "bad", bad_key: 123},
        {"known": 0, "id": 2, good_key: "Ada"},
    ]
    with _loaded_source(layout, tmp_path, rows, mode=mode, policy=policy) as (source, iterator):
        first = next(iterator)
        assert not first.is_quarantined
        first_contract = source.require_schema_contract()
        first_resolution = source.get_field_resolution()
        assert first_resolution is not None
        assert dict(first_resolution[0]) == {"known": "known", "id": "id"}
        if policy == "quarantine":
            rejected = next(iterator)
            assert rejected.is_quarantined
            assert rejected.source_row_index == 1
            assert source.require_schema_contract() == first_contract, "rejected row changed the contract"
            assert source.get_field_resolution() == first_resolution
            assert dict(first_resolution[0]) == {"known": "known", "id": "id"}
        remaining = list(iterator)
        assert len(remaining) == 1, "accepted third row was discarded"
        accepted = remaining[0]
        assert not accepted.is_quarantined
        assert accepted.source_row_index == 2
        assert accepted.row == {"known": 0, "id": 2, normalized: "Ada"}
        assert list(iterator) == []
        contract = source.require_schema_contract()
        assert contract.locked
        assert {field.normalized_name for field in contract.fields} == {"known", "id", normalized}
        field = contract.get_field(normalized)
        assert field.original_name == good_key
        assert field.python_type is str
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known", "id": "id", good_key: normalized}
        assert accepted.contract == contract
        assert {field.normalized_name for field in first_contract.fields} == {"known", "id"}


@pytest.mark.parametrize("layout", _LAYOUTS[:6], ids=["-".join(item) for item in _LAYOUTS[:6]])
@pytest.mark.parametrize("policy", ("quarantine", "discard"))
def test_first_valid_declared_metadata_uses_accepted_resolution(tmp_path: Path, layout: tuple[str, str], policy: str) -> None:
    rows = [{"known": "bad", "Full Name": "Ada"}, {"known": 0, "full_name": "Ada"}]
    with _loaded_source(layout, tmp_path, rows, mode="flexible", policy=policy, fields=["known: int", "full_name: str"]) as (
        source,
        iterator,
    ):
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == ([True, False] if policy == "quarantine" else [False])
        accepted = emitted[-1]
        assert accepted.source_row_index == 1
        assert accepted.row == {"known": 0, "full_name": "Ada"}
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known", "full_name": "full_name"}
        contract = source.require_schema_contract()
        assert accepted.contract == contract
        assert contract.locked
        field = contract.get_field("full_name")
        assert field.original_name == "full_name", "declared name came from rejected candidate"
        assert field.python_type is str


@pytest.mark.parametrize("layout", _LAYOUTS[:6], ids=["-".join(item) for item in _LAYOUTS[:6]])
@pytest.mark.parametrize("policy", ("quarantine", "discard"))
def test_first_inference_cap_rejection_does_not_contaminate_accepted_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: tuple[str, str], policy: str
) -> None:
    monkeypatch.setattr(contract_builder, "_MAX_INFERRED_CONTRACT_FIELDS", 2)
    rows = [{"known": 0, "Full Name": "Ada", "Extra": "too wide"}, {"known": 1, "full_name": "Grace"}]
    with _loaded_source(layout, tmp_path, rows, mode="flexible", policy=policy, fields=["known: int", "full_name: str"]) as (
        source,
        iterator,
    ):
        if policy == "quarantine":
            rejected = next(iterator)
            assert rejected.is_quarantined
            assert rejected.source_row_index == 0
            assert source.get_schema_contract() is None
            assert source.get_field_resolution() is None
        accepted = next(iterator)
        assert not accepted.is_quarantined
        assert accepted.source_row_index == 1
        assert accepted.row == {"known": 1, "full_name": "Grace"}
        assert list(iterator) == []
        assert accepted.contract == source.require_schema_contract()
        assert source.require_schema_contract().get_field("full_name").original_name == "full_name"
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known", "full_name": "full_name"}
