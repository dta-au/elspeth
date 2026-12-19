"""The verdict, its read-only projection and all writers share one spelling."""

from __future__ import annotations

import copy
import json
from collections import UserDict
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import IntEnum, StrEnum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import EarlierReleaseTransformVerdictError, NodeStateStatus, NodeType, RoutingMode
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.errors import AuditIntegrityError, PluginContractViolation, TransformErrorReason
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.secret_scrub import scrub_text_for_audit
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.data_flow import serialization as audit
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.testing import make_pipeline_row
from tests.fixtures.landscape import make_landscape_db, make_recorder_with_run, register_test_node


class _Word(StrEnum):
    VALUE = "word"


class _Number(IntEnum):
    VALUE = 42


class _Distinct(str):
    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other


class _HostileRoot(dict[str, Any]):
    def items(self) -> Any:
        raise AssertionError("use dict storage")

    def __len__(self) -> int:
        raise AssertionError("use dict storage")


_OFFSET = timezone(timedelta(hours=2))
_SYDNEY = ZoneInfo("Australia/Sydney")
_CREDENTIAL_URL_KEY = "https://alice:hunter2pass@example.invalid/x"
_SYNTHETIC_TOKEN_BODY = "SYNTHETIC" * 5 + "/" + "TESTVALUE" * 4 + "ONLY"
_REDACTED_PATH_SEGMENT = REDACTED_CREDENTIAL_TEXT.replace("~", "~0").replace("/", "~1")


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "response"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, None, id="null"),
        pytest.param(True, True, id="boolean"),
        pytest.param(2**53 - 1, 2**53 - 1, id="safe-int"),
        pytest.param(1.25, 1.25, id="float"),
        pytest.param("ok", "ok", id="str"),
        pytest.param(_Word.VALUE, "word", id="str-enum"),
        pytest.param(_Number.VALUE, 42, id="int-enum"),
        pytest.param(_HostileRoot(a=1), {"a": 1}, id="dict-subclass"),
        pytest.param({"a": 1}, {"a": 1}, id="dict"),
        pytest.param(MappingProxyType({"a": 1}), {"a": 1}, id="proxy"),
        pytest.param(make_pipeline_row({"a": 1}), {"a": 1}, id="row"),
        pytest.param([1, 2], [1, 2], id="list"),
        pytest.param((1, 2), [1, 2], id="tuple"),
        pytest.param({1, "a"}, ["a", 1], id="set"),
        pytest.param({"a", "password=synthetic"}, ["<redacted-secret>", "a"], id="set-redacted-order"),
        pytest.param(frozenset({1, "a"}), ["a", 1], id="frozenset"),
        pytest.param(Decimal("1.20"), "1.20", id="decimal"),
        pytest.param(b"abc", "YWJj", id="bytes"),
        pytest.param(bytes(64), "A" * 86 + "==", id="bytes-before-scrub"),
        pytest.param(datetime(2026, 1, 1, 3, tzinfo=_OFFSET), "2026-01-01T01:00:00+00:00", id="datetime"),
        pytest.param(datetime.combine(date(2026, 1, 1), time.min), "2026-01-01T00:00:00+00:00", id="datetime-naive"),
        pytest.param(datetime(2026, 1, 1, tzinfo=_SYDNEY), "2025-12-31T13:00:00+00:00", id="datetime-zone"),
        pytest.param(datetime(2026, 4, 5, 2, 30, tzinfo=_SYDNEY, fold=1), "2026-04-04T16:30:00+00:00", id="datetime-fold"),
        pytest.param(datetime(2026, 1, 1, tzinfo=UTC), "2026-01-01T00:00:00+00:00", id="utc"),
        pytest.param(date(2026, 1, 1), "2026-01-01", id="date"),
        pytest.param(time(2, 3, tzinfo=_OFFSET), "02:03:00+02:00", id="time"),
        pytest.param(time(2, 3), "02:03:00", id="time-naive"),
        pytest.param(time(2, 3, tzinfo=_SYDNEY), "02:03:00", id="time-zone"),
        pytest.param(UUID(int=1), "00000000-0000-0000-0000-000000000001", id="uuid"),
        pytest.param(np.int32(2), 2, id="numpy-int"),
        pytest.param(np.float32(1.5), 1.5, id="numpy-float"),
        pytest.param(np.bool_(True), True, id="numpy-bool"),
        pytest.param(np.str_("ok"), "ok", id="numpy-str"),
        pytest.param(np.bytes_(b"abc"), "YWJj", id="numpy-bytes"),
        pytest.param(np.array([[1], [2]]), [[1], [2]], id="array"),
        pytest.param(np.array(7), 7, id="scalar-array"),
        pytest.param(np.datetime64("2026-01-01"), "2026-01-01T00:00:00+00:00", id="numpy-date"),
        pytest.param(np.datetime64("NaT"), None, id="numpy-nat"),
        pytest.param(pd.Timestamp("2026-01-01"), "2026-01-01T00:00:00+00:00", id="timestamp"),
        pytest.param(pd.Timestamp("2026-01-01", tz=_SYDNEY), "2025-12-31T13:00:00+00:00", id="timestamp-zone"),
        pytest.param(pd.NA, None, id="na"),
        pytest.param(pd.NaT, None, id="nat"),
    ],
)
def test_owned_spelling_and_digest(nested: bool, value: Any, expected: Any) -> None:
    def reason(item: Any) -> Any:
        return {"reason": "test_error", "response": {"item": item}} if nested else {"reason": "test_error", "detail": item}

    carrier = audit.record_transform_reason(reason(value))
    text = canonical_json(reason(expected))
    if isinstance(value, datetime | time):
        assert text == canonical_json(reason(value))
    assert audit.recorded_text(carrier, carrier.reason) == text
    assert carrier.digest == sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "response"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(object(), id="unsupported"),
        pytest.param(UserDict({"a": 1}), id="mapping-abc"),
        pytest.param({1: "a"}, id="non-string-key"),
        pytest.param({"a": 1, _Distinct("a"): 2}, id="duplicate"),
        pytest.param(np.array([object()], dtype=object), id="array-object"),
    ],
)
def test_type_failures_are_fatal(nested: bool, value: Any) -> None:
    reason: Any = {"reason": "test_error", "detail": {"item": value} if nested else value}
    with pytest.raises(PluginContractViolation) as caught:
        audit.record_transform_reason(reason)
    assert isinstance(caught.value, contract_errors.TIER_1_ERRORS)


