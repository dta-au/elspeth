"""Recovery proofs for conditional S3 and Azure object sink effects."""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import md5, sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from azure.core.exceptions import ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobProperties
from botocore.exceptions import ClientError, ConnectionClosedError

from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.orchestrator.preflight import validate_sink_effect_capability
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks import _remote_object_effects as remote_effects
from elspeth.plugins.sinks._csv_cells import CSVCellError
from elspeth.plugins.sinks._remote_object_effects import RemoteObjectPreconditionError
from elspeth.plugins.sinks.aws_s3_sink import AWSS3Sink, S3ConditionalWriteRejectedError
from elspeth.plugins.sinks.azure_blob_sink import AzureBlobSink
from tests.fixtures.base_classes import inject_write_failure

_SCHEMA = {"mode": "observed"}
_CTX = RestrictedSinkEffectContext(
    run_id="run-remote-1",
    run_started_at=datetime(2026, 7, 16, 3, 4, 5, 678901, tzinfo=UTC),
    operation_id="operation-remote-1",
    sink_node_id="sink-remote-1",
)


def _member(ordinal: int, row: dict[str, object], *, identity: int | None = None) -> SinkEffectMember:
    stable_identity = ordinal if identity is None else identity
    row_bytes = canonical_json(row).encode()
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"token-{stable_identity}",
        row_id=f"row-{stable_identity}",
        ingest_sequence=stable_identity,
        lineage_json="[]",
        lineage_hash=sha256(b"[]").hexdigest(),
        payload_hash=sha256(row_bytes).hexdigest(),
        row=row,
        member_effect_id=sha256(f"member-{stable_identity}-{row_bytes!r}".encode()).hexdigest(),
    )


def _prepare(
    sink: AWSS3Sink | AzureBlobSink,
    *,
    effect_id: str,
    current: tuple[SinkEffectMember, ...],
    target_snapshot: tuple[SinkEffectMember, ...],
    predecessor=None,
):
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(
            effect_id=effect_id,
            target="{}",
            predecessor_descriptor=predecessor,
        ),
        _CTX,
    )
    return sink.prepare_effect(
        SinkEffectPrepareRequest(
            effect_id=effect_id,
            effect_input=SinkEffectPipelineMembersInput(
                members=current,
                target_snapshot_members=target_snapshot,
                target_delivered_member_count=len(target_snapshot),
            ),
            inspection=inspection,
        ),
        _CTX,
    )


def _s3_missing_error() -> ClientError:
    return ClientError(
        {
            "Error": {"Code": "NoSuchKey"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "HeadObject",
    )


def _s3_precondition_failed_error() -> ClientError:
    return ClientError(
        {
            "Error": {"Code": "PreconditionFailed"},
            "ResponseMetadata": {"HTTPStatusCode": 412},
        },
        "PutObject",
    )


@dataclass
class _Object:
    body: bytes
    etag: str
    metadata: dict[str, str]


class _S3Store:
    def __init__(self) -> None:
        self.value: _Object | None = None
        self.requests: list[dict[str, object]] = []
        self.response_loss = False
        self.control: BaseException | None = None

    def head_object(self, **request: object) -> dict[str, object]:
        self.requests.append({"operation": "head", **request})
        if self.value is None:
            raise _s3_missing_error()
        return {
            "ContentLength": len(self.value.body),
            "ETag": self.value.etag,
            "Metadata": self.value.metadata,
            "ChecksumSHA256": base64.b64encode(sha256(self.value.body).digest()).decode("ascii"),
        }

    def put_object(self, **request: object) -> dict[str, object]:
        self.requests.append({"operation": "put", **request})
        if self.control is not None:
            raise self.control
        if request.get("IfNoneMatch") == "*" and self.value is not None:
            raise _s3_precondition_failed_error()
        if "IfMatch" in request and (self.value is None or request["IfMatch"] != self.value.etag):
            raise _s3_precondition_failed_error()
        body = request["Body"]
        assert isinstance(body, io.BufferedIOBase)
        payload = body.read()
        assert type(payload) is bytes
        etag = f'"etag-{len(self.requests)}"'
        metadata = request["Metadata"]
        assert isinstance(metadata, dict)
        self.value = _Object(payload, etag, dict(metadata))
        if self.response_loss:
            self.response_loss = False
            raise ConnectionClosedError(endpoint_url="https://bucket.s3.test")
        return {"ETag": etag}


class _AzureBlob:
    def __init__(self, store: _AzureStore) -> None:
        self._store = store

    def get_blob_properties(self) -> BlobProperties:
        self._store.requests.append({"operation": "properties"})
        if self._store.control is not None:
            raise self._store.control
        value = self._store.value
        if value is None:
            raise ResourceNotFoundError("missing")
        return BlobProperties(
            **{
                "Content-Length": len(value.body),
                "ETag": value.etag,
                "metadata": value.metadata,
                "Content-MD5": md5(value.body, usedforsecurity=False).digest(),
            }
        )

    def upload_blob(self, data: object, **request: object) -> dict[str, object]:
        self._store.requests.append({"operation": "upload", **request})
        if self._store.control is not None:
            raise self._store.control
        if request.get("if_none_match") == "*" and self._store.value is not None:
            raise ResourceModifiedError("precondition")
        if "etag" in request and (self._store.value is None or request["etag"] != self._store.value.etag):
            raise ResourceModifiedError("precondition")
        if isinstance(data, bytes):
            payload = data
        else:
            assert isinstance(data, io.BufferedIOBase)
            payload = data.read()
        assert type(payload) is bytes
        metadata = request["metadata"]
        assert isinstance(metadata, dict)
        etag = f'"etag-{len(self._store.requests)}"'
        self._store.value = _Object(payload, etag, dict(metadata))
        if self._store.response_loss:
            self._store.response_loss = False
            raise ConnectionError("response lost after accepted upload")
        return {"etag": etag}


class _AzureStore:
    def __init__(self) -> None:
        self.account_name = "test"
        self.value: _Object | None = None
        self.requests: list[dict[str, object]] = []
        self.response_loss = False
        self.control: BaseException | None = None
        self.blob = _AzureBlob(self)

    def get_blob_client(self, *_args: object, **_kwargs: object) -> _AzureBlob:
        return self.blob

    def close(self) -> None:
        return None


def _s3(store: _S3Store, **overrides: object) -> AWSS3Sink:
    config: dict[str, Any] = {
        "bucket": "bucket",
        "key": "runs/{{ run_id }}/{{ timestamp }}/out.json",
        "format": "json",
        "overwrite": True,
        "schema": _SCHEMA,
    }
    config.update(overrides)
    sink = inject_write_failure(AWSS3Sink(config))
    sink._s3_client = store
    return sink


def _azure(store: _AzureStore, **overrides: object) -> AzureBlobSink:
    config: dict[str, Any] = {
        "connection_string": "DefaultEndpointsProtocol=https;AccountName=test;AccountKey=fake;EndpointSuffix=core.windows.net",
        "container": "container",
        "blob_path": "runs/{{ run_id }}/{{ timestamp }}/out.json",
        "format": "json",
        "overwrite": True,
        "schema": _SCHEMA,
    }
    config.update(overrides)
    sink = inject_write_failure(AzureBlobSink(config))
    sink._container_client = store  # type: ignore[assignment]
    return sink


def _expected_diversion_attribution(sink: AWSS3Sink | AzureBlobSink) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "ordinal": diversion.row_index,
            "reason_hash": stable_hash({"diversion_reason": diversion.reason}),
            "error_hash": compute_error_hash(diversion.reason),
        }
        for diversion in sink._get_diversions()
    )


_FLEXIBLE = {"mode": "flexible", "fields": ["id: str", "name: str"]}


