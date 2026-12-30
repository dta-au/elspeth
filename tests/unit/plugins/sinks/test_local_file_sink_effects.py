"""Real-filesystem proofs for recoverable local sink effects."""

from __future__ import annotations

import csv
import fcntl
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from inspect import signature
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.contracts.hashing import canonical_json, canonical_json_loads, stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.sink_effects import (
    RestrictedSinkEffectContext,
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionRequest,
    SinkEffectMember,
    SinkEffectPipelineMembersInput,
    SinkEffectPrepareRequest,
    SinkEffectReconcileKind,
    guard_publication_wait,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.orchestrator.preflight import validate_sink_effect_capability
from elspeth.plugins.infrastructure import display_headers
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode
from elspeth.plugins.sinks import _local_file_effects as local_effects
from elspeth.plugins.sinks._diversion_attribution import build_diversion_attribution
from elspeth.plugins.sinks.csv_sink import CSVRowRejectedError, CSVSink
from elspeth.plugins.sinks.document_sink import DocumentSink
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sinks.text_sink import TextSink
from elspeth.testing import make_field
from tests.fixtures.base_classes import inject_write_failure

_SCHEMA = {"mode": "observed"}
_CTX = RestrictedSinkEffectContext(
    run_id="run-1",
    run_started_at=datetime(2026, 7, 16, tzinfo=UTC),
    operation_id="operation-1",
    sink_node_id="sink-1",
)


def _member(ordinal: int, row: dict[str, object], *, generation: str = "token") -> SinkEffectMember:
    row_bytes = canonical_json(row).encode("utf-8")
    return SinkEffectMember(
        ordinal=ordinal,
        token_id=f"{generation}-{ordinal}",
        row_id=f"{generation}-row-{ordinal}",
        ingest_sequence=ordinal,
        lineage_json="[]",
        lineage_hash=sha256(b"[]").hexdigest(),
        payload_hash=sha256(row_bytes).hexdigest(),
        row=row,
        member_effect_id=sha256(f"member-{generation}-{ordinal}-{row_bytes!r}".encode()).hexdigest(),
    )


def _prepare(
    sink: CSVSink | DocumentSink | JSONSink | TextSink,
    *,
    effect_id: str,
    rows: list[dict[str, object]],
    predecessor=None,
    first_publication=None,
    predecessor_rows: list[dict[str, object]] | None = None,
    fallback: bool = False,
):
    members = tuple(_member(index, row) for index, row in enumerate(rows))
    if fallback:
        members = tuple(replace(member, primary_effect_id="e" * 64) for member in members)
    if predecessor_rows:
        # Mirror the coordinator's cumulative snapshot: finalized predecessor
        # members first, then the current partition, with contiguous ordinals.
        predecessor_members = tuple(_member(index, row, generation="predecessor") for index, row in enumerate(predecessor_rows))
        if fallback:
            predecessor_members = tuple(replace(member, primary_effect_id="e" * 64) for member in predecessor_members)
        snapshot = tuple(replace(member, ordinal=ordinal) for ordinal, member in enumerate((*predecessor_members, *members)))
    else:
        snapshot = members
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
                members=members, target_snapshot_members=snapshot, target_delivered_member_count=len(snapshot)
            ),
            inspection=inspection,
            first_publication=first_publication,
        ),
        _CTX,
    )


def _stage_path(plan) -> Path:
    return Path(str(plan.safe_evidence["staging_path"]))


def _expected_diversion_attribution(sink: CSVSink | JSONSink | TextSink) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "ordinal": diversion.row_index,
            "reason_hash": stable_hash({"diversion_reason": diversion.reason}),
            "error_hash": compute_error_hash(diversion.reason),
        }
        for diversion in sink._get_diversions()
    )


_FLEXIBLE = {"mode": "flexible", "fields": ["id: str", "name: str"]}


def _custom_sink(path: Path, fmt: str, schema, **options):
    config = {"path": str(path), "headers": {"id": "ID", "name": "NAME"}, "schema": schema, **options}
    return inject_write_failure(CSVSink(config) if fmt == "csv" else JSONSink({**config, "format": fmt}))


@pytest.mark.parametrize("fmt", ["csv", "json", "jsonl"])
@pytest.mark.parametrize("schema", [_SCHEMA, _FLEXIBLE])
@pytest.mark.parametrize("bad", [(0,), (1,), (0, 1, 2)])
def test_custom_header_refusal_is_per_row(tmp_path: Path, fmt: str, schema, bad: tuple[int, ...]) -> None:
    target = tmp_path / f"out.{fmt}"
    sink = _custom_sink(target, fmt, schema)
    rows: list[dict[str, object]] = [{"id": str(i), "name": "Ada"} for i in range(3)]
    for i in bad:
        rows[i]["note"] = "private"
    plan = _prepare(sink, effect_id="a" * 64, rows=rows)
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
        assert not target.exists()
        return
    sink.commit_effect(plan, _CTX)
    lines = target.read_text().splitlines()
    if fmt == "csv":
        written = list(csv.DictReader(lines))
    else:
        written = json.loads(target.read_text()) if fmt == "json" else [json.loads(line) for line in lines]
    assert written == [{"ID": str(i), "NAME": "Ada"} for i in accepted]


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
def test_missing_declared_header_still_stops_preparation(tmp_path: Path, fmt: str, schema, field: str) -> None:
    if fmt == "csv" and schema["mode"] != "observed":
        with pytest.raises(PluginConfigError, match="Map every declared CSV field in headers or use headers: normalized"):
            _custom_sink(tmp_path / "out.csv", fmt, schema, headers={"id": "ID"})
        assert not (tmp_path / "out.csv").exists()
        return
    sink = _custom_sink(tmp_path / f"out.{fmt}", fmt, schema, headers={"id": "ID"})
    with pytest.raises(ValueError, match=f"CUSTOM header mode has no mapping for field '{field}'"):
        _prepare(sink, effect_id="a" * 64, rows=[{"id": "1", field: "Ada"}])
    assert not sink._get_diversions()


@pytest.mark.parametrize("fmt", ["json", "jsonl"])
def test_optional_header_is_needed_only_when_a_row_carries_the_field(tmp_path: Path, fmt: str) -> None:
    schema = {"mode": "flexible", "fields": ["id: str", "name: str?"]}
    path = tmp_path / f"out.{fmt}"
    sink = _custom_sink(path, fmt, schema, headers={"id": "ID"})
    rows: list[dict[str, object]] = [{"id": "1"}, {"id": "2"}]
    sink.commit_effect(_prepare(sink, effect_id="a" * 64, rows=rows), _CTX)
    written = json.loads(path.read_text()) if fmt == "json" else [json.loads(line) for line in path.read_text().splitlines()]
    assert written == [{"ID": "1"}, {"ID": "2"}]

    sink = _custom_sink(tmp_path / f"other.{fmt}", fmt, schema, headers={"id": "ID"})
    rows[1]["name"] = "Ada"
    with pytest.raises(ValueError, match="CUSTOM header mode has no mapping for field 'name'"):
        _prepare(sink, effect_id="b" * 64, rows=rows)
    assert not sink._get_diversions()