@pytest.mark.parametrize("nested", [False, True])
def test_cycles_are_contract_violations(nested: bool) -> None:
    data: list[Any] = []
    data.append(data)
    with pytest.raises(PluginContractViolation):
        audit.record_transform_reason({"reason": "test_error", "response": {"item": [data] if nested else data}})


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "response"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("inf"), id="infinity"),
        pytest.param(Decimal("NaN"), id="decimal"),
        pytest.param(-(2**53), id="negative-integer"),
        pytest.param("\ud800", id="surrogate"),
        pytest.param({"\ud800": 1}, id="surrogate-key"),
        pytest.param(datetime.min.replace(tzinfo=_OFFSET), id="offset-overflow"),
        pytest.param(np.float32("nan"), id="numpy-nan"),
    ],
)
def test_value_failures_keep_category(nested: bool, value: Any) -> None:
    reason: Any = {"reason": "test_error", "detail": {"item": value} if nested else value}
    carrier = audit.record_transform_reason(reason)
    assert carrier.category == "test_error"
    assert audit.read_transform_verdict(carrier.text)["__non_canonical__"] is True


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "response"])
@pytest.mark.parametrize(
    ("value", "limit"),
    [
        pytest.param(np.empty((513, 0)), "width", id="empty-wide-array"),
        pytest.param(np.zeros((100, 100)), "budget", id="large-array"),
        pytest.param(np.zeros((1,) * 32), "depth", id="deep-array"),
        pytest.param(dict.fromkeys(map(str, range(513))), "width", id="dict"),
        pytest.param(set(range(513)), "width", id="set"),
    ],
)
def test_redacted_container(nested: bool, value: Any, limit: str) -> None:
    reason: Any = {"reason": "test_error", "detail": {"a~/b": [value]} if nested else value}
    marker = {"__evidence_redacted__": limit, "path": "/detail/a~0~1b/0" if nested else "/detail"}
    assert audit.read_transform_verdict(record_transform_reason(reason).text) == {
        "reason": "test_error",
        "detail": {"a~/b": [marker]} if nested else marker,
    }