@pytest.mark.parametrize("factory", [_s3, _azure])
@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl"])
@pytest.mark.parametrize("schema", [_SCHEMA, _FLEXIBLE])
@pytest.mark.parametrize("bad", [(0,), (1,), (0, 1, 2)])
def test_object_excludes_only_rows_missing_custom_headers(factory: Any, fmt: str, schema: dict[str, Any], bad: tuple[int, ...]) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store, format=fmt, schema=schema, headers={"id": "ID", "name": "NAME"})
    rows: list[dict[str, object]] = [{"id": str(i), "name": "Ada"} for i in range(3)]
    for i in bad:
        rows[i]["note"] = "private"
    members = tuple(_member(i, row) for i, row in enumerate(rows))
    plan = _prepare(sink, effect_id="4" * 64, current=members, target_snapshot=members)
    accepted = tuple(i for i in range(3) if i not in bad)
    assert plan.safe_evidence["accepted_ordinals"] == accepted
    assert plan.safe_evidence["diverted_ordinals"] == bad
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)
    assert tuple(d.row_index for d in sink._get_diversions()) == bad
    for refusal in sink._get_diversions():
        assert refusal.kind.value == "output_schema_mismatch"
        assert refusal.reason == "Row has fields without a custom header: note. Add them to `headers`, or remove them before this output."
    if not accepted:
        assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
        assert store.value is None
        return
    sink.commit_effect(plan, _CTX)
    assert store.value is not None
    body = store.value.body.decode()
    if fmt == "csv":
        written = list(csv.DictReader(io.StringIO(body)))
    else:
        written = json.loads(body) if fmt == "json" else [json.loads(line) for line in body.splitlines()]
    assert written == [{"ID": str(i), "NAME": "Ada"} for i in accepted]


@pytest.mark.parametrize("factory", [_s3, _azure])
@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl"])
def test_custom_headers_preserve_predecessor_when_next_batch_adds_a_field(factory: Any, fmt: str) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    headers = {"id": "ID"}
    first = factory(store, format=fmt, headers=headers)
    prior = _member(0, {"id": "1"})
    plan = _prepare(first, effect_id="a" * 64, current=(prior,), target_snapshot=(prior,))
    result = first.commit_effect(plan, _CTX)
    sink = factory(store, format=fmt, headers=headers)
    bad = _member(0, {"id": "2", "note": "private"}, identity=1)
    good = _member(1, {"id": "3"}, identity=2)
    successor = _prepare(
        sink,
        effect_id="b" * 64,
        current=(bad, good),
        predecessor=result.descriptor,
        target_snapshot=(prior, replace(bad, ordinal=1), replace(good, ordinal=2)),
    )
    assert sink.commit_effect(successor, _CTX).diverted_ordinals == (0,)
    assert store.value is not None
    body = store.value.body.decode()
    if fmt == "csv":
        written = list(csv.DictReader(io.StringIO(body)))
    else:
        written = json.loads(body) if fmt == "json" else [json.loads(line) for line in body.splitlines()]
    assert written == [{"ID": "1"}, {"ID": "3"}]


@pytest.mark.parametrize("factory", [_s3, _azure])
@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl"])
@pytest.mark.parametrize(
    ("schema", "field"),
    [
        (_FLEXIBLE, "name"),
        ({"mode": "observed", "required_fields": ["name"]}, "name"),
        ({"mode": "flexible", "fields": ["id: str", "_1st: str"]}, "_1st"),
        ({"mode": "flexible", "fields": ["id: str", "_1st: str?"]}, "_1st"),
    ],
)
def test_object_missing_declared_header_stops_before_upload(factory: Any, fmt: str, schema: dict[str, Any], field: str) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    if fmt == "csv" and schema["mode"] != "observed":
        for include_header in (True, False):
            with pytest.raises(PluginConfigError, match="Map every declared CSV field in headers or use headers: normalized"):
                factory(store, format=fmt, schema=schema, headers={"id": "ID"}, csv_options={"include_header": include_header})
        factory(store, format=fmt, schema=schema, headers={"id": "ID", field: "Name"})
        factory(store, format=fmt, schema=schema, headers="normalized")
        assert store.value is None
        return
    sink = factory(store, format=fmt, schema=schema, headers={"id": "ID"})
    members = (_member(0, {"id": "1", field: "Ada"}),)
    message = "must map every S3 output field" if factory is _s3 and fmt == "csv" else f"has no mapping for field '{field}'"
    with pytest.raises(ValueError, match="CUSTOM header mode " + message):
        _prepare(sink, effect_id="4" * 64, current=members, target_snapshot=members)
    assert not sink._get_diversions()
    assert store.value is None


@pytest.mark.parametrize("factory", [_s3, _azure])
@pytest.mark.parametrize("fmt", ["json", "jsonl"])
@pytest.mark.parametrize("present", [False, True])
def test_json_object_requires_only_present_optional_headers(factory: Any, fmt: str, present: bool) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    schema = {"mode": "flexible", "fields": ["id: str", "name: str?"]}
    sink = factory(store, format=fmt, schema=schema, headers={"id": "ID"})
    members = (_member(0, {"id": "1", "name": "Ada"} if present else {"id": "1"}),)
    if present:
        with pytest.raises(ValueError, match="CUSTOM header mode has no mapping for field 'name'"):
            _prepare(sink, effect_id="4" * 64, current=members, target_snapshot=members)
        assert store.value is None
    else:
        plan = _prepare(sink, effect_id="4" * 64, current=members, target_snapshot=members)
        sink.commit_effect(plan, _CTX)
        assert store.value is not None
        assert json.loads(store.value.body) == ([{"ID": "1"}] if fmt == "json" else {"ID": "1"})
    assert not sink._get_diversions()


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_remote_sinks_declare_recoverable_pipeline_effects(factory: Any) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store)
    validate_sink_effect_capability(sink, "write", SinkEffectInputKind.PIPELINE_MEMBERS)


def test_azure_nested_csv_cells_restage_exactly() -> None:
    fields = {"id": "ID", "payload": "Data", "__diversion_reason": "Why", "__diverted_from": "From", "__diversion_timestamp": "When"}
    sink = _azure(_AzureStore(), format="csv", headers=fields, csv_options={"encoding": "ascii"})
    values = [{"city": "Zürich", "items": [True, None]}, ["a,b", {"x": False}]]
    fallback = {"id": 2, "payload": values[1], "__diversion_reason": "r", "__diverted_from": "out", "__diversion_timestamp": "t"}
    members = (_member(0, {"id": 1, "payload": values[0]}), replace(_member(1, fallback), primary_effect_id="e" * 64))
    plan = _prepare(sink, effect_id="af" * 32, current=members, target_snapshot=members)
    path = Path(str(plan.safe_evidence["staging_path"]))
    data = path.read_bytes()
    assert sha256(data).hexdigest() == plan.payload_hash
    rows = list(csv.DictReader(io.StringIO(data.decode("ascii"))))
    assert list(rows[0]) == list(fields.values())
    assert [r["Why"] for r in rows] == ["", "r"]
    for cells, value in zip(rows, values, strict=True):
        assert cells["Data"] == json.dumps(value, allow_nan=False)
        assert json.loads(cells["Data"]) == value
    path.unlink()
    sink.restage_effect(plan, SinkEffectPipelineMembersInput(members, members, len(members)), _CTX)
    assert path.read_bytes() == data


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_azure_csv_rejects_nonfinite_nested_numbers(number: float) -> None:
    sink = _azure(_AzureStore(), format="csv")
    with pytest.raises(CSVCellError, match="finite numbers"):
        sink._serialize_rows([{"payload": [{"value": number}]}])


def test_azure_target_identifies_storage_account() -> None:
    first_store = _AzureStore()
    second_store = _AzureStore()
    first_store.account_name = "account-a"
    second_store.account_name = "account-b"
    first = _azure(first_store, blob_path="out.csv", format="csv")
    second = _azure(second_store, blob_path="out.csv", format="csv")
    request = SinkEffectInspectionRequest(effect_id="a" * 64, target="{}", predecessor_descriptor=None)

    first_target = first.inspect_effect(request, _CTX).reference
    second_target = second.inspect_effect(request, _CTX).reference

    assert first_target == "azure://account-a/container/out.csv"
    assert second_target == "azure://account-b/container/out.csv"