@pytest.mark.parametrize("schema", [_SCHEMA, _FLEXIBLE])
def test_csv_append_keeps_existing_unmapped_column(tmp_path: Path, schema) -> None:
    path = tmp_path / "out.csv"
    path.write_text("ID,NAME,note\n1,Ada,old\n")
    sink = _custom_sink(path, "csv", schema, mode="append")
    plan = _prepare(sink, effect_id="a" * 64, rows=[{"id": "2", "name": "Bob", "note": "new"}])
    assert sink.commit_effect(plan, _CTX).accepted_ordinals == (0,)
    assert not sink._get_diversions()
    assert path.read_text().splitlines() == ["ID,NAME,note", "1,Ada,old", "2,Bob,new"]


@pytest.mark.parametrize("fmt", ["csv", "jsonl"])
@pytest.mark.parametrize("marker", ["__diverted_from", "__diversion_reason", "__diversion_timestamp"])
def test_fixed_append_counts_declared_marker_once(tmp_path: Path, fmt: str, marker: str) -> None:
    path = tmp_path / f"out.{fmt}"
    headers = {"id": "ID", marker: "Declared"}
    schema = {"mode": "fixed", "fields": ["id: str", f"{marker}: str"]}
    row = {"id": "1", "__diverted_from": "out", "__diversion_reason": "r", "__diversion_timestamp": "t", "note": "extra"}
    for i in ("1", "2"):
        sink = _custom_sink(path, fmt, schema, mode="append", headers=headers)
        plan = _prepare(sink, effect_id=i * 64, rows=[{**row, "id": i}], fallback=True)
        assert sink.commit_effect(plan, _CTX).accepted_ordinals == (0,)
    if fmt == "csv":
        reader = csv.DictReader(path.read_text().splitlines())
        assert reader.fieldnames is not None and len(reader.fieldnames) == len(set(reader.fieldnames))
        written = list(reader)
    else:
        written = [json.loads(line) for line in path.read_text().splitlines()]
    assert written == [{headers.get(k, k): v for k, v in row.items()} | {"ID": i} for i in ("1", "2")]
    incomplete = dict(written[0])
    del incomplete[next(key for key in incomplete if key.startswith("__"))]
    if fmt == "csv":
        path.write_text(",".join(incomplete) + "\n")
    else:
        path.write_text(json.dumps(incomplete) + "\n")
    assert not sink.validate_output_target().valid


@pytest.mark.parametrize(("fmt", "mode"), [("json", "write"), ("jsonl", "write"), ("jsonl", "append")])
@pytest.mark.parametrize("reverse", [False, True])
def test_json_fallback_collision_refuses_only_that_row(tmp_path: Path, fmt: str, mode: str, reverse: bool) -> None:
    path = tmp_path / f"out.{fmt}"
    sink = _custom_sink(path, fmt, _SCHEMA, headers={"id": "x"}, mode=mode)
    markers = {"__diverted_from": "out", "__diversion_reason": "r", "__diversion_timestamp": "t"}
    pair = {"x": "left", "x__fallback": "right"}
    if reverse:
        pair = dict(reversed(pair.items()))
    bad = {"id": "1", **pair, **markers}
    good = {"id": "2", "x": "kept", **markers}
    plan = _prepare(sink, effect_id="b" * 64, rows=[bad, good], fallback=True)
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)
    assert sink.commit_effect(plan, _CTX).accepted_ordinals == (1,)
    (refusal,) = sink._get_diversions()
    assert refusal.row_index == 0 and refusal.kind.value == "output_schema_mismatch"
    assert refusal.reason == "CSV row contains fields outside the established columns: x__fallback"
    expected = {"x": "2", "x__fallback": "kept", **markers}
    assert json.loads(path.read_text()) == ([expected] if fmt == "json" else expected)