@pytest.mark.parametrize(
    ("key", "secret", "recorded_key", "path"),
    [
        pytest.param(_CREDENTIAL_URL_KEY, "hunter2pass", REDACTED_CREDENTIAL_TEXT, f"/{_REDACTED_PATH_SEGMENT}", id="url"),
        pytest.param(
            _SYNTHETIC_TOKEN_BODY + "==",
            _SYNTHETIC_TOKEN_BODY,
            REDACTED_CREDENTIAL_TEXT,
            f"/{_REDACTED_PATH_SEGMENT}",
            id="token",
        ),
        pytest.param("items/a~b", None, "items/a~b", "/items~1a~0b", id="ordinary"),
    ],
)
def test_width_marker_path_scrubs_mapping_key(key: str, secret: str | None, recorded_key: str, path: str) -> None:
    reason: Any = {"reason": "api_error", key: list(range(513))}
    recorded = record_transform_reason(reason)
    if secret is not None:
        assert all(part not in recorded.text for part in secret.split("/"))
    assert json.loads(recorded.text)[recorded_key] == {"__evidence_redacted__": "width", "path": path}


def test_depth_marker_path_scrubs_nested_mapping_key() -> None:
    deep: Any = 1
    for _ in range(31):
        deep = [deep]
    reason: Any = {"reason": "api_error", "outer": {_CREDENTIAL_URL_KEY: deep}}
    recorded = record_transform_reason(reason)
    assert "hunter2pass" not in recorded.text
    node = json.loads(recorded.text)["outer"][REDACTED_CREDENTIAL_TEXT]
    for _ in range(31):
        node = node[0]
    assert node == {"__evidence_redacted__": "depth", "path": f"/outer/{_REDACTED_PATH_SEGMENT}" + "/0" * 31}


@pytest.mark.parametrize(
    ("limit", "container"),
    [
        pytest.param("width", list(range(513)), id="width"),
        pytest.param("depth", np.zeros((1,) * 31), id="depth"),
        pytest.param("budget", np.zeros((100, 100)), id="budget"),
    ],
)
@pytest.mark.parametrize(
    ("key", "recorded_key", "path_segment"),
    [
        pytest.param(_CREDENTIAL_URL_KEY, REDACTED_CREDENTIAL_TEXT, _REDACTED_PATH_SEGMENT, id="secret"),
        pytest.param("items/a~b", "items/a~b", "items~1a~0b", id="ordinary"),
    ],
)
def test_nested_marker_path_scrubs_mapping_key(limit: str, container: Any, key: str, recorded_key: str, path_segment: str) -> None:
    reason: Any = {"reason": "api_error", "outer": {key: container}}
    recorded = record_transform_reason(reason)
    assert "hunter2pass" not in recorded.text
    assert json.loads(recorded.text)["outer"] == {
        recorded_key: {"__evidence_redacted__": limit, "path": f"/outer/{path_segment}"},
    }