def test_azure_csv_stage_limit_applies_before_aggregate_serialization(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = _azure(_AzureStore(), blob_path="out.csv", format="csv", max_blob_bytes=8)
    original = sink._serialize_rows

    def per_member_only(rows: list[dict[str, Any]]) -> bytes:
        if len(rows) != 1:
            raise AssertionError("cumulative CSV must be streamed into the bounded stage")
        return original(rows)

    monkeypatch.setattr(sink, "_serialize_rows", per_member_only)
    first = _member(0, {"id": 1})
    second = _member(1, {"id": 2})
    with pytest.raises(remote_effects.RemoteObjectEffectLimitError, match="byte limit exceeded"):
        _prepare(sink, effect_id="b" * 64, current=(first, second), target_snapshot=(first, second))


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_remote_json_effects_thaw_nested_member_rows(factory: Any) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    nested = {"id": 1, "payload": {"flags": [True, False], "items": [{"code": "A"}]}}
    member = _member(0, nested)

    plan = _prepare(factory(store), effect_id="ab" * 32, current=(member,), target_snapshot=(member,))

    assert plan.safe_evidence["accepted_ordinals"] == (0,)
    assert plan.safe_evidence["diverted_ordinals"] == ()
    assert json.loads(Path(str(plan.safe_evidence["staging_path"])).read_bytes()) == [nested]


def test_s3_fresh_process_successor_uses_snapshot_and_etag_condition() -> None:
    store = _S3Store()
    first_member = _member(0, {"id": 1})
    first_sink = _s3(store)
    first_plan = _prepare(
        first_sink,
        effect_id="a" * 64,
        current=(first_member,),
        target_snapshot=(first_member,),
    )
    first_result = first_sink.commit_effect(first_plan, _CTX)

    second_member = _member(1, {"id": 2}, identity=1)
    second_current = _member(0, {"id": 2}, identity=1)
    second_sink = _s3(store)
    second_plan = _prepare(
        second_sink,
        effect_id="b" * 64,
        current=(second_current,),
        target_snapshot=(first_member, second_member),
        predecessor=first_result.descriptor,
    )
    second_sink.commit_effect(second_plan, _CTX)

    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}, {"id": 2}]
    put_requests = [request for request in store.requests if request["operation"] == "put"]
    assert put_requests[0]["IfNoneMatch"] == "*"
    assert put_requests[1]["IfMatch"] == '"etag-2"'
    assert put_requests[1]["ChecksumSHA256"] == base64.b64encode(sha256(store.value.body).digest()).decode("ascii")
    assert put_requests[1]["Metadata"] == {
        "elspeth-content-sha256": second_plan.payload_hash,
        "elspeth-effect-id": second_plan.effect_id,
        "elspeth-plan-hash": second_plan.plan_hash,
        "elspeth-protocol-version": "sink-effect-v1",
    }


@pytest.mark.parametrize("control", [KeyboardInterrupt(), SystemExit()])
def test_s3_commit_does_not_convert_process_control_exceptions(control: BaseException) -> None:
    store = _S3Store()
    sink = _s3(store)
    member = _member(0, {"id": 1})
    plan = _prepare(sink, effect_id="f" * 64, current=(member,), target_snapshot=(member,))
    store.control = control

    with pytest.raises(type(control)):
        sink.commit_effect(plan, _CTX)


def test_s3_response_loss_reconciles_exact_effect_in_fresh_instance() -> None:
    store = _S3Store()
    sink = _s3(store)
    member = _member(0, {"id": 1})
    plan = _prepare(sink, effect_id="c" * 64, current=(member,), target_snapshot=(member,))
    store.response_loss = True

    with pytest.raises(RuntimeError, match="outcome is unknown"):
        sink.commit_effect(plan, _CTX)

    result = _s3(store).reconcile_effect(plan, _CTX)
    assert result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert result.descriptor == plan.expected_descriptor