def test_jsonl_append_needs_the_rendered_diversion_marker(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    schema = {"mode": "fixed", "fields": ["id: str", "__diverted_from: str"]}
    headers = {"id": "__diversion_reason", "__diverted_from": "From"}
    row = {"id": "1", "__diverted_from": "out", "__diversion_reason": "r", "__diversion_timestamp": "t"}
    sink = _custom_sink(path, "jsonl", schema, mode="append", headers=headers)
    sink.commit_effect(_prepare(sink, effect_id="a" * 64, rows=[row], fallback=True), _CTX)
    assert sink.validate_output_target().valid
    written = json.loads(path.read_text())
    assert written.pop("__diversion_reason__fallback") == "r"
    path.write_text(json.dumps(written) + "\n")
    assert not sink.validate_output_target().valid


def test_json_resolves_original_headers_once_per_write(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    sink = _custom_sink(path, "jsonl", _SCHEMA, headers="original")
    field = make_field("id", str, original_name="Record ID", required=True, source="declared")
    sink.set_output_contract(SchemaContract(mode="FIXED", fields=(field,), locked=True))
    with patch.object(display_headers, "resolve_headers", wraps=display_headers.resolve_headers) as resolve:
        sink.commit_effect(_prepare(sink, effect_id="a" * 64, rows=[{"id": "1"}, {"id": "2"}]), _CTX)
    assert [json.loads(line) for line in path.read_text().splitlines()] == [{"Record ID": "1"}, {"Record ID": "2"}]
    assert resolve.call_count == 1


def test_jsonl_fallback_names_survive_reordered_rebuild_and_fixed_append(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    headers = {"customer_id": "id"}
    schema = {"mode": "fixed", "fields": ["customer_id: str"]}
    diversion = {"__diverted_from": "out", "__diversion_reason": "r", "__diversion_timestamp": "t"}
    row = {"id": "original", "customer_id": "customer", **diversion}
    expected = {"id": "customer", "id__fallback": "original", **diversion}
    first = _custom_sink(path, "jsonl", schema, headers=headers)
    result = first.commit_effect(_prepare(first, effect_id="a" * 64, rows=[row], fallback=True), _CTX)
    assert result.accepted_ordinals == (0,)
    assert json.loads(path.read_text()) == expected

    # The coordinator stores canonical JSON, which puts customer_id before id.
    stored = canonical_json(row).encode("utf-8")
    restored = canonical_json_loads(stored)
    assert list(restored).index("customer_id") < list(restored).index("id")
    rebuild = _custom_sink(path, "jsonl", schema, headers=headers)
    plan = _prepare(
        rebuild,
        effect_id="b" * 64,
        rows=[{**row, "id": "second"}],
        fallback=True,
        predecessor=result.descriptor,
        predecessor_rows=[restored],
    )
    assert rebuild.commit_effect(plan, _CTX).accepted_ordinals == (0,)
    rebuilt = [expected, {**expected, "id__fallback": "second"}]
    assert [json.loads(line) for line in path.read_text().splitlines()] == rebuilt

    append = _custom_sink(path, "jsonl", schema, headers=headers, mode="append")
    plan = _prepare(append, effect_id="c" * 64, rows=[{**row, "id": "third"}], fallback=True)
    assert append.commit_effect(plan, _CTX).accepted_ordinals == (0,)
    assert [json.loads(line) for line in path.read_text().splitlines()] == [*rebuilt, {**expected, "id__fallback": "third"}]


@pytest.mark.parametrize("custom", [False, True])
def test_fixed_jsonl_appends_after_fallback_but_refuses_foreign_columns(tmp_path: Path, custom: bool) -> None:
    path = tmp_path / "out.jsonl"
    headers = {"id": "ID", "__diverted_from": "From"} if custom else "normalized"
    schema = {"mode": "fixed", "fields": ["id: str"]}
    expected = []
    for i in ("1", "2"):
        sink = _custom_sink(path, "jsonl", schema, mode="append", headers=headers)
        row = {"id": i, "note": "extra", "__diverted_from": "out", "__diversion_reason": "r", "__diversion_timestamp": "t"}
        plan = _prepare(sink, effect_id=i * 64, rows=[row], fallback=True)
        assert sink.commit_effect(plan, _CTX).accepted_ordinals == (0,)
        expected.append(
            {
                ("ID" if custom else "id"): i,
                "note": "extra",
                ("From" if custom else "__diverted_from"): "out",
                "__diversion_reason": "r",
                "__diversion_timestamp": "t",
            }
        )
    assert [json.loads(line) for line in path.read_text().splitlines()] == expected

    foreign = tmp_path / "foreign.jsonl"
    del expected[0]["__diversion_timestamp"]
    foreign.write_text(json.dumps(expected[0]) + "\n")
    sink = _custom_sink(foreign, "jsonl", schema, mode="append", headers=headers)
    with pytest.raises(ValueError, match="JSONL record fields do not match schema"):
        _prepare(sink, effect_id="b" * 64, rows=[{"id": "3"}])


def test_require_all_rows_stops_before_publishing_missing_header(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    sink = _custom_sink(path, "csv", _SCHEMA, require_all_rows=True)
    with pytest.raises(CSVRowRejectedError, match="Row has fields without a custom header: age, note"):
        _prepare(sink, effect_id="a" * 64, rows=[{"id": "1"}, {"id": "2", "note": "private", "age": 2}])
    assert not path.exists()


@pytest.mark.parametrize(("fmt", "mode"), [("csv", "append"), ("jsonl", "append"), ("csv", "write"), ("jsonl", "write"), ("json", "write")])
@pytest.mark.parametrize("schema", [_SCHEMA, _FLEXIBLE])
def test_refuses_only_unmapped_row_in_second_batch(tmp_path: Path, fmt: str, mode: str, schema) -> None:
    path = tmp_path / f"out.{fmt}"
    first = _custom_sink(path, fmt, schema, mode=mode)
    prior: list[dict[str, object]] = [{"id": "0", "name": "Ada"}]
    first_plan = _prepare(first, effect_id="a" * 64, rows=prior)
    result = first.commit_effect(first_plan, _CTX)
    sink = _custom_sink(path, fmt, schema, mode=mode)
    plan = _prepare(
        sink,
        effect_id="b" * 64,
        predecessor=result.descriptor,
        first_publication=first_plan,
        predecessor_rows=prior,
        rows=[{"id": "1", "name": "Bob", "note": "private"}, {"id": "2", "name": "Cam"}],
    )
    assert sink.commit_effect(plan, _CTX).diverted_ordinals == (0,)
    lines = path.read_text().splitlines()
    if fmt == "csv":
        written = list(csv.DictReader(lines))
    else:
        written = json.loads(path.read_text()) if fmt == "json" else [json.loads(line) for line in lines]
    assert written == [{"ID": "0", "NAME": "Ada"}, {"ID": "2", "NAME": "Cam"}]


@pytest.mark.parametrize(
    ("sink", "rows"),
    [
        (
            lambda path: CSVSink({"path": str(path), "schema": _SCHEMA}),
            [{"id": 1}, {"id": 2, "extra": "divert"}],
        ),
        (
            lambda path: TextSink({"path": str(path), "field": "message", "schema": _SCHEMA}),
            [{"message": "accepted"}, {"message": 42}],
        ),
    ],
)
def test_local_effect_plans_persist_exact_diversion_attribution(tmp_path: Path, sink, rows) -> None:
    configured = inject_write_failure(sink(tmp_path / "out"))
    plan = _prepare(configured, effect_id="ae" * 32, rows=rows)

    assert plan.safe_evidence["accepted_ordinals"] == (0,)
    assert plan.safe_evidence["diverted_ordinals"] == (1,)
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(configured)
    [refused] = configured._get_diversions()
    if isinstance(configured, TextSink):
        assert (refused.kind.value, refused.type_fields) == ("output_type_mismatch", ("message",))
    else:
        assert refused.kind.value == "output_schema_mismatch"

    configured.commit_effect(plan, _CTX)
    recovered = configured.reconcile_effect(plan, _CTX)
    assert recovered.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert recovered.accepted_ordinals is None
    assert recovered.diverted_ordinals is None


def test_multiline_value_diverts_every_row_into_a_virtual_zero_byte_descriptor(tmp_path: Path) -> None:
    """Pin the g11 signature: multiline text diverts, and nothing is published.

    A generated announcement is multiline, and TextSink cannot represent a value
    spanning records. Every row diverting leaves ``accepted`` empty, which is the
    one way to reach the virtual no-publication descriptor — so a 0-byte artifact
    carrying the empty-string hash is evidence of diversion, never of a failed
    write (elspeth-afdf55a17c).
    """
    target = tmp_path / "announcement.txt"
    sink = inject_write_failure(TextSink({"path": str(target), "field": "llm_response", "schema": _SCHEMA}))

    plan = _prepare(sink, effect_id="c7" * 32, rows=[{"llm_response": "Announcing the release.\n\nIt ships today."}])

    assert plan.safe_evidence["accepted_ordinals"] == ()
    assert plan.safe_evidence["diverted_ordinals"] == (0,)
    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == sha256(b"").hexdigest()
    assert plan.expected_descriptor.size_bytes == 0
    assert not target.exists()

    diversion = sink._get_diversions()[0]
    assert diversion.reason == "Text values cannot contain CR or LF record separators"
    assert diversion.kind.value == "output_schema_mismatch"
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)


def test_json_effect_plan_persists_exact_diversion_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = inject_write_failure(JSONSink({"path": str(tmp_path / "out.jsonl"), "format": "jsonl", "schema": _SCHEMA}))
    real_dumps = json.dumps

    def reject_selected_row(value, *args, **kwargs):
        if isinstance(value, dict) and value.get("divert") is True:
            raise ValueError("injected canonical-row serialization failure")
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", reject_selected_row)
    plan = _prepare(
        sink,
        effect_id="af" * 32,
        rows=[{"id": 1}, {"id": 2, "divert": True}],
    )

    assert plan.safe_evidence["accepted_ordinals"] == (0,)
    assert plan.safe_evidence["diverted_ordinals"] == (1,)
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)
    assert sink._get_diversions()[0].kind.value == "output_encoding_failed"


def test_json_effect_diverts_a_row_that_cannot_be_encoded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "out.jsonl"
    sink = inject_write_failure(JSONSink({"path": str(target), "format": "jsonl", "schema": _SCHEMA}))
    real_dumps = json.dumps
    encoding_error = UnicodeEncodeError("utf-8", "\udcff", 0, 1, "injected encoding failure")

    class UnencodableJSON(str):
        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            del encoding, errors
            raise encoding_error

    def fail_encoding_for_selected_row(value, *args, **kwargs):
        serialized = real_dumps(value, *args, **kwargs)
        if isinstance(value, dict) and value.get("id") == 2:
            return UnencodableJSON(serialized)
        return serialized

    monkeypatch.setattr(json, "dumps", fail_encoding_for_selected_row)
    plan = _prepare(
        sink,
        effect_id="b0" * 32,
        rows=[{"id": 1}, {"id": 2}],
    )

    assert plan.safe_evidence["accepted_ordinals"] == (0,)
    assert plan.safe_evidence["diverted_ordinals"] == (1,)
    assert _stage_path(plan).read_bytes() == b'{"id": 1}\n'
    # Value-free: the codec's own text quotes the character it could not encode.
    assert sink._get_diversions()[0].reason == "JSON encoding (utf-8) failed: UnicodeEncodeError"
    assert sink._get_diversions()[0].kind.value == "output_encoding_failed"
    assert plan.safe_evidence["diversion_attribution"] == _expected_diversion_attribution(sink)


def test_json_effect_rejects_a_predecessor_row_that_cannot_be_encoded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "out.jsonl"
    config = {"path": str(target), "format": "jsonl", "schema": _SCHEMA}
    first_sink = JSONSink(config)
    first_result = first_sink.commit_effect(
        _prepare(first_sink, effect_id="b1" * 32, rows=[{"id": 1}]),
        _CTX,
    )
    real_dumps = json.dumps
    encoding_error = UnicodeEncodeError("utf-8", "\udcff", 0, 1, "injected encoding failure")

    class UnencodableJSON(str):
        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            del encoding, errors
            raise encoding_error

    def fail_encoding_for_predecessor_row(value, *args, **kwargs):
        serialized = real_dumps(value, *args, **kwargs)
        if isinstance(value, dict) and value.get("id") == 1:
            return UnencodableJSON(serialized)
        return serialized

    monkeypatch.setattr(json, "dumps", fail_encoding_for_predecessor_row)
    second_sink = JSONSink(config)
    expected_message = "Predecessor JSON snapshot is incompatible: JSON encoding (utf-8) failed: UnicodeEncodeError"

    with pytest.raises(ValueError) as exc_info:
        _prepare(
            second_sink,
            effect_id="b2" * 32,
            rows=[{"id": 2}],
            predecessor=first_result.descriptor,
            predecessor_rows=[{"id": 1}],
        )

    assert str(exc_info.value) == expected_message
    # The codec's text (which quotes the row's character) is not chained onto
    # the abort either, so an uncaught one prints no value to stderr.
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_csv_effect_encoding_diversion_reason_is_value_free(tmp_path: Path) -> None:
    """A real codec failure: the reason names the codec and failure kind, never the character or the value."""
    sink = inject_write_failure(CSVSink({"path": str(tmp_path / "out.csv"), "schema": _SCHEMA, "encoding": "ascii"}))

    plan = _prepare(sink, effect_id="b3" * 32, rows=[{"id": 1, "name": "Ada"}, {"id": 2, "name": "SNTL_CSV_é_7731"}])

    assert plan.safe_evidence["diverted_ordinals"] == (1,)
    reason = sink._get_diversions()[0].reason
    assert reason == "CSV encoding (ascii) failed: UnicodeEncodeError"
    for fragment in ("SNTL_CSV", "é", "\\xe9", "position"):
        assert fragment not in reason


def test_csv_effect_thaws_nested_values_before_serialization(tmp_path: Path) -> None:
    sink = inject_write_failure(CSVSink({"path": str(tmp_path / "nested.csv"), "schema": _SCHEMA}))
    plan = _prepare(sink, effect_id="b1" * 32, rows=[{"id": 1, "metadata": {"tags": ["a", "b"]}}])

    with _stage_path(plan).open(newline="", encoding="utf-8") as stream:
        assert list(csv.DictReader(stream)) == [{"id": "1", "metadata": '{"tags": ["a", "b"]}'}]


def test_local_effect_evidence_rejects_missing_or_unmatched_diversion_attribution(tmp_path: Path) -> None:
    sink = inject_write_failure(TextSink({"path": str(tmp_path / "out.txt"), "field": "message", "schema": _SCHEMA}))
    plan = _prepare(sink, effect_id="ad" * 32, rows=[{"message": "accepted"}, {"message": 42}])
    evidence = dict(plan.safe_evidence)
    evidence.pop("diversion_attribution")
    with pytest.raises(KeyError, match="diversion_attribution"):
        local_effects.LocalFileEffectPlanEvidence.from_mapping(evidence)

    evidence = dict(plan.safe_evidence)
    evidence["diversion_attribution"] = ()
    with pytest.raises(local_effects.LocalFilePreconditionError, match="diversion attribution"):
        local_effects.LocalFileEffectPlanEvidence.from_mapping(evidence)


@pytest.mark.parametrize(
    "missing_key",
    [
        "accepted_ordinals",
        "diverted_ordinals",
        "encoding",
        "format_name",
        "lock_path",
        "predecessor_declared",
        "predecessor_exists",
        "predecessor_file_id",
        "predecessor_hash",
        "predecessor_size",
        "publication_kind",
        "schema",
        "staged_file_id",
        "staged_hash",
        "staged_size",
        "staging_path",
        "stream_sequence",
        "target_path",
    ],
)
def test_local_owned_plan_evidence_requires_every_field(tmp_path: Path, missing_key: str) -> None:
    sink = TextSink({"path": str(tmp_path / "out.txt"), "field": "message", "schema": _SCHEMA})
    plan = _prepare(sink, effect_id="a1" * 32, rows=[{"message": "accepted"}])
    evidence = dict(plan.safe_evidence)
    evidence.pop(missing_key)

    with pytest.raises(KeyError, match=missing_key):
        local_effects.LocalFileEffectPlanEvidence.from_mapping(evidence)


@pytest.mark.parametrize(
    ("missing_key", "observed_key"),
    [
        ("schema", None),
        ("effect_id", None),
        ("target_path", None),
        ("observed", None),
        ("predecessor_declared", None),
        ("observed", "exists"),
        ("observed", "hash"),
        ("observed", "size"),
        ("observed", "file_id"),
    ],
)
def test_local_owned_inspection_evidence_requires_every_field(
    tmp_path: Path,
    missing_key: str,
    observed_key: str | None,
) -> None:
    effect_id = "a2" * 32
    inspection = local_effects.inspect_local_effect(
        target_path=tmp_path / "out.txt",
        request=SinkEffectInspectionRequest(
            effect_id=effect_id,
            target="{}",
            predecessor_descriptor=None,
        ),
    )
    evidence = dict(inspection.evidence)
    if observed_key is None:
        evidence.pop(missing_key)
        expected_missing_key = missing_key
    else:
        observed = dict(evidence["observed"])
        observed.pop(observed_key)
        evidence["observed"] = observed
        expected_missing_key = observed_key
    divergent = replace(inspection, evidence=evidence)

    with pytest.raises(KeyError, match=expected_missing_key):
        local_effects._inspection_snapshot(divergent, effect_id=effect_id)


def _assert_plan_really_publishes(plan, rows: list[dict[str, object]]) -> None:
    """Guard the reconciliation cases below against a diverted, no-op plan.

    A sink that diverts every row still returns a plan, and a reconciliation
    assertion made against it passes while proving nothing — there was no
    atomic replace to abandon and no bytes to identify. ``DocumentSink`` makes
    that failure mode reachable rather than hypothetical: hand it more than one
    row and it publishes NO file at all (elspeth-afdf55a17c — a 0-byte result
    is a diversion, never a failed write).
    """
    assert plan.descriptor_mode is not SinkEffectDescriptorMode.NO_PUBLICATION, (
        "the plan publishes nothing, so the reconciliation assertions are vacuous"
    )
    assert plan.safe_evidence["accepted_ordinals"] == tuple(range(len(rows)))
    assert plan.safe_evidence["diverted_ordinals"] == ()


def _document_sink(path: Path) -> DocumentSink:
    return inject_write_failure(DocumentSink({"path": str(path), "field": "message", "encoding": "utf-8", "schema": _SCHEMA}))


# Which shared effect-protocol cases DocumentSink is deliberately absent from,
# so a future reader does not read the gaps as oversights:
#
# - test_local_effect_plans_persist_exact_diversion_attribution asserts a MIXED
#   partition (accepted (0,), diverted (1,)). DocumentSink can never produce
#   one: one row is wholly accepted or wholly diverted, and two or more diverts
#   every row. Its own equivalent is
#   test_many_rows_in_one_effect_divert_every_row_and_publish_nothing in
#   test_document_sink.py, which pins the same diversion_attribution evidence
#   for the all-diverted shape.
# - the append/baseline cases (test_append_*) and
#   test_disjoint_effects_publish_predecessor_then_successor_without_loss do
#   not apply at all: DocumentSink offers no append mode and refuses resume
#   configuration outright, and a second effect diverts its own row rather than
#   extending the document.
# - the *_evidence_requires_every_field cases are parametrized over the missing
#   key and call local_effects directly, so they are sink-agnostic already.


# DocumentSink takes exactly ONE row on purpose in both cases below: it
# publishes only when the cumulative snapshot holds a single member. This is
# not a weakened case — a single verbatim multiline value IS the whole of what
# the sink does, so one row exercises its complete publication path.
@pytest.mark.parametrize(
    ("sink", "rows"),
    [
        pytest.param(
            lambda path: CSVSink({"path": str(path), "schema": _SCHEMA}),
            [{"id": 1}, {"id": 2}],
            id="csv",
        ),
        pytest.param(
            _document_sink,
            [{"message": "Announcement\n\n  * one\n  * two"}],
            id="document",
        ),
    ],
)
def test_abandoned_atomic_replace_reconciles_by_staged_file_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sink,
    rows: list[dict[str, object]],
) -> None:
    """A crash between the replace and the response is recovered by file identity.

    The reconciling sink is a FRESH instance: crash recovery happens in a new
    process, so anything the committing instance held in memory is gone and the
    verdict must come from the filesystem alone.
    """
    target = tmp_path / "out"
    plan = _prepare(sink(target), effect_id="a" * 64, rows=rows)
    _assert_plan_really_publishes(plan, rows)

    def crash_after_replace(_target: Path) -> None:
        raise RuntimeError("lost response")

    monkeypatch.setattr(local_effects, "_after_replace", crash_after_replace)
    with pytest.raises(RuntimeError, match="lost response"):
        sink(target).commit_effect(plan, _CTX)

    result = sink(target).reconcile_effect(plan, _CTX)
    assert result.kind is SinkEffectReconcileKind.APPLIED_WITH_EXACT_DESCRIPTOR
    assert result.descriptor == plan.expected_descriptor


@pytest.mark.parametrize(
    ("sink", "rows"),
    [
        pytest.param(
            lambda path: TextSink({"path": str(path), "field": "message", "schema": _SCHEMA}),
            [{"message": "hello"}],
            id="text",
        ),
        pytest.param(
            _document_sink,
            [{"message": "Announcement\n\n  * one\n  * two"}],
            id="document",
        ),
    ],
)
def test_equal_bytes_from_unrelated_inode_are_unknown(
    tmp_path: Path,
    sink,
    rows: list[dict[str, object]],
) -> None:
    """Identical bytes are NOT proof this effect wrote them.

    Reconciliation is keyed on staged-file identity, not content, so a target
    some other writer happened to fill with the same bytes must grade UNKNOWN
    rather than be claimed as this effect's own publication.
    """
    target = tmp_path / "out.txt"
    plan = _prepare(sink(target), effect_id="b" * 64, rows=rows)
    _assert_plan_really_publishes(plan, rows)
    target.write_bytes(_stage_path(plan).read_bytes())

    result = sink(target).reconcile_effect(plan, _CTX)

    assert result.kind is SinkEffectReconcileKind.UNKNOWN


def test_disjoint_effects_publish_predecessor_then_successor_without_loss(tmp_path: Path) -> None:
    target = tmp_path / "out.csv"
    config = {"path": str(target), "schema": _SCHEMA}
    first_sink = CSVSink(config)
    first = _prepare(first_sink, effect_id="c" * 64, rows=[{"id": 1}])
    first_result = first_sink.commit_effect(first, _CTX)

    second_sink = CSVSink(config)
    second = _prepare(
        second_sink,
        effect_id="d" * 64,
        rows=[{"id": 2}],
        predecessor=first_result.descriptor,
        predecessor_rows=[{"id": 1}],
    )
    second_sink.commit_effect(second, _CTX)

    assert target.read_text() == "id\n1\n2\n"


@pytest.mark.parametrize(
    ("change", "message"),
    [("removed", "predecessor target is absent"), ("rewritten", "predecessor bytes do not match")],
)
def test_the_next_write_refuses_a_missing_or_changed_own_file(tmp_path: Path, change: str, message: str) -> None:
    target = tmp_path / "out.csv"
    sink = CSVSink({"path": str(target), "schema": _SCHEMA})
    first = sink.commit_effect(_prepare(sink, effect_id="c" * 64, rows=[{"id": 1}]), _CTX)
    if change == "removed":
        target.unlink()
    else:
        target.write_text("id\n7\n", encoding="utf-8")

    with pytest.raises(local_effects.LocalFilePreconditionError, match=message):
        _prepare(sink, effect_id="d" * 64, rows=[{"id": 2}], predecessor=first.descriptor, predecessor_rows=[{"id": 1}])


@pytest.mark.parametrize("change", ["removed", "rewritten", "exchanged"])
def test_the_swap_refuses_a_file_that_is_no_longer_the_inspected_one(tmp_path: Path, change: str) -> None:
    target = tmp_path / "out.csv"
    target.write_text("id\n0\n", encoding="utf-8")
    sink = CSVSink({"path": str(target), "schema": _SCHEMA, "mode": "append"})
    plan = _prepare(sink, effect_id="e" * 64, rows=[{"id": 1}])
    if change == "removed":
        target.unlink()
    elif change == "rewritten":
        target.write_text("id\n7\n", encoding="utf-8")
    else:
        copy = tmp_path / "copy"
        copy.write_bytes(target.read_bytes())
        copy.replace(target)
    found = target.read_bytes() if target.exists() else None

    with pytest.raises(local_effects.LocalFilePreconditionError, match="pre-image no longer matches"):
        sink.commit_effect(plan, _CTX)

    assert (target.read_bytes() if target.exists() else None) == found


def test_append_effect_includes_validated_initial_baseline(tmp_path: Path) -> None:
    target = tmp_path / "append.csv"
    target.write_text("id\n0\n")
    sink = CSVSink(
        {
            "path": str(target),
            "schema": _SCHEMA,
            "mode": "append",
            "collision_policy": "append_or_create",
        }
    )
    plan = _prepare(sink, effect_id="da" * 32, rows=[{"id": 1}])
    sink.commit_effect(plan, _CTX)
    assert target.read_text() == "id\n0\n1\n"


def test_append_successor_effects_preserve_pre_run_baseline(tmp_path: Path) -> None:
    """A cumulative successor snapshot must not erase pre-run append content."""
    target = tmp_path / "append.csv"
    target.write_text("id\n0\n")
    config = {
        "path": str(target),
        "schema": _SCHEMA,
        "mode": "append",
        "collision_policy": "append_or_create",
    }
    first_sink = CSVSink(config)
    first = _prepare(first_sink, effect_id="aa" * 32, rows=[{"id": 1}])
    first_result = first_sink.commit_effect(first, _CTX)
    assert target.read_text() == "id\n0\n1\n"

    second_sink = CSVSink(config)
    second = _prepare(
        second_sink,
        effect_id="ab" * 32,
        rows=[{"id": 2}],
        predecessor=first_result.descriptor,
        first_publication=first,
        predecessor_rows=[{"id": 1}],
    )
    second_sink.commit_effect(second, _CTX)
    assert target.read_text() == "id\n0\n1\n2\n"


def test_append_successor_effects_preserve_text_and_json_baselines(tmp_path: Path) -> None:
    text_target = tmp_path / "append.txt"
    text_target.write_text("zero\n")
    text_config = {
        "path": str(text_target),
        "field": "message",
        "schema": _SCHEMA,
        "mode": "append",
        "collision_policy": "append_or_create",
    }
    first_text = TextSink(text_config)
    first_text_result = first_text.commit_effect(
        _prepare(first_text, effect_id="ba" * 32, rows=[{"message": "one"}]),
        _CTX,
    )
    second_text = TextSink(text_config)
    second_text.commit_effect(
        _prepare(
            second_text,
            effect_id="bb" * 32,
            rows=[{"message": "two"}],
            predecessor=first_text_result.descriptor,
            predecessor_rows=[{"message": "one"}],
        ),
        _CTX,
    )
    assert text_target.read_text() == "zero\none\ntwo\n"

    jsonl_target = tmp_path / "append.jsonl"
    jsonl_target.write_text('{"id": 0}\n')
    jsonl_config = {
        "path": str(jsonl_target),
        "format": "jsonl",
        "schema": _SCHEMA,
        "mode": "append",
        "collision_policy": "append_or_create",
    }
    first_jsonl = JSONSink(jsonl_config)
    first_jsonl_result = first_jsonl.commit_effect(
        _prepare(first_jsonl, effect_id="cc" * 32, rows=[{"id": 1}]),
        _CTX,
    )
    second_jsonl = JSONSink(jsonl_config)
    second_jsonl.commit_effect(
        _prepare(
            second_jsonl,
            effect_id="cd" * 32,
            rows=[{"id": 2}],
            predecessor=first_jsonl_result.descriptor,
            predecessor_rows=[{"id": 1}],
        ),
        _CTX,
    )
    assert jsonl_target.read_text() == '{"id": 0}\n{"id": 1}\n{"id": 2}\n'


def test_json_and_text_effect_adapters_publish_cumulative_snapshots(tmp_path: Path) -> None:
    json_target = tmp_path / "out.json"
    json_config = {"path": str(json_target), "format": "json", "schema": _SCHEMA}
    first_json = JSONSink(json_config)
    first_plan = _prepare(first_json, effect_id="e" * 64, rows=[{"id": 1}])
    first_result = first_json.commit_effect(first_plan, _CTX)
    second_json = JSONSink(json_config)
    second_plan = _prepare(
        second_json,
        effect_id="f" * 64,
        rows=[{"id": 2}],
        predecessor=first_result.descriptor,
        predecessor_rows=[{"id": 1}],
    )
    second_json.commit_effect(second_plan, _CTX)
    assert json_target.read_text() == '[{"id": 1}, {"id": 2}]'

    text_target = tmp_path / "out.txt"
    text_config = {"path": str(text_target), "field": "message", "schema": _SCHEMA}
    first_text = TextSink(text_config)
    first_text_plan = _prepare(first_text, effect_id="1" * 64, rows=[{"message": "one"}])
    first_text_result = first_text.commit_effect(first_text_plan, _CTX)
    second_text = TextSink(text_config)
    second_text_plan = _prepare(
        second_text,
        effect_id="2" * 64,
        rows=[{"message": "two"}],
        predecessor=first_text_result.descriptor,
        predecessor_rows=[{"message": "one"}],
    )
    second_text.commit_effect(second_text_plan, _CTX)
    assert text_target.read_bytes() == b"one\ntwo\n"


def test_large_local_output_is_admitted_in_parts_and_reconciles_as_one_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "max_bytes" not in signature(local_effects.prepare_local_effect).parameters
    target = tmp_path / "parts.txt"
    sink = TextSink({"path": str(target), "field": "message", "schema": _SCHEMA})
    monkeypatch.setattr(local_effects, "_COPY_CHUNK_BYTES", 4)
    sizes: list[int] = []
    with local_effects.local_file_storage_admission([tmp_path], lambda _path, size: sizes.append(size)):
        plan = _prepare(sink, effect_id="3" * 64, rows=[{"message": "abcdefghij"}])
        assert sizes[:4] == [0, 4, 8, 11]
        result = sink.commit_effect(plan, _CTX)
    assert target.read_bytes() == b"abcdefghij\n"
    assert sink.reconcile_effect(plan, _CTX).descriptor == result.descriptor
    target.write_bytes(b"abcdeXghij\n")
    assert sink.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.UNKNOWN


def test_staging_enforces_the_row_limit(tmp_path: Path) -> None:
    inspection = local_effects.inspect_local_effect(
        target_path=tmp_path / "bounded.txt",
        request=SinkEffectInspectionRequest(effect_id="3" * 64, target="{}", predecessor_descriptor=None),
    )
    with pytest.raises(local_effects.LocalFileEffectLimitError, match="row limit"):
        local_effects.prepare_local_effect(
            effect_id="3" * 64,
            input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
            inspection=inspection,
            chunks=(b"one",),
            row_count=2,
            accepted_ordinals=(0, 1),
            diverted_ordinals=(),
            encoding="utf-8",
            format_name="text",
            stream_sequence=0,
            max_rows=1,
        )


@pytest.mark.parametrize("end", ["released", "cancelled", "changed", "lease_lost"])
def test_commit_waits_for_the_lock_and_checks_the_target_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str) -> None:
    target = tmp_path / "locked.txt"
    sink = TextSink({"path": str(target), "field": "message", "schema": _SCHEMA})
    plan = _prepare(sink, effect_id="5" * 64, rows=[{"message": "hello"}])
    lock_path = Path(str(plan.safe_evidence["lock_path"]))
    now = 0.0
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)

        def wait(_seconds: float) -> None:
            nonlocal now
            now += 6
            if end == "changed":
                target.write_bytes(b"other")
            if now >= 12:
                fcntl.flock(handle, fcntl.LOCK_UN)

        def check(acquired: bool) -> None:
            if end == "cancelled" or (end == "lease_lost" and acquired):
                raise InterruptedError

        monkeypatch.setattr(time, "monotonic", lambda: now)
        monkeypatch.setattr(time, "sleep", wait)
        with guard_publication_wait(check):
            if end in {"cancelled", "lease_lost"}:
                with pytest.raises(InterruptedError):
                    sink.commit_effect(plan, _CTX)
                assert now == (0 if end == "cancelled" else 12)
                assert not target.exists()
            elif end == "changed":
                with pytest.raises(local_effects.LocalFilePreconditionError):
                    sink.commit_effect(plan, _CTX)
                assert target.read_bytes() == b"other"
            else:
                sink.commit_effect(plan, _CTX)
                assert target.read_bytes() == b"hello\n"