def test_marker_below_frozenset_points_to_set() -> None:
    reason: Any = {"reason": "api_error", "items": frozenset({tuple(range(513))})}
    details = audit.read_transform_verdict(record_transform_reason(reason).text)
    assert details["items"] == [{"__evidence_redacted__": "width", "path": "/items"}]


def test_redacted_key_collision_with_marker_records_diagnostic() -> None:
    reason: Any = {
        "reason": "api_error",
        _CREDENTIAL_URL_KEY: "first",
        "https://bob:otherpass@example.invalid/x": "second",
        "items": list(range(513)),
    }
    assert audit.read_transform_verdict(record_transform_reason(reason).text) == {
        "__non_canonical__": True,
        "representation": "unavailable",
        "serialization_error": "EvidenceKeyCollision: detail withheld",
        "reason": "api_error",
    }


def test_marker_path_over_limit_is_null() -> None:
    key = "a-" * 1000
    reason: Any = {"reason": "api_error", key: list(range(513))}
    details = audit.read_transform_verdict(record_transform_reason(reason).text)
    assert details[key] == {"__evidence_redacted__": "width", "path": None}


@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
def test_reserved_evidence_marker(nested: bool) -> None:
    marker = {"__evidence_redacted__": "width", "path": "/items"}
    reason: Any = {"reason": "api_error", "items": marker} if nested else {"reason": "api_error", **marker}
    with pytest.raises(contract_errors.TransformEvidenceViolation):
        record_transform_reason(reason)


def test_total_node_budget_envelope() -> None:
    reason: Any = {"reason": "api_error", "items": [[1] * 500 for _ in range(9)]}
    assert audit.read_transform_verdict(record_transform_reason(reason).text) == {
        "__non_canonical__": True,
        "representation": "unavailable",
        "serialization_error": "EvidenceBudgetExceeded: detail withheld",
        "reason": "api_error",
    }


def test_redaction_preserves_siblings_and_digest() -> None:
    deep: Any = 1
    for _ in range(40):
        deep = {"x": deep}
    reason: Any = {"reason": "api_error", "error": "HTTP 500", "items": [1] * 513, "nested": {"deep": deep}}
    recorded = record_transform_reason(reason)
    details = json.loads(recorded.text)
    assert details["reason"] == "api_error"
    assert details["error"] == "HTTP 500"
    assert details["items"] == {"__evidence_redacted__": "width", "path": "/items"}
    node = details["nested"]["deep"]
    for _ in range(31):
        node = node["x"]
    assert node == {"__evidence_redacted__": "depth", "path": "/nested/deep" + "/x" * 31}
    assert b'"error":"HTTP 500"' in recorded.text.encode()
    assert recorded.digest == sha256(recorded.text.encode()).hexdigest()


@pytest.mark.parametrize("key", ["reason", "__non_canonical__", "representation", "serialization_error", "repr"])
def test_ambiguous_or_reserved_root_key_beyond_limit(key: str) -> None:
    root: Any = _HostileRoot(reason="test_error")
    root.update({str(i): i for i in range(512)})
    root[_Distinct(key)] = "test_error"
    with pytest.raises(AuditIntegrityError):
        audit.record_transform_reason(root)


def test_root_width_counts_late_category() -> None:
    root: Any = _HostileRoot({str(i): i for i in range(511)})
    root[_Distinct("reason")] = "test_error"
    assert len(json.loads(audit.record_transform_reason(root).text)) == 512
    root["extra"] = 1
    assert audit.read_transform_verdict(audit.record_transform_reason(root).text) == {
        "reason": "test_error",
        "__evidence_redacted__": "width",
        "path": "",
    }


@pytest.mark.parametrize("root", [{}, {"reason": "unknown"}, MappingProxyType({"reason": "test_error"}), {"reason": 1}])
def test_invalid_root_or_category(root: Any) -> None:
    with pytest.raises(AuditIntegrityError):
        audit.record_transform_reason(root)