def test_diverted_successor_preserves_prior_snapshot_without_publication() -> None:
    store = _S3Store()
    first_member = _member(0, {"id": 1})
    first_sink = _s3(store, max_record_chars=10)
    first_plan = _prepare(
        first_sink,
        effect_id="2" * 64,
        current=(first_member,),
        target_snapshot=(first_member,),
    )
    first_result = first_sink.commit_effect(first_plan, _CTX)
    current = _member(0, {"id": "x" * 100}, identity=1)
    snapshot = _member(1, {"id": "x" * 100}, identity=1)
    successor = _s3(store, max_record_chars=10)

    plan = _prepare(
        successor,
        effect_id="3" * 64,
        current=(current,),
        target_snapshot=(first_member, snapshot),
        predecessor=first_result.descriptor,
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.expected_descriptor == first_result.descriptor
    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(successor)
    assert successor._get_diversions()[0].kind.value == "output_rejected"


def test_initial_all_diverted_s3_effect_is_virtual_without_upload() -> None:
    store = _S3Store()
    member = _member(0, {"id": "x" * 100})
    sink = _s3(store, max_record_chars=10)

    plan = _prepare(
        sink,
        effect_id="31" * 32,
        current=(member,),
        target_snapshot=(member,),
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == sha256(b"").hexdigest()
    assert plan.expected_descriptor.size_bytes == 0
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert not Path(str(plan.safe_evidence["staging_path"])).exists()
    assert [request["operation"] for request in store.requests] == ["head"]


def test_initial_all_diverted_azure_effect_is_virtual_without_upload() -> None:
    store = _AzureStore()
    member = _member(0, {"id": 1, "name": "Ada", "extra": "divert"})
    sink = _azure(
        store,
        format="csv",
        blob_path="out.csv",
        schema={"mode": "fixed", "fields": ["id: int", "name: str"]},
    )

    plan = _prepare(
        sink,
        effect_id="32" * 32,
        current=(member,),
        target_snapshot=(member,),
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == sha256(b"").hexdigest()
    assert plan.expected_descriptor.size_bytes == 0
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert not Path(str(plan.safe_evidence["staging_path"])).exists()
    assert [request["operation"] for request in store.requests] == ["properties"]
    assert sink._get_diversions()[0].kind.value == "output_schema_mismatch"


def test_existing_target_all_diverted_s3_effect_is_virtual_without_replacement() -> None:
    """Zero-accepted effects must never replace an existing object (elspeth-7b46cad846)."""
    store = _S3Store()
    existing_body = b'[{"id": "existing"}]'
    store.value = _Object(existing_body, '"etag-existing"', {})
    member = _member(0, {"id": "x" * 100})
    sink = _s3(store, max_record_chars=10)

    plan = _prepare(sink, effect_id="6" * 64, current=(member,), target_snapshot=(member,))

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert not Path(str(plan.safe_evidence["staging_path"])).exists()
    assert [request["operation"] for request in store.requests] == ["head"]
    assert store.value.body == existing_body


def test_existing_target_all_diverted_azure_effect_is_virtual_without_replacement() -> None:
    """Zero-accepted effects must never replace an existing blob (elspeth-7b46cad846)."""
    store = _AzureStore()
    existing_body = b'[{"id": "existing"}]'
    store.value = _Object(existing_body, '"etag-existing"', {})
    member = _member(0, {"id": 1, "name": "Ada", "extra": "divert"})
    sink = _azure(
        store,
        format="csv",
        blob_path="out.csv",
        schema={"mode": "fixed", "fields": ["id: int", "name: str"]},
    )

    plan = _prepare(sink, effect_id="7" * 64, current=(member,), target_snapshot=(member,))

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert not Path(str(plan.safe_evidence["staging_path"])).exists()
    assert [request["operation"] for request in store.requests] == ["properties"]
    assert store.value.body == existing_body


def test_azure_fresh_process_successor_and_response_loss_reconcile() -> None:
    store = _AzureStore()
    first_member = _member(0, {"id": 1})
    first_sink = _azure(store)
    first_plan = _prepare(
        first_sink,
        effect_id="d" * 64,
        current=(first_member,),
        target_snapshot=(first_member,),
    )
    first_result = first_sink.commit_effect(first_plan, _CTX)

    second_member = _member(1, {"id": 2}, identity=1)
    second_current = _member(0, {"id": 2}, identity=1)
    second_sink = _azure(store)
    second_plan = _prepare(
        second_sink,
        effect_id="e" * 64,
        current=(second_current,),
        target_snapshot=(first_member, second_member),
        predecessor=first_result.descriptor,
    )
    store.response_loss = True
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        second_sink.commit_effect(second_plan, _CTX)

    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}, {"id": 2}]
    upload_requests = [request for request in store.requests if request["operation"] == "upload"]
    assert upload_requests[0]["if_none_match"] == "*"
    assert upload_requests[1]["etag"] == '"etag-2"'
    assert upload_requests[1]["metadata"]["elspeth_protocol_version"] == "sink-effect-v1"  # type: ignore[index]
    content_settings = upload_requests[1]["content_settings"]
    assert content_settings.content_md5 == md5(store.value.body, usedforsecurity=False).digest()
    reconciled = _azure(store).reconcile_effect(second_plan, _CTX)
    assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert reconciled.descriptor == second_plan.expected_descriptor


def test_non_azure_exception_named_resource_not_found_is_not_absence() -> None:
    """Absence is the Azure SDK's ResourceNotFoundError by identity, not by name or message."""
    store = _AzureStore()
    sink = _azure(store)
    pretender_type = type("ResourceNotFoundError", (Exception,), {})
    store.control = pretender_type("ResourceNotFoundError: not an Azure SDK error")

    with pytest.raises(pretender_type):
        sink.inspect_effect(
            SinkEffectInspectionRequest(effect_id="d3" * 32, target="{}", predecessor_descriptor=None),
            _CTX,
        )

    assert [request["operation"] for request in store.requests] == ["properties"]


def _blob_properties(**overrides: object) -> SimpleNamespace:
    fields: dict[str, object] = {
        "size": 3,
        "etag": '"etag-1"',
        "metadata": {"elspeth_effect_id": "a" * 64},
        "content_settings": SimpleNamespace(content_md5=b"\x01" * 16),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.parametrize(
    "properties",
    [
        object(),
        _blob_properties(size="3"),
        _blob_properties(size=-1),
        _blob_properties(etag=""),
        _blob_properties(etag=b"etag"),
        _blob_properties(metadata=[("elspeth_effect_id", "a" * 64)]),
        _blob_properties(metadata={"elspeth_effect_id": 7}),
        _blob_properties(metadata={"elspeth_effect_id": ""}),
        _blob_properties(content_settings=None),
        _blob_properties(content_settings=SimpleNamespace()),
        _blob_properties(content_settings=SimpleNamespace(content_md5="AQEBAQEBAQEBAQEBAQEBAQ==")),
        _blob_properties(content_settings=SimpleNamespace(content_md5=b"\x01" * 15)),
    ],
)
def test_azure_malformed_blob_properties_are_rejected(properties: object) -> None:
    """A missing, None, or malformed SDK field is precondition evidence, never a raw AttributeError."""
    with pytest.raises(RemoteObjectPreconditionError, match=r"Azure blob"):
        AzureBlobSink._observation_from_properties(properties)  # type: ignore[arg-type]


def test_azure_well_formed_blob_properties_parse_into_an_owned_observation() -> None:
    observation = AzureBlobSink._observation_from_properties(
        _blob_properties(content_settings=SimpleNamespace(content_md5=bytearray(b"\x01" * 16)))  # type: ignore[arg-type]
    )

    assert observation.exists is True
    assert observation.size_bytes == 3
    assert observation.etag == '"etag-1"'
    assert observation.effect_id == "a" * 64
    assert observation.checksum_algorithm == "md5"
    assert observation.checksum_b64 == base64.b64encode(b"\x01" * 16).decode("ascii")


def test_azure_prepare_missing_owned_inspection_evidence_raises() -> None:
    store = _AzureStore()
    sink = _azure(store)
    member = _member(0, {"id": 1})
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(effect_id="d1" * 32, target="{}", predecessor_descriptor=None),
        _CTX,
    )
    evidence = dict(inspection.evidence)
    evidence.pop("predecessor_declared")
    corrupt_inspection = replace(inspection, evidence=evidence)

    with pytest.raises(KeyError, match="predecessor_declared"):
        sink.prepare_effect(
            SinkEffectPrepareRequest(
                effect_id="d1" * 32,
                effect_input=SinkEffectPipelineMembersInput(
                    members=(member,), target_snapshot_members=(member,), target_delivered_member_count=1
                ),
                inspection=corrupt_inspection,
            ),
            _CTX,
        )


@pytest.mark.parametrize("control", [GeneratorExit(), AssertionError("our bug"), NotImplementedError("our bug")])
def test_azure_external_call_programmer_failures_escape(control: BaseException) -> None:
    store = _AzureStore()
    sink = _azure(store)
    store.control = control

    with pytest.raises(type(control)):
        sink.inspect_effect(
            SinkEffectInspectionRequest(effect_id="d2" * 32, target="{}", predecessor_descriptor=None),
            _CTX,
        )


def test_azure_local_stage_open_failure_is_not_an_unknown_remote_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _AzureStore()
    sink = _azure(store)
    member = _member(0, {"id": 1})
    plan = _prepare(sink, effect_id="d3" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    original_open = Path.open
    failure = OSError("local stage race")
    stage_open_count = 0

    def fail_stage_open(path: Path, *args: object, **kwargs: object) -> Any:
        nonlocal stage_open_count
        if path == stage:
            stage_open_count += 1
            if stage_open_count == 2:
                raise failure
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_stage_open)
    with pytest.raises(OSError) as exc_info:
        sink.commit_effect(plan, _CTX)
    assert exc_info.value is failure
    assert all(request["operation"] != "upload" for request in store.requests)


def test_azure_effect_diverts_fixed_schema_extra_and_publishes_good_rows() -> None:
    store = _AzureStore()
    good = _member(0, {"id": 1, "name": "Ada"})
    bad = _member(1, {"id": 2, "name": "Grace", "extra": "bad"})
    sink = _azure(
        store,
        format="csv",
        blob_path="out.csv",
        schema={"mode": "fixed", "fields": ["id: int", "name: str"]},
    )

    plan = _prepare(
        sink,
        effect_id="4" * 64,
        current=(good, bad),
        target_snapshot=(good, bad),
    )
    result = sink.commit_effect(plan, _CTX)

    assert result.accepted_ordinals == (0,)
    assert result.diverted_ordinals == (1,)
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)
    assert store.value is not None
    assert store.value.body.decode() == "id,name\r\n1,Ada\r\n"

    reconciled = _azure(
        store,
        format="csv",
        blob_path="out.csv",
        schema={"mode": "fixed", "fields": ["id: int", "name: str"]},
    ).reconcile_effect(plan, _CTX)
    assert reconciled.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert reconciled.accepted_ordinals is None
    assert reconciled.diverted_ordinals is None