def test_staging_mismatch_is_unknown(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    sink = TextSink({"path": str(target), "field": "message", "schema": _SCHEMA})
    plan = _prepare(sink, effect_id="6" * 64, rows=[{"message": "hello"}])
    stage = _stage_path(plan)
    stage.write_bytes(b"tampered")

    assert sink.reconcile_effect(plan, _CTX).kind is SinkEffectReconcileKind.UNKNOWN
    assert stage.exists()


def test_stale_sweep_removes_crashed_building_files_but_not_stage_or_lock(tmp_path: Path) -> None:
    effect_id = "6" * 64
    stale_building = tmp_path / f"..out.txt.elspeth-{effect_id}.stage.abc123.building"
    stale_building.write_bytes(b"crashed")
    fresh_building = tmp_path / f"..out.txt.elspeth-{'7' * 64}.stage.def456.building"
    fresh_building.write_bytes(b"in-flight")
    stage = tmp_path / f".out.txt.elspeth-{effect_id}.stage"
    stage.write_bytes(b"staged")
    lock = tmp_path / ".out.txt.elspeth.lock"
    lock.write_bytes(b"")
    unrelated = tmp_path / "..notes.building"
    unrelated.write_bytes(b"user file")
    old = time.time() - 2 * 60 * 60
    for path in (stale_building, stage, lock, unrelated):
        os.utime(path, (old, old))

    removed = local_effects.cleanup_stale_local_effect_building_files(tmp_path)

    # The one-hour mtime bound is the only shield for a concurrent in-flight
    # prepare's live temp in this parent; its writes keep the mtime fresh.
    assert removed == 1
    assert not stale_building.exists()
    assert fresh_building.exists()
    assert stage.exists()
    assert lock.exists()
    assert unrelated.exists()


def test_prepare_sweeps_stale_crashed_building_files(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    stale_building = tmp_path / f"..out.txt.elspeth-{'9' * 64}.stage.abc123.building"
    stale_building.write_bytes(b"crashed")
    old = time.time() - 2 * 60 * 60
    os.utime(stale_building, (old, old))
    sink = TextSink({"path": str(target), "field": "message", "schema": _SCHEMA})

    _prepare(sink, effect_id="8" * 64, rows=[{"message": "hello"}])

    assert not stale_building.exists()


def test_commit_fsyncs_parent_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "out.txt"
    sink = TextSink({"path": str(target), "field": "message", "schema": _SCHEMA})
    plan = _prepare(sink, effect_id="7" * 64, rows=[{"message": "hello"}])
    observed: list[Path] = []
    real_fsync = local_effects._fsync_directory

    def recording_fsync(path: Path) -> None:
        observed.append(path)
        real_fsync(path)

    monkeypatch.setattr(local_effects, "_fsync_directory", recording_fsync)
    sink.commit_effect(plan, _CTX)
    assert target.parent in observed


def test_local_sink_capabilities_are_declared_by_input_kind(tmp_path: Path) -> None:
    csv_sink = CSVSink({"path": str(tmp_path / "out.csv"), "schema": _SCHEMA})
    json_sink = JSONSink({"path": str(tmp_path / "out.json"), "schema": _SCHEMA})
    text_sink = TextSink({"path": str(tmp_path / "out.txt"), "field": "message", "schema": _SCHEMA})

    validate_sink_effect_capability(csv_sink, "write", SinkEffectInputKind.PIPELINE_MEMBERS)
    validate_sink_effect_capability(json_sink, "write", SinkEffectInputKind.PIPELINE_MEMBERS)
    validate_sink_effect_capability(text_sink, "write", SinkEffectInputKind.PIPELINE_MEMBERS)


def test_effect_inspection_applies_deferred_collision_policy(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    target.write_text("occupied\n")
    with plugin_preflight_mode(True):
        fail_sink = TextSink(
            {
                "path": str(target),
                "field": "message",
                "schema": _SCHEMA,
                "collision_policy": "fail_if_exists",
            }
        )
        increment_sink = TextSink(
            {
                "path": str(target),
                "field": "message",
                "schema": _SCHEMA,
                "collision_policy": "auto_increment",
            }
        )
    request = SinkEffectInspectionRequest(effect_id="8" * 64, target="{}", predecessor_descriptor=None)
    with pytest.raises(FileExistsError):
        fail_sink.inspect_effect(request, _CTX)
    inspection = increment_sink.inspect_effect(request, _CTX)
    assert inspection.evidence["target_path"] == str(tmp_path / "out-1.txt")


def test_unsupported_filesystem_identity_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "out.txt"
    target.write_text("existing\n")

    def unsupported(_stat) -> str:
        raise local_effects.LocalFileUnsupportedIdentity("unsupported")

    monkeypatch.setattr(local_effects, "_stable_file_id", unsupported)
    with pytest.raises(local_effects.LocalFileUnsupportedIdentity):
        local_effects.inspect_local_effect(
            target_path=target,
            request=SinkEffectInspectionRequest(effect_id="9" * 64, target="{}", predecessor_descriptor=None),
        )


def test_no_publication_uses_exact_virtual_and_inherited_descriptors(tmp_path: Path) -> None:
    target = tmp_path / "empty.txt"
    virtual_inspection = local_effects.inspect_local_effect(
        target_path=target,
        request=SinkEffectInspectionRequest(effect_id="a1" * 32, target="{}", predecessor_descriptor=None),
    )
    virtual = local_effects.prepare_local_effect(
        effect_id="a1" * 32,
        input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        inspection=virtual_inspection,
        chunks=(),
        row_count=0,
        accepted_ordinals=(),
        diverted_ordinals=(),
        encoding="utf-8",
        format_name="text",
        stream_sequence=0,
    )
    assert virtual.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert virtual.safe_evidence["publication_kind"] == "virtual"
    assert virtual.expected_descriptor is not None
    assert virtual.expected_descriptor.size_bytes == 0
    assert not target.exists()
    assert not _stage_path(virtual).exists()

    target.write_bytes(b"existing\n")
    predecessor = ArtifactDescriptor.for_file(
        path=str(target.resolve()),
        content_hash=sha256(b"existing\n").hexdigest(),
        size_bytes=len(b"existing\n"),
    )
    inherited_inspection = local_effects.inspect_local_effect(
        target_path=target,
        request=SinkEffectInspectionRequest(
            effect_id="a2" * 32,
            target="{}",
            predecessor_descriptor=predecessor,
        ),
    )
    inherited = local_effects.prepare_local_effect(
        effect_id="a2" * 32,
        input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        inspection=inherited_inspection,
        chunks=local_effects.iter_path_chunks(target),
        row_count=0,
        accepted_ordinals=(),
        diverted_ordinals=(),
        encoding="utf-8",
        format_name="text",
        stream_sequence=1,
    )
    assert inherited.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert inherited.safe_evidence["publication_kind"] == "inherited"
    assert inherited.expected_descriptor == predecessor
    assert target.read_bytes() == b"existing\n"
    assert not _stage_path(inherited).exists()


def test_no_publication_does_not_inherit_undeclared_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "shared-output.txt"
    target.write_bytes(b"another run's bytes\n")
    inspection = local_effects.inspect_local_effect(
        target_path=target,
        request=SinkEffectInspectionRequest(effect_id="a3" * 32, target="{}", predecessor_descriptor=None),
    )

    plan = local_effects.prepare_local_effect(
        effect_id="a3" * 32,
        input_kind=SinkEffectInputKind.PIPELINE_MEMBERS,
        inspection=inspection,
        chunks=(),
        row_count=1,
        accepted_ordinals=(),
        diverted_ordinals=(0,),
        diversion_attribution=(build_diversion_attribution(ordinal=0, reason="test diversion"),),
        encoding="utf-8",
        format_name="text",
        stream_sequence=0,
    )

    assert plan.descriptor_mode is SinkEffectDescriptorMode.NO_PUBLICATION
    assert plan.safe_evidence["predecessor_exists"] is True
    assert plan.safe_evidence["predecessor_declared"] is False
    assert plan.safe_evidence["publication_kind"] == "virtual"
    assert plan.expected_descriptor is not None
    assert plan.expected_descriptor.content_hash == sha256(b"").hexdigest()
    assert plan.expected_descriptor.size_bytes == 0
    assert target.read_bytes() == b"another run's bytes\n"
    assert not _stage_path(plan).exists()


def test_effect_streaming_preserves_stateful_text_encodings(tmp_path: Path) -> None:
    csv_target = tmp_path / "utf16.csv"
    csv_sink = CSVSink({"path": str(csv_target), "schema": _SCHEMA, "encoding": "utf-16"})
    csv_plan = _prepare(csv_sink, effect_id="b1" * 32, rows=[{"id": 1}, {"id": 2}])
    csv_result = csv_sink.commit_effect(csv_plan, _CTX)
    next_csv_sink = CSVSink({"path": str(csv_target), "schema": _SCHEMA, "encoding": "utf-16"})
    next_csv_plan = _prepare(
        next_csv_sink,
        effect_id="b3" * 32,
        rows=[{"id": 3}],
        predecessor=csv_result.descriptor,
        predecessor_rows=[{"id": 1}, {"id": 2}],
    )
    next_csv_sink.commit_effect(next_csv_plan, _CTX)
    with csv_target.open(encoding="utf-16", newline="") as stream:
        assert list(csv.DictReader(stream)) == [{"id": "1"}, {"id": "2"}, {"id": "3"}]

    json_target = tmp_path / "utf16.json"
    json_sink = JSONSink({"path": str(json_target), "schema": _SCHEMA, "encoding": "utf-16"})
    json_plan = _prepare(json_sink, effect_id="b2" * 32, rows=[{"id": 1}, {"id": 2}])
    json_result = json_sink.commit_effect(json_plan, _CTX)
    next_json_sink = JSONSink({"path": str(json_target), "schema": _SCHEMA, "encoding": "utf-16"})
    next_json_plan = _prepare(
        next_json_sink,
        effect_id="b4" * 32,
        rows=[{"id": 3}],
        predecessor=json_result.descriptor,
        predecessor_rows=[{"id": 1}, {"id": 2}],
    )
    next_json_sink.commit_effect(next_json_plan, _CTX)
    with json_target.open(encoding="utf-16") as stream:
        assert json.load(stream) == [{"id": 1}, {"id": 2}, {"id": 3}]


def test_indented_json_array_effects_preserve_cumulative_format(tmp_path: Path) -> None:
    target = tmp_path / "pretty.json"
    config = {"path": str(target), "format": "json", "indent": 2, "schema": _SCHEMA}
    first_sink = JSONSink(config)
    first = _prepare(first_sink, effect_id="c1" * 32, rows=[{"id": 1}])
    first_result = first_sink.commit_effect(first, _CTX)
    second_sink = JSONSink(config)
    second = _prepare(
        second_sink,
        effect_id="c2" * 32,
        rows=[{"id": 2}],
        predecessor=first_result.descriptor,
        predecessor_rows=[{"id": 1}],
    )
    second_sink.commit_effect(second, _CTX)
    assert target.read_text() == json.dumps([{"id": 1}, {"id": 2}], indent=2)


def test_stale_sweep_surfaces_unreadable_building_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-ENOENT lstat failure on a code-owned building name propagates.

    Only the concurrent-removal race (the entry is already gone) may be
    skipped; permission or I/O failures must not read as a clean sweep.
    """
    building = tmp_path / f"..out.txt.elspeth-{'5' * 64}.stage.abc123.building"
    building.write_bytes(b"crashed")
    original_lstat = Path.lstat

    def deny(path: Path, *args: object, **kwargs: object) -> object:
        if path == building:
            raise PermissionError(13, "denied")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", deny)

    with pytest.raises(PermissionError):
        local_effects.cleanup_stale_local_effect_building_files(tmp_path)


def test_stale_sweep_skips_entries_removed_by_a_concurrent_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The gone-between-glob-and-lstat race is the one silent skip: its goal is met."""
    building = tmp_path / f"..out.txt.elspeth-{'5' * 64}.stage.abc123.building"
    building.write_bytes(b"crashed")
    original_lstat = Path.lstat

    def vanish(path: Path, *args: object, **kwargs: object) -> object:
        if path == building:
            raise FileNotFoundError(2, "gone")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", vanish)

    assert local_effects.cleanup_stale_local_effect_building_files(tmp_path) == 0