def test_only_text_survives_copy_and_projection_is_detached() -> None:
    source = {"values": [{"a": 1}]}
    original = audit.record_transform_reason({"reason": "test_error", "response": source})
    source["values"][0]["a"] = 2
    for carrier in (original, copy.copy(original), copy.deepcopy(original)):
        view = carrier.reason
        assert view["response"]["values"][0]["a"] == 1
        with pytest.raises(TypeError):
            view["response"]["values"][0]["a"] = 3
        with pytest.raises(TypeError):
            view["reason"] = "batch_failed"
        for name in ("category", "digest"):
            with pytest.raises(AttributeError):
                object.__setattr__(carrier, name, "different")
        assert carrier.category == "test_error"
        assert carrier.digest == sha256(original.text.encode()).hexdigest()
        assert audit.recorded_text(carrier, view) == original.text


def test_writer_revalidates_restored_state_even_when_both_inputs_agree() -> None:
    carrier: Any = copy.copy(audit.record_transform_reason({"reason": "test_error"}))
    carrier.__setstate__(['{"reason":"test_error","a":1,"a":2}'])
    view = carrier.reason
    with pytest.raises(AuditIntegrityError):
        audit.recorded_text(carrier, view)


def test_writer_refuses_two_valid_same_category_verdicts() -> None:
    first = audit.record_transform_reason({"reason": "invalid_input", "field": "one"})
    second = audit.record_transform_reason({"reason": "invalid_input", "field": "two"})
    with pytest.raises(AuditIntegrityError):
        audit.recorded_text(first, second.reason)


def test_copy_cannot_restore_independent_category_or_digest() -> None:
    original = audit.record_transform_reason({"reason": "test_error"})
    clone: Any = copy.copy(original)
    text = '{"reason":"batch_failed"}'
    clone.__setstate__([text])
    assert clone.category == "batch_failed"
    assert clone.digest == sha256(text.encode()).hexdigest()
    with pytest.raises(AuditIntegrityError):
        audit.recorded_text(clone, original.reason)


def test_structured_reason_is_not_scrubbed_again_as_prose() -> None:
    carrier = audit.record_transform_reason({"reason": "invalid_input", "response": {"password": "synthetic"}})
    assert "synthetic" not in carrier.text
    assert scrub_text_for_audit(carrier.text) != carrier.text
    assert FailureInfo.from_recorded(carrier).message == carrier.text
    ordinary = FailureInfo(exception_type="Exception", message=carrier.text, last_error=carrier.text)
    assert ordinary.message == ordinary.last_error == "<redacted-secret>"


class _Text(str):
    pass