@pytest.mark.parametrize(
    ("factory", "expected_reason"),
    [
        (_azure, "CSV encoding (ascii) failed: UnicodeEncodeError"),
        (_s3, "CSV record could not be encoded safely"),
    ],
    ids=["azure_blob", "aws_s3"],
)
def test_remote_csv_encoding_diversion_reason_is_value_free(factory: Any, expected_reason: str) -> None:
    """The recorded diversion reason names the codec and failure kind, never a fragment of the value.

    ``UnicodeEncodeError``'s own text quotes the character it could not
    encode ("can't encode character '\\xe9' in position 9"), a piece of the
    row's value; the reason must not carry it.
    """
    store = _AzureStore() if factory is _azure else _S3Store()
    good = _member(0, {"id": 1, "name": "Ada"})
    bad = _member(1, {"id": 2, "name": "SNTL_RMT_é_7731"})
    options: dict[str, object] = {"format": "csv", "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]}}
    if factory is _azure:
        options.update(blob_path="out.csv", csv_options={"encoding": "ascii"})
    else:
        options.update(key="out.csv", csv_options={"encoding": "ascii"})
    sink = factory(store, **options)

    plan = _prepare(sink, effect_id="5" * 64, current=(good, bad), target_snapshot=(good, bad))

    assert plan.safe_evidence["diverted_ordinals"] == (1,)
    reason = sink._get_diversions()[0].reason
    assert reason == expected_reason
    assert sink._get_diversions()[0].kind.value == "output_encoding_failed"
    for fragment in ("SNTL_RMT", "é", "\\xe9", "position"):
        assert fragment not in reason


def test_s3_csv_effect_applies_display_headers_before_serialization() -> None:
    """Custom display headers must not reject rows keyed by pipeline names (elspeth-3718ff4c28)."""
    store = _S3Store()
    sink = _s3(
        store,
        key="runs/{{ run_id }}/{{ timestamp }}/out.csv",
        format="csv",
        headers={"id": "ID", "name": "Name"},
    )
    members = (
        _member(0, {"id": "1", "name": "Ada"}),
        _member(1, {"id": "2", "name": "Grace"}),
    )

    plan = _prepare(sink, effect_id="5" * 64, current=members, target_snapshot=members)

    assert plan.safe_evidence["accepted_ordinals"] == (0, 1)
    assert plan.safe_evidence["diverted_ordinals"] == ()

    sink.commit_effect(plan, _CTX)
    assert store.value is not None
    assert store.value.body.decode("utf-8") == "ID,Name\r\n1,Ada\r\n2,Grace\r\n"


def test_remote_effect_evidence_rejects_missing_or_invalid_diversion_attribution() -> None:
    store = _S3Store()
    member = _member(0, {"id": "x" * 100})
    sink = _s3(store, max_record_chars=10)
    plan = _prepare(sink, effect_id="8" * 64, current=(member,), target_snapshot=(member,))

    evidence = dict(plan.safe_evidence)
    evidence.pop("diversion_attribution")
    with pytest.raises(KeyError, match="diversion_attribution"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence)

    evidence = dict(plan.safe_evidence)
    evidence["diversion_attribution"] = ({"ordinal": 0, "reason_hash": "0" * 64, "error_hash": "not-hex"},)
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="diversion attribution"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence)


@pytest.mark.parametrize(
    "missing_key",
    [
        "accepted_ordinals",
        "checksum_algorithm",
        "checksum_b64",
        "diverted_ordinals",
        "format_name",
        "precondition",
        "predecessor_etag",
        "provider",
        "publication_kind",
        "replace_authority",
        "schema",
        "staged_hash",
        "staged_size",
        "staging_path",
        "target",
    ],
)
def test_remote_owned_plan_evidence_requires_every_field(missing_key: str) -> None:
    store = _S3Store()
    member = _member(0, {"id": 1})
    plan = _prepare(_s3(store), effect_id="81" * 32, current=(member,), target_snapshot=(member,))
    evidence = dict(plan.safe_evidence)
    evidence.pop(missing_key)

    with pytest.raises(KeyError, match=missing_key):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence)


@pytest.mark.parametrize(
    "missing_key",
    [
        "schema",
        "effect_id",
        "provider",
        "observed_exists",
        "predecessor_declared",
        "observed_etag",
        "target",
    ],
)
def test_remote_owned_inspection_evidence_requires_every_field(missing_key: str) -> None:
    effect_id = "82" * 32
    inspection = remote_effects.inspect_remote_object(
        provider="aws_s3",
        target="s3://bucket/key",
        request=SinkEffectInspectionRequest(
            effect_id=effect_id,
            target="{}",
            predecessor_descriptor=None,
        ),
        observation=remote_effects.RemoteObjectObservation(
            exists=False,
            etag=None,
            content_hash=None,
            size_bytes=None,
        ),
    )
    evidence = dict(inspection.evidence)
    evidence.pop(missing_key)
    divergent = replace(inspection, evidence=evidence)

    with pytest.raises(KeyError, match=missing_key):
        remote_effects._inspection_values(divergent, effect_id=effect_id, provider="aws_s3")


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_divergent_remote_metadata_is_unknown_and_never_credited(factory: Any) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store)
    member = _member(0, {"id": 1})
    plan = _prepare(sink, effect_id="9" * 64, current=(member,), target_snapshot=(member,))
    sink.commit_effect(plan, _CTX)
    assert store.value is not None
    store.value.metadata.clear()

    result = factory(store).reconcile_effect(plan, _CTX)

    assert result.kind is SinkEffectReconcileKind.UNKNOWN


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_remote_target_timestamp_is_bound_to_run_start(factory: Any) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store)
    inspection = sink.inspect_effect(
        SinkEffectInspectionRequest(effect_id="f" * 64, target="{}", predecessor_descriptor=None),
        _CTX,
    )
    assert "2026-07-16T03:04:05.678901+00:00" in inspection.reference


def test_stale_sweep_removes_crashed_building_spool_files(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    provider_dir = tmp_path / "aws_s3"
    provider_dir.mkdir()
    stale_building = provider_dir / f".{'2' * 64}.body.abc123.building"
    stale_building.write_bytes(b"crashed")
    fresh_building = provider_dir / f".{'3' * 64}.body.def456.building"
    fresh_building.write_bytes(b"in-flight")
    stage = provider_dir / f"{'4' * 64}.body"
    stage.write_bytes(b"staged")
    old = time.time() - 2 * 60 * 60
    for path in (stale_building, stage):
        os.utime(path, (old, old))

    removed = remote_effects.cleanup_stale_remote_spool_building_files(provider_dir)

    # The one-hour mtime bound is the only shield for a concurrent in-flight
    # _write_stage temp in this spool; its writes keep the mtime fresh.
    assert removed == 1
    assert not stale_building.exists()
    assert fresh_building.exists()
    assert stage.exists()


def test_prepare_sweeps_stale_crashed_building_spool_files(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    provider_dir = tmp_path / "aws_s3"
    provider_dir.mkdir()
    stale_building = provider_dir / f".{'5' * 64}.body.abc123.building"
    stale_building.write_bytes(b"crashed")
    old = time.time() - 2 * 60 * 60
    os.utime(stale_building, (old, old))
    store = _S3Store()
    member = _member(0, {"id": 1})

    _prepare(_s3(store), effect_id="6" * 64, current=(member,), target_snapshot=(member,))

    assert not stale_building.exists()


def test_effect_plan_body_is_durable_and_not_process_local(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    member = _member(0, {"id": 1})
    plan = _prepare(_s3(store), effect_id="1" * 64, current=(member,), target_snapshot=(member,))
    stage = plan.safe_evidence["staging_path"]
    assert isinstance(stage, str)
    with open(stage, "rb") as stream:
        assert isinstance(stream, io.BufferedReader)
        assert json.load(stream) == [{"id": 1}]
    assert "payload" not in plan.safe_evidence


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_remote_commit_removes_effect_body_spool(factory: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Successful finalization must not leave body spools on disk (elspeth-6543d78f06)."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store() if factory is _s3 else _AzureStore()
    member = _member(0, {"id": 1})
    sink = factory(store)
    plan = _prepare(sink, effect_id="a1" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    assert stage.exists()

    sink.commit_effect(plan, _CTX)

    assert store.value is not None
    assert not stage.exists()


def test_reconcile_applied_exact_removes_effect_body_spool(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconciling an applied effect must clean its body spool (elspeth-6543d78f06)."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    member = _member(0, {"id": 1})
    sink = _s3(store)
    plan = _prepare(sink, effect_id="b2" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    store.response_loss = True
    with pytest.raises(RuntimeError, match="outcome is unknown"):
        sink.commit_effect(plan, _CTX)
    assert stage.exists()

    result = _s3(store).reconcile_effect(plan, _CTX)

    assert result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert not stage.exists()


def test_reconcile_not_applied_keeps_effect_body_spool_for_retry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unapplied effect keeps its durable body so commit can still run (elspeth-6543d78f06)."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    member = _member(0, {"id": 1})
    plan = _prepare(_s3(store), effect_id="c3" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))

    result = _s3(store).reconcile_effect(plan, _CTX)

    assert result.kind is SinkEffectReconcileKind.NOT_APPLIED
    assert stage.exists()


def test_effect_spool_defaults_to_project_local_durable_root(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without an explicit override the spool must be co-durable with the
    project state, not a /tmp directory that reboots and tmp-cleaners empty
    while the PREPARED plan survives in the landscape DB (elspeth-501ce2e9e9)."""
    monkeypatch.delenv("ELSPETH_EFFECT_SPOOL_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    store = _S3Store()
    member = _member(0, {"id": 1})
    plan = _prepare(_s3(store), effect_id="d4" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    assert stage.is_file()
    assert (tmp_path / ".elspeth" / "sink-effect-spool").resolve() in stage.parents


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_restage_rebuilds_missing_stage_for_commit(factory: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lost staged body is re-derived from members and committed (elspeth-501ce2e9e9)."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store() if factory is _s3 else _AzureStore()
    member = _member(0, {"id": 1})
    sink = factory(store)
    plan = _prepare(sink, effect_id="e5" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    stage.unlink()

    effect_input = SinkEffectPipelineMembersInput(members=(member,), target_snapshot_members=(member,), target_delivered_member_count=1)
    sink.restage_effect(plan, effect_input, _CTX)

    assert stage.is_file()
    sink.commit_effect(plan, _CTX)
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}]


def test_restage_leaves_present_stage_untouched(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Restage is repair, not re-preparation: a present stage short-circuits
    before any re-serialization, so even divergent input cannot rewrite it."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    member = _member(0, {"id": 1})
    sink = _s3(store)
    plan = _prepare(sink, effect_id="f6" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    original = stage.read_bytes()

    tampered = _member(0, {"id": 2})
    sink.restage_effect(
        plan,
        SinkEffectPipelineMembersInput(members=(tampered,), target_snapshot_members=(tampered,), target_delivered_member_count=1),
        _CTX,
    )

    assert stage.read_bytes() == original


def test_restage_fails_closed_on_divergent_rederivation(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-derived bytes that do not hash to the plan's staged_hash must not be
    committed: the stage stays absent and commit keeps failing closed."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    member = _member(0, {"id": 1})
    sink = _s3(store)
    plan = _prepare(sink, effect_id="a7" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    stage.unlink()

    tampered = _member(0, {"id": 2})
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="diverges from the durable plan"):
        sink.restage_effect(
            plan,
            SinkEffectPipelineMembersInput(members=(tampered,), target_snapshot_members=(tampered,), target_delivered_member_count=1),
            _CTX,
        )

    assert not stage.exists()
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="body is unavailable"):
        sink.commit_effect(plan, _CTX)
    assert store.value is None


def test_restage_fails_closed_on_divergent_partition(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-derivation whose accepted/diverted partition differs from the plan
    is refused before any bytes are staged."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    store = _S3Store()
    sink = _s3(store, max_record_chars=50)
    member = _member(0, {"id": 1})
    plan = _prepare(sink, effect_id="b8" * 32, current=(member,), target_snapshot=(member,))
    stage = Path(str(plan.safe_evidence["staging_path"]))
    stage.unlink()

    oversize = _member(0, {"id": "x" * 100})
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="partition diverges"):
        sink.restage_effect(
            plan,
            SinkEffectPipelineMembersInput(members=(oversize,), target_snapshot_members=(oversize,), target_delivered_member_count=1),
            _CTX,
        )
    assert not stage.exists()


# ---------------------------------------------------------------------------
# Content-identity idempotence (elspeth-9a78b3a02f): reaffirmed no-op vs.
# genuine collision, decided at prepare from the full verified-identity set.
# ---------------------------------------------------------------------------


def _raw_prepare(
    *,
    effect_id: str,
    provider: str,
    body: bytes,
    checksum_algorithm: str,
    observation: remote_effects.RemoteObjectObservation,
    predecessor_descriptor: ArtifactDescriptor | None = None,
    allow_replace: bool = False,
) -> Any:
    inspection = remote_effects.inspect_remote_object(
        provider=provider,
        target="s3://bucket/key" if provider == "aws_s3" else "azure://container/blob",
        request=SinkEffectInspectionRequest(
            effect_id=effect_id,
            target="{}",
            predecessor_descriptor=predecessor_descriptor,
        ),
        observation=observation,
    )
    return remote_effects.prepare_remote_object(
        effect_id=effect_id,
        provider=provider,
        inspection=inspection,
        body_chunks=(body,),
        format_name="json",
        max_bytes=4096,
        accepted_ordinals=(0,),
        diverted_ordinals=(),
        predecessor_descriptor=predecessor_descriptor,
        checksum_algorithm=checksum_algorithm,
        allow_replace=allow_replace,
    )


def _genesis_identity(*, effect_id: str, provider: str, body: bytes, checksum_algorithm: str) -> tuple[str, int, str]:
    """Prepare against an absent target to learn the exact staged identity."""
    plan = _raw_prepare(
        effect_id=effect_id,
        provider=provider,
        body=body,
        checksum_algorithm=checksum_algorithm,
        observation=remote_effects.RemoteObjectObservation(False, None, None, None),
    )
    checksum_b64 = plan.safe_evidence["checksum_b64"]
    assert isinstance(checksum_b64, str)
    return plan.payload_hash, len(body), checksum_b64


@pytest.mark.parametrize(
    ("provider", "checksum_algorithm"),
    [("aws_s3", "sha256"), ("azure_blob", "md5")],
)
def test_reaffirmed_noop_recognizes_independently_reprepared_identical_content(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, provider: str, checksum_algorithm: str
) -> None:
    """A second, independent effect for identical content must no-op, not collide."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    body = b'{"id":1}'
    staged_hash, staged_size, checksum_b64 = _genesis_identity(
        effect_id="a" * 64, provider=provider, body=body, checksum_algorithm=checksum_algorithm
    )

    present = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"existing-etag"',
        content_hash=staged_hash,
        size_bytes=staged_size,
        effect_id=None,
        plan_hash=None,
        protocol_version="sink-effect-v1",
        checksum_algorithm=checksum_algorithm,
        checksum_b64=checksum_b64,
    )
    plan = _raw_prepare(
        effect_id="b" * 64,
        provider=provider,
        body=body,
        checksum_algorithm=checksum_algorithm,
        observation=present,
        allow_replace=False,
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.safe_evidence["publication_kind"] == "reaffirmed"
    assert plan.safe_evidence["replace_authority"] == "none"
    assert plan.safe_evidence["precondition"] == "if_none_match"
    assert plan.safe_evidence["predecessor_etag"] is None
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == staged_hash
    assert plan.expected_descriptor.size_bytes == staged_size
    assert not Path(str(plan.safe_evidence["staging_path"])).exists()


def test_reaffirmed_prepare_surfaces_owned_stage_cleanup_failure(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed unlink of the code-owned stage is an anomaly that surfaces.

    The old contract swallowed the OSError behind a log line, making a spool
    that can no longer be cleaned indistinguishable from a healthy one. The
    cleanup failure now propagates instead of being traded for the reaffirmed
    plan."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    body = b'{"id":1}'
    staged_hash, staged_size, checksum_b64 = _genesis_identity(
        effect_id="1" * 64,
        provider="aws_s3",
        body=body,
        checksum_algorithm="sha256",
    )
    target_stage = remote_effects._stage_path("2" * 64, "aws_s3")
    original_unlink = Path.unlink

    def fail_target_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == target_stage:
            raise OSError("owned cleanup failed")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_target_unlink)
    present = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"existing-etag"',
        content_hash=staged_hash,
        size_bytes=staged_size,
        protocol_version="sink-effect-v1",
        checksum_algorithm="sha256",
        checksum_b64=checksum_b64,
    )

    with pytest.raises(OSError, match="owned cleanup failed"):
        _raw_prepare(
            effect_id="2" * 64,
            provider="aws_s3",
            body=body,
            checksum_algorithm="sha256",
            observation=present,
        )


@pytest.mark.parametrize(
    "divergence",
    ["content_hash", "size_bytes", "protocol_version", "checksum_algorithm", "checksum_b64"],
)
def test_reaffirm_requires_the_full_verified_identity_set_not_partial_match(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, divergence: str
) -> None:
    """Metadata-only or partial equality must never be credited as identity proof."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    body = b'{"id":1}'
    staged_hash, staged_size, checksum_b64 = _genesis_identity(
        effect_id="c" * 64, provider="aws_s3", body=body, checksum_algorithm="sha256"
    )
    fields: dict[str, object] = {
        "content_hash": staged_hash,
        "size_bytes": staged_size,
        "protocol_version": "sink-effect-v1",
        "checksum_algorithm": "sha256",
        "checksum_b64": checksum_b64,
    }
    if divergence == "content_hash":
        fields["content_hash"] = "f" * 64
    elif divergence == "size_bytes":
        fields["size_bytes"] = staged_size + 1
    elif divergence == "protocol_version":
        fields["protocol_version"] = None
    elif divergence == "checksum_algorithm":
        fields["checksum_algorithm"] = None
        fields["checksum_b64"] = None
    else:
        fields["checksum_b64"] = base64.b64encode(b"\x00" * 32).decode("ascii")
    present = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"existing-etag"',
        content_hash=cast_str_or_none(fields["content_hash"]),
        size_bytes=cast_int_or_none(fields["size_bytes"]),
        effect_id=None,
        plan_hash=None,
        protocol_version=cast_str_or_none(fields["protocol_version"]),
        checksum_algorithm=cast_str_or_none(fields["checksum_algorithm"]),
        checksum_b64=cast_str_or_none(fields["checksum_b64"]),
    )

    with pytest.raises(remote_effects.RemoteObjectCollisionError):
        _raw_prepare(
            effect_id="d" * 64,
            provider="aws_s3",
            body=body,
            checksum_algorithm="sha256",
            observation=present,
            allow_replace=False,
        )

    assert not remote_effects._stage_path("d" * 64, "aws_s3").exists()


def test_collision_prepare_surfaces_owned_stage_cleanup_failure(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stage-cleanup failure on the collision path surfaces as the raised error.

    The collision branch removes the code-owned stage before raising its
    typed error; a cleanup failure there is an anomaly in the owned spool
    namespace and propagates instead of being reduced to a log line."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    target_stage = remote_effects._stage_path("3" * 64, "aws_s3")
    original_unlink = Path.unlink

    def fail_target_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == target_stage:
            raise OSError("owned cleanup failed")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_target_unlink)
    foreign = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"foreign"',
        content_hash=None,
        size_bytes=len(b'{"id":1}'),
    )

    with pytest.raises(OSError, match="owned cleanup failed"):
        _raw_prepare(
            effect_id="3" * 64,
            provider="aws_s3",
            body=b'{"id":1}',
            checksum_algorithm="sha256",
            observation=foreign,
        )


def cast_str_or_none(value: object) -> str | None:
    assert value is None or isinstance(value, str)
    return value


def cast_int_or_none(value: object) -> int | None:
    assert value is None or isinstance(value, int)
    return value


def test_prepare_rejects_foreign_object_without_elspeth_identity_evidence(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pre-existing object with no elspeth metadata is never reaffirmable."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    body = b'{"id":1}'
    foreign = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"foreign-etag"',
        content_hash=None,
        size_bytes=len(body),
        effect_id=None,
        plan_hash=None,
        protocol_version=None,
        checksum_algorithm=None,
        checksum_b64=None,
    )

    with pytest.raises(remote_effects.RemoteObjectCollisionError):
        _raw_prepare(
            effect_id="e" * 64,
            provider="aws_s3",
            body=body,
            checksum_algorithm="sha256",
            observation=foreign,
            allow_replace=False,
        )


def test_prepare_replaces_under_overwrite_config_authority_when_content_differs(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """overwrite=True authorizes an unconditional replace; no comparison is required."""
    monkeypatch.setenv("ELSPETH_EFFECT_SPOOL_DIR", str(tmp_path))
    body = b'{"id":2}'
    existing = remote_effects.RemoteObjectObservation(
        exists=True,
        etag='"existing-etag"',
        content_hash="0" * 64,
        size_bytes=999,
        effect_id=None,
        plan_hash=None,
        protocol_version="sink-effect-v1",
        checksum_algorithm="sha256",
        checksum_b64=base64.b64encode(b"\x00" * 32).decode("ascii"),
    )

    plan = _raw_prepare(
        effect_id="f" * 64,
        provider="aws_s3",
        body=body,
        checksum_algorithm="sha256",
        observation=existing,
        allow_replace=True,
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.PRECOMPUTED
    assert plan.safe_evidence["publication_kind"] == "conditional_replace"
    assert plan.safe_evidence["replace_authority"] == "overwrite_config"
    assert plan.safe_evidence["precondition"] == "if_match"
    assert plan.safe_evidence["predecessor_etag"] == '"existing-etag"'


def test_plan_evidence_round_trips_reaffirmed_replace_authority() -> None:
    evidence = remote_effects.RemoteObjectPlanEvidence(
        provider="aws_s3",
        target="s3://bucket/key",
        staging_path="/tmp/stage",
        precondition="if_none_match",
        predecessor_etag=None,
        staged_hash="a" * 64,
        staged_size=3,
        checksum_algorithm="sha256",
        checksum_b64=base64.b64encode(b"\x01" * 32).decode("ascii"),
        format_name="json",
        accepted_ordinals=(0,),
        diverted_ordinals=(),
        diversion_attribution=(),
        publication_kind="reaffirmed",
        replace_authority="none",
    )
    round_tripped = remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence.as_mapping())
    assert round_tripped == evidence


@pytest.mark.parametrize("bad_authority", ["overwrite", "predecessor", "None"])
def test_plan_evidence_rejects_replace_authority_outside_closed_vocab(bad_authority: str) -> None:
    evidence = dict(
        remote_effects.RemoteObjectPlanEvidence(
            provider="aws_s3",
            target="s3://bucket/key",
            staging_path="/tmp/stage",
            precondition="if_none_match",
            predecessor_etag=None,
            staged_hash="a" * 64,
            staged_size=3,
            checksum_algorithm="sha256",
            checksum_b64=base64.b64encode(b"\x01" * 32).decode("ascii"),
            format_name="json",
            accepted_ordinals=(0,),
            diverted_ordinals=(),
            diversion_attribution=(),
            publication_kind="virtual",
            replace_authority="none",
        ).as_mapping()
    )
    evidence["replace_authority"] = bad_authority
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="replace authority is not closed"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence)


def test_plan_evidence_rejects_conditional_replace_without_authority() -> None:
    evidence = dict(
        remote_effects.RemoteObjectPlanEvidence(
            provider="aws_s3",
            target="s3://bucket/key",
            staging_path="/tmp/stage",
            precondition="if_match",
            predecessor_etag='"etag"',
            staged_hash="a" * 64,
            staged_size=3,
            checksum_algorithm="sha256",
            checksum_b64=base64.b64encode(b"\x01" * 32).decode("ascii"),
            format_name="json",
            accepted_ordinals=(0,),
            diverted_ordinals=(),
            diversion_attribution=(),
            publication_kind="conditional_replace",
            replace_authority="overwrite_config",
        ).as_mapping()
    )
    evidence["replace_authority"] = "none"
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="conditional_replace requires"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(evidence)


def test_plan_evidence_rejects_reaffirmed_with_replace_authority_or_if_match() -> None:
    base_kwargs = {
        "provider": "aws_s3",
        "target": "s3://bucket/key",
        "staging_path": "/tmp/stage",
        "staged_hash": "a" * 64,
        "staged_size": 3,
        "checksum_algorithm": "sha256",
        "checksum_b64": base64.b64encode(b"\x01" * 32).decode("ascii"),
        "format_name": "json",
        "accepted_ordinals": (0,),
        "diverted_ordinals": (),
        "diversion_attribution": (),
        "publication_kind": "reaffirmed",
    }
    tampered_authority = dict(
        remote_effects.RemoteObjectPlanEvidence(
            precondition="if_none_match",
            predecessor_etag=None,
            replace_authority="none",
            **base_kwargs,  # type: ignore[arg-type]
        ).as_mapping()
    )
    tampered_authority["replace_authority"] = "overwrite_config"
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="reaffirmed evidence must carry"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(tampered_authority)

    tampered_precondition = dict(
        remote_effects.RemoteObjectPlanEvidence(
            precondition="if_match",
            predecessor_etag='"etag"',
            replace_authority="predecessor_lineage",
            **base_kwargs,  # type: ignore[arg-type]
        ).as_mapping()
    )
    tampered_precondition["publication_kind"] = "reaffirmed"
    tampered_precondition["replace_authority"] = "none"
    # predecessor_etag stays set (a valid if_match pairing) so only the
    # reaffirmed-specific precondition check is exercised here.
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="reaffirmed evidence must carry"):
        remote_effects.RemoteObjectPlanEvidence.from_mapping(tampered_precondition)


# ---------------------------------------------------------------------------
# Sink wiring (elspeth-9a78b3a02f): the inspect-time overwrite=False guard is
# gone; prepare_effect decides reaffirm-vs-collision, and commit_effect
# re-checks replace authority so a stale/replayed plan cannot clobber an
# object under a sink now configured overwrite=False.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_second_independent_sink_reaffirms_identical_content_without_overwrite(factory: Any) -> None:
    """The bug fix: overwrite=False must no-op on an idempotent re-drive of
    identical content instead of hard-rejecting it (elspeth-9a78b3a02f)."""
    store = _S3Store() if factory is _s3 else _AzureStore()
    member = _member(0, {"id": 1})
    first_sink = factory(store, overwrite=False)
    first_plan = _prepare(first_sink, effect_id="10" * 32, current=(member,), target_snapshot=(member,))
    first_sink.commit_effect(first_plan, _CTX)
    requests_before = len(store.requests)

    second_member = _member(0, {"id": 1})
    second_sink = factory(store, overwrite=False)
    second_plan = _prepare(second_sink, effect_id="11" * 32, current=(second_member,), target_snapshot=(second_member,))

    assert second_plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert second_plan.safe_evidence["publication_kind"] == "reaffirmed"
    assert second_plan.safe_evidence["replace_authority"] == "none"
    assert second_plan.expected_descriptor == first_plan.expected_descriptor
    write_op = "put" if factory is _s3 else "upload"
    assert [request for request in store.requests[requests_before:] if request["operation"] == write_op] == []


def test_s3_second_independent_sink_rejects_true_collision_without_overwrite() -> None:
    store = _S3Store()
    member = _member(0, {"id": 1})
    first_sink = _s3(store, overwrite=False)
    first_plan = _prepare(first_sink, effect_id="12" * 32, current=(member,), target_snapshot=(member,))
    first_sink.commit_effect(first_plan, _CTX)

    different_member = _member(0, {"id": 999})
    second_sink = _s3(store, overwrite=False)
    with pytest.raises(S3ConditionalWriteRejectedError):
        _prepare(second_sink, effect_id="13" * 32, current=(different_member,), target_snapshot=(different_member,))
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}]


def test_azure_second_independent_sink_rejects_true_collision_without_overwrite() -> None:
    store = _AzureStore()
    member = _member(0, {"id": 1})
    first_sink = _azure(store, overwrite=False)
    first_plan = _prepare(first_sink, effect_id="14" * 32, current=(member,), target_snapshot=(member,))
    first_sink.commit_effect(first_plan, _CTX)

    different_member = _member(0, {"id": 999})
    second_sink = _azure(store, overwrite=False)
    with pytest.raises(remote_effects.RemoteObjectCollisionError):
        _prepare(second_sink, effect_id="15" * 32, current=(different_member,), target_snapshot=(different_member,))
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}]


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_predecessor_lineage_authorizes_replace_even_without_overwrite_config(factory: Any) -> None:
    """The resume/predecessor lane must keep working under overwrite=False:
    declared lineage is its own replace authority (elspeth-9a78b3a02f)."""
    store = _S3Store() if factory is _s3 else _AzureStore()
    first_member = _member(0, {"id": 1})
    first_sink = factory(store, overwrite=False)
    first_plan = _prepare(first_sink, effect_id="16" * 32, current=(first_member,), target_snapshot=(first_member,))
    first_result = first_sink.commit_effect(first_plan, _CTX)

    second_member = _member(1, {"id": 2}, identity=1)
    second_current = _member(0, {"id": 2}, identity=1)
    second_sink = factory(store, overwrite=False)
    second_plan = _prepare(
        second_sink,
        effect_id="17" * 32,
        current=(second_current,),
        target_snapshot=(first_member, second_member),
        predecessor=first_result.descriptor,
    )

    assert second_plan.safe_evidence["publication_kind"] == "conditional_replace"
    assert second_plan.safe_evidence["replace_authority"] == "predecessor_lineage"
    second_sink.commit_effect(second_plan, _CTX)
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": 1}, {"id": 2}]


def test_s3_commit_rejects_a_stale_overwrite_config_authority_plan() -> None:
    """Closing the blind IfMatch hole: a plan sealed under overwrite=True
    must not replace under a sink now configured overwrite=False, even
    though the provider conditional alone would accept it (elspeth-9a78b3a02f)."""
    store = _S3Store()
    seed_member = _member(0, {"id": "seed"})
    seed_sink = _s3(store, overwrite=True)
    seed_plan = _prepare(seed_sink, effect_id="18" * 32, current=(seed_member,), target_snapshot=(seed_member,))
    seed_sink.commit_effect(seed_plan, _CTX)

    differing_member = _member(0, {"id": "replacement"})
    permissive_sink = _s3(store, overwrite=True)
    plan = _prepare(permissive_sink, effect_id="19" * 32, current=(differing_member,), target_snapshot=(differing_member,))
    assert plan.safe_evidence["replace_authority"] == "overwrite_config"
    assert plan.safe_evidence["precondition"] == "if_match"

    strict_sink = _s3(store, overwrite=False)
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="commit authority"):
        strict_sink.commit_effect(plan, _CTX)
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": "seed"}]


def test_azure_commit_rejects_a_stale_overwrite_config_authority_plan() -> None:
    """Azure counterpart of the blind IfMatch hole closure (elspeth-9a78b3a02f)."""
    store = _AzureStore()
    seed_member = _member(0, {"id": "seed"})
    seed_sink = _azure(store, overwrite=True)
    seed_plan = _prepare(seed_sink, effect_id="1a" * 32, current=(seed_member,), target_snapshot=(seed_member,))
    seed_sink.commit_effect(seed_plan, _CTX)

    differing_member = _member(0, {"id": "replacement"})
    permissive_sink = _azure(store, overwrite=True)
    plan = _prepare(permissive_sink, effect_id="1b" * 32, current=(differing_member,), target_snapshot=(differing_member,))
    assert plan.safe_evidence["replace_authority"] == "overwrite_config"
    assert plan.safe_evidence["precondition"] == "if_match"

    strict_sink = _azure(store, overwrite=False)
    with pytest.raises(remote_effects.RemoteObjectPreconditionError, match="commit authority"):
        strict_sink.commit_effect(plan, _CTX)
    assert store.value is not None
    assert json.loads(store.value.body) == [{"id": "seed"}]


@pytest.mark.parametrize("factory", [_s3, _azure])
def test_remote_sinks_have_no_process_local_publication_authority(factory: Any) -> None:
    store = _S3Store() if factory is _s3 else _AzureStore()
    sink = factory(store)
    for obsolete in (
        "_buffered_rows",
        "_resolved_key",
        "_remote_etag",
        "_confirmed_artifact",
        "_resolved_blob_path",
        "_has_uploaded",
    ):
        with pytest.raises(AttributeError):
            object.__getattribute__(sink, obsolete)
    with pytest.raises(RuntimeError, match="effect coordinator"):
        sink.write([{"id": 1}], SimpleNamespace(run_id="run", contract=None, landscape=None, operation_id="op"))


def test_remote_stale_sweep_surfaces_unreadable_building_entries(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-ENOENT lstat failure on a code-owned spool building name propagates."""
    building = Path(tmp_path) / ".e.body.tmp123.building"
    building.write_bytes(b"crashed")
    original_lstat = Path.lstat

    def deny(path: Path, *args: object, **kwargs: object) -> object:
        if path == building:
            raise PermissionError(13, "denied")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", deny)

    with pytest.raises(PermissionError):
        remote_effects.cleanup_stale_remote_spool_building_files(Path(tmp_path))