@pytest.mark.parametrize(
    "value",
    [
        None,
        b'{"reason":"test_error"}',
        _Text('{"reason":"test_error"}'),
        "null",
        "[]",
        "1",
        '"RAW"',
        '{"RAW":',
        '{"RAW":1,"RAW":2}',
        '{"a":[{"RAW":1,"R\\u0041W":2}]}',
        '{"RAW":NaN}',
        '{"RAW":Infinity}',
        '{"RAW":1e999}',
        '{"RAW":9007199254740993}',
        '{"RAW":"\\ud800"}',
        '{"\\ud800":"RAW"}',
        pytest.param('{"RAW":' + "[" * 5000 + "]" * 5000 + "}", id="depth"),
    ],
)
def test_strict_object_failures_are_value_free(value: object) -> None:
    with pytest.raises(AuditIntegrityError) as caught:
        audit.decode_recorded_json(value)
    assert "RAW" not in str(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


def test_numbers_recover_the_encoder_domain() -> None:
    decoded = audit.decode_recorded_json('{"i":9007199254740991,"d":100000000000000000,"f":1.25}')
    assert type(decoded["i"]) is int
    assert type(decoded["d"]) is float
    assert decoded == {"i": 2**53 - 1, "d": 1e17, "f": 1.25}


_ENVELOPE = {
    "__non_canonical__": True,
    "representation": "unavailable",
    "serialization_error": "ValueError: value outside JSON range",
    "reason": "batch_failed",
}


@pytest.mark.parametrize("with_category", [True, False], ids=["with-category", "without-category"])
def test_restore_refuses_earlier_release_transform_verdict(with_category: bool) -> None:
    details = {"__non_canonical__": True, "repr": "DISTINCT_ROW_VALUE", "serialization_error": "DISTINCT_SERIALIZER_DETAIL"}
    if with_category:
        details["reason"] = "batch_failed"
    text = json.dumps(details)

    with pytest.raises(EarlierReleaseTransformVerdictError) as caught:
        audit.restore_recorded_reason(text)
    exc = caught.value
    assert type(exc) is EarlierReleaseTransformVerdictError
    assert exc.code == "earlier_release_transform_verdict"
    message = str(exc)
    assert "earlier release" in message
    assert "Rerun the pipeline from its source" in message
    assert "DISTINCT_ROW_VALUE" not in message
    assert "DISTINCT_SERIALIZER_DETAIL" not in message

    with pytest.raises(EarlierReleaseTransformVerdictError) as read_error:
        audit.read_transform_verdict(text)
    assert str(read_error.value) == message


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            '{"__non_canonical__":true,"representation":"unavailable","serialization_error":"SerializationError: detail withheld"}',
            id="missing-category",
        ),
        pytest.param(r'{"reason":"api_error","nested":{"value":"\ud800"}}', id="surrogate-value"),
        pytest.param(r'{"reason":"api_error","nested":{"\ud800":1}}', id="surrogate-key"),
        pytest.param('{"reason":"api_error","a":1,"a":2}', id="duplicate"),
        pytest.param('{"reason":"api_error",', id="invalid-json"),
    ],
)
def test_restore_refuses_corrupt_verdict(text: str) -> None:
    with pytest.raises(AuditIntegrityError) as caught:
        audit.restore_recorded_reason(text)
    assert caught.value.__cause__ is None
    context = caught.value.__context__
    while context is not None:
        assert "doc" not in dir(context)
        context = context.__context__


def test_unknown_transform_category_stays_an_audit_integrity_error() -> None:
    text = '{"reason":"unknown"}'
    with pytest.raises(AuditIntegrityError) as caught:
        audit.restore_recorded_reason(text)
    assert type(caught.value) is AuditIntegrityError
    with pytest.raises(AuditIntegrityError, match="Invalid recorded transform verdict") as invalid:
        audit.read_transform_verdict(text)
    assert type(invalid.value) is AuditIntegrityError


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"reason": "RAW"},
        {"reason": []},
        {"reason": "test_error", "repr": "RAW"},
        {k: v for k, v in _ENVELOPE.items() if k != "reason"},
        {**_ENVELOPE, "extra": "RAW"},
        {**_ENVELOPE, "__non_canonical__": 1},
        {**_ENVELOPE, "serialization_error": "RAW"},
        {**_ENVELOPE, "representation": "RAW"},
        {"reason": "test_error", "repr": "RAW", "__non_canonical__": True, "serialization_error": "RAW"},
    ],
)
def test_only_current_verdict_shapes(bad: Any) -> None:
    text = json.dumps(bad)
    with pytest.raises(AuditIntegrityError) as caught:
        audit.read_transform_verdict(text)
    assert "RAW" not in str(caught.value)
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize("details", [_ENVELOPE, {"reason": "test_error", "response": {"repr": 1}}])
def test_current_verdict_shapes_round_trip(details: Any) -> None:
    text = json.dumps(details)
    assert audit.read_transform_verdict(text) == details
    assert audit.restore_recorded_reason(text).text == text


_BRANCH = {"failure_reason": "timeout", "expected_branches": ["a"], "branches_arrived": [], "timeout_ms": 1}


@pytest.mark.parametrize(
    "details",
    [
        {"type": "ValueError", "exception": "bad", "context": {"reason": "nested"}},
        _BRANCH,
        {**_BRANCH, "merge_policy": "select", "select_branch": "a", "member_disposition": "scope_group_failed"},
    ],
)
def test_transform_verdict_refuses_other_node_errors(details: Any) -> None:
    with pytest.raises(AuditIntegrityError):
        audit.read_transform_verdict(json.dumps(details))


@pytest.mark.parametrize("mismatched", [False, True], ids=["strict", "mismatch"])
def test_failed_completion_refuses_unbound_reason(mismatched: bool) -> None:
    with make_landscape_db() as db:
        setup = make_recorder_with_run(db=db)
        leader = setup.coordination_token
        node = register_test_node(setup.data_flow, setup.run_id, "transform")
        data = {"value": 10}
        _, token = setup.data_flow.create_row_with_token(
            setup.source_node_id, 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
        state = setup.execution.begin_node_state(token.token_id, node, 1, data, member_token=leader.membership)
        reason: TransformErrorReason = {"reason": "invalid_input", "response": {"n": float("nan")}}
        if mismatched:
            with pytest.raises(AuditIntegrityError):
                setup.execution.complete_node_state(
                    state.state_id,
                    NodeStateStatus.FAILED,
                    member_token=leader.membership,
                    duration_ms=1,
                    error=reason,
                    recorded_reason=record_transform_reason({"reason": "batch_failed"}),
                )
        else:
            with pytest.raises(ValueError, match="non-finite float"):
                setup.execution.complete_node_state(
                    state.state_id, NodeStateStatus.FAILED, member_token=leader.membership, duration_ms=1, error=reason
                )


def test_recorded_canonical_batch_reason_preserves_route_hash_and_bytes(tmp_path: Path) -> None:
    store = FilesystemPayloadStore(tmp_path / "payloads")
    with make_landscape_db() as db:
        setup = make_recorder_with_run(db=db, payload_store=store)
        leader = setup.coordination_token
        batch = register_test_node(setup.data_flow, setup.run_id, "batch", node_type=NodeType.AGGREGATION)
        sink = register_test_node(setup.data_flow, setup.run_id, "quarantine", node_type=NodeType.SINK, plugin_name="sink")
        edge = setup.data_flow.register_edge(batch, sink, "on_error", RoutingMode.DIVERT, coordination_token=leader)
        data = {"value": 10}
        _, token = setup.data_flow.create_row_with_token(
            setup.source_node_id, 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
        )
        state = setup.execution.begin_node_state(token.token_id, batch, 1, data, member_token=leader.membership)
        reason: TransformErrorReason = {"reason": "batch_failed", "error": "injected"}
        strict = setup.execution.node_states.prepare_routing_event(
            state.state_id, edge.edge_id, RoutingMode.DIVERT, reason, owner="test_batch_reason"
        )
        assert strict.reason_ref is not None
        strict_bytes = store.retrieve(strict.reason_ref)
        verdict = record_transform_reason(reason)
        recorded = setup.execution.node_states.prepare_routing_event(
            state.state_id,
            edge.edge_id,
            RoutingMode.DIVERT,
            verdict.reason,
            owner="test_batch_reason",
            recorded_reason=verdict,
        )
        with pytest.raises(AuditIntegrityError):
            setup.execution.node_states.prepare_routing_event(
                state.state_id,
                edge.edge_id,
                RoutingMode.DIVERT,
                {"reason": "invalid_input"},
                owner="test_batch_reason",
                recorded_reason=verdict,
            )
        assert recorded.reason_ref is not None
        assert strict.reason_hash == recorded.reason_hash == stable_hash(reason)
        assert strict.reason_ref == recorded.reason_ref == recorded.reason_hash
        assert strict_bytes == store.retrieve(recorded.reason_ref) == canonical_json(reason).encode("utf-8")
