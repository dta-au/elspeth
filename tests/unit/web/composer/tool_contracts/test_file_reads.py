"""File and reference discovery. Only a plain Web turn supplies recording candidates."""

import json
import logging
from base64 import b64decode
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
from functools import partial
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from threading import local as ThreadLocal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import SecretInventoryItem
from elspeth.web.composer import pipeline_planner, tool_batch
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.source_inspection import inspect_blob_content
from elspeth.web.composer.state import ValidationEntry, ValidationSummary
from elspeth.web.composer.tools import _dispatch
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools._registry import _DECLARATIONS_BY_NAME
from elspeth.web.composer.tools.binding import BoundToolCall
from elspeth.web.composer.tools.discovery import is_cacheable_discovery_tool
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer._helpers import _clean_advisor_checkpoint
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_compose_loop_wire_decode import _settings_for
from tests.unit.web.composer.test_pipeline_planner import _custody, _response, _text_response
from tests.unit.web.composer.test_planner_strict_dialect import _PLANNER_MODEL
from tests.unit.web.composer.test_secret_rejection_contracts import _ReferenceInventory
from tests.unit.web.composer.tool_contracts import test_contracts as read
from tests.unit.web.composer.tool_contracts.test_contracts import Row, Start
from tests.unit.web.composer.tool_dictionary import blocks, drafts
from tests.unit.web.composer.tool_dictionary import observations as obs
from tests.unit.web.composer.tool_dictionary import planner_cases as planning
from tests.unit.web.composer.tool_dictionary import reference_cases as direct
from tests.unit.web.composer.tool_dictionary import session_store as store
from tests.unit.web.composer.tool_dictionary.observations import _json
from tests.unit.web.composer.tool_dictionary.surfaces import _unique_json_object
from tests.unit.web.composer.tool_dictionary.web_cases import _STRICT, _feedback
from tests.unit.web.conftest import _make_session

PAGE, META, ALL, READY = "get_blob_content", "get_blob_metadata", "list_blobs", "list_composer_blobs"
INSPECT, REFS, CHECK, WHOLE = "inspect_source", "list_secret_refs", "validate_secret_ref", "read_attachment"
RECORDINGS = (PAGE, META, ALL, READY, INSPECT, REFS, CHECK, WHOLE)
BY_ID = (PAGE, META, INSPECT, WHOLE)
GROUPS = {
    (PAGE, META, ALL, READY): ["blob.content", "blob.metadata", "blob.index.session", "blob.index.composer"],
    (INSPECT, REFS, CHECK, WHOLE): ["blob.inspection", "secret.index", "secret.reference", "blob.content"],
}
pytestmark = pytest.mark.asyncio
catalog = read.catalog
USER = "test-user"
SID, SECOND, OTHER = (str(UUID(int=i, version=4)) for i in (1, 2, 3))
ORDERS, NOTE, CSV, LINES, PNG, PENDING, SECOND_FILE, OTHER_FILE, UNKNOWN, ESCAPED, LARGE = range(11, 22)
SECOND_PENDING, OTHER_PENDING = 22, 23
FOREIGN = {SECOND_FILE: SECOND, SECOND_PENDING: SECOND, OTHER_FILE: OTHER, OTHER_PENDING: OTHER}
UNFINISHED = {PENDING, SECOND_PENDING, OTHER_PENDING}
DOT = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
FILES = {
    ORDERS: ("orders.csv", "text/csv", b"order,total\n1,9.50\n"),
    NOTE: ("note.txt", "text/plain", 'Café "Ω" 🌿\n'.encode() * 180),
    CSV: ("case.csv", "text/csv", b"Case Study_,Qty\nred,42\n"),
    LINES: ("log.jsonl", "application/jsonl", b'{"id":1,"ok":true}\n{"id":2,"ok":false}\n'),
    PNG: ("dot.png", "image/png", b64decode(DOT)),
    PENDING: ("waiting.txt", "text/plain", b""),
    SECOND_FILE: ("second.txt", "text/plain", b"second session"),
    OTHER_FILE: ("other.txt", "text/plain", b"other user"),
    SECOND_PENDING: ("queued.txt", "text/plain", b""),
    OTHER_PENDING: ("upload.txt", "text/plain", b""),
    ESCAPED: ("quotes.txt", "text/plain", b'"' * 140000),
    LARGE: ("large.txt", "text/plain", b"x" * 262145),
}
VALUES = {"ACTIVE": "amber-wren-fixture", "SAVED": "copper-finch-fixture"}
LIVE = {"ACTIVE": True, "SAVED": False}
MORE = range(30, 80)
DATA = FILES | {i: (f"{i}.txt", "text/plain", str(i).encode()) for i in MORE}
IDS = {i: str(UUID(int=i, version=4)) for i in (*DATA, UNKNOWN)}
ORIGIN = {i: {"created_by": "pipeline" if i == LINES else "user", "creation_modality": "verbatim"} for i in DATA}
CREATED = {i: store._MADE + timedelta(seconds=i // 3 - 3 if i < 30 else 1) for i in DATA}
META_ROWS: dict[int, Row] = {}
for index, (filename, mime_type, body) in DATA.items():
    pending = index in UNFINISHED
    facts = {"id": IDS[index], "filename": filename, "mime_type": mime_type, "size_bytes": len(body)}
    META_ROWS[index] = dict(facts, content_hash=None if pending else sha256(body).hexdigest(), status="pending" if pending else "ready")
DESCRIPTORS = {i: dict(blob_id=IDS[i], **{k: v for k, v in r.items() if k not in ("id", "status")}) for i, r in META_ROWS.items()}


class Inventory(_ReferenceInventory, ThreadLocal):
    requested = "SAVED"

    def __init__(self) -> None:
        super().__init__()
        active = SecretInventoryItem("ACTIVE", "server", False, "env", "env_var_not_set")
        self.items = [active, SecretInventoryItem("SAVED", "user", True, "user_store")]

    def has_ref(self, user_id: str, name: str) -> bool:
        self.calls.append(("has", user_id, name))
        return name in VALUES and LIVE[name]


def seed(engine: Any, root: Path, *, more: bool = False) -> None:
    with engine.begin() as conn:
        if not more:
            _make_session(conn, session_id=SECOND, user_id=USER)
            _make_session(conn, session_id=OTHER, user_id="other-user")
        for i in MORE if more else FILES:
            sid = FOREIGN.get(i, SID)
            name, _, data = DATA[i]
            path = root / "blobs" / sid / f"{IDS[i]}_{name}"
            row = META_ROWS[i] | ORIGIN[i] | {"session_id": sid, "storage_path": str(path), "created_at": CREATED[i]}
            if i != ORDERS:
                path.parent.mkdir(parents=True, exist_ok=True)
                if i not in UNFINISHED:
                    path.write_bytes(data)
                conn.execute(blobs_table.insert().values(row))
            if i not in UNFINISHED:
                assert path.read_bytes() == data and META_ROWS[i]["content_hash"] == sha256(path.read_bytes()).hexdigest()


def listing(n: str, offset: int = 0, *, more: bool = False) -> Any:
    # Same timestamp within each group, ascending UUID for ties.
    ordered = [LARGE, ESCAPED, PNG, PENDING, NOTE, CSV, LINES, *(MORE if more else ()), ORDERS]
    page = [i for i in ordered if n == ALL or i != PENDING][offset : offset + 50]
    if n == ALL:
        return [
            {k: v for k, v in META_ROWS[i].items() if k != "content_hash"} | ORIGIN[i] | {"created_at": CREATED[i].isoformat()}
            for i in page
        ]
    return {"blobs": [DESCRIPTORS[i] | {"created_at": CREATED[i].isoformat()} for i in page]}


SUGGESTION = "This is a partial page of a large attachment. If you need the whole file, use read_attachment for complete guarded marked text in one call; it explicitly refuses if the full response cannot fit."
SUCCESS: Row = {"success": True, "affected_nodes": [], "version": 1}


def content(i: int, start: int = 0, *, whole: bool = False) -> Row:
    text = DATA[i][2].decode()
    total = len(text)
    base = DESCRIPTORS[i] | ORIGIN[i] | {"total_chars": total, "start_char": start} | ({"encoding": "utf-8"} if whole else {})

    def page(end: int) -> Row:
        value = base | {"content": text[start:end], "end_char": end, "truncated": end < total}
        value["next_offset_chars"] = end if end < total else None
        return value if end == total else value | {"read_attachment_suggestion": SUGGESTION}

    def size(end: int) -> int:
        return len(json.dumps(SUCCESS | {"data": page(end)}).encode())

    if whole or size(total) <= 4096:
        return page(total)
    end = start + 1
    while (remaining := 4096 - size(end + 1)) >= 0:
        end += 1 + remaining // 16  # At most 12 bytes per escaped code point plus changes to both offsets.
    assert size(end) <= 4096 < size(end + 1)
    return page(end)


LEXICAL = (
    "csv_lexical_types_advisory: 1 column(s) have int/float/bool inferred_types — these are lexical observations of CSV "
    "text. At runtime every csv value arrives as str unless the SOURCE schema declares the field's type (declared source fields "
    "are coerced at ingestion). Do not copy an inferred type into a downstream node's schema without declaring it on the source "
    "or inserting a type_coerce."
)


def inspection(i: int, encoding: bool = False) -> Row:
    name, mime, data = DATA[i]
    identity = {"filename": name, "mime_type": mime, "byte_size": str(len(data)), "blob_id": IDS[i]}
    identity["content_hash_prefix"] = sha256(data).hexdigest()[:8]
    facts: Row = dict.fromkeys(("runtime_headers", "field_name_mapping", "observed_headers", "inferred_types"))
    facts.update(
        redacted_identity=identity,
        byte_range_inspected=[0, min(8192, len(data))],
        warnings=[],
        url_candidates=None,
        observed_column_count=None,
        url_candidate_count=0,
    )
    if i == LINES:
        types = {"id": "int", "ok": "bool"}
        return facts | {"source_kind": "jsonl", "sample_row_count": 2, "observed_headers": list(types), "inferred_types": types}
    if i == LARGE:
        return facts | {"source_kind": "text", "sample_row_count": 1}
    notice = "csv_explicit_encoding: utf-8; applies only to this bounded inspection and does not configure the pipeline source"
    label_notice = "CSV labels are the first record and can be values when no bound source names the columns."
    mapping = {"Case Study_": "case_study", "Qty": "qty"}
    facts.update(
        source_kind="csv",
        sample_row_count=1,
        observed_headers=list(mapping),
        runtime_headers=list(mapping.values()),
        observed_column_count=len(mapping),
    )
    facts.update(field_name_mapping=mapping, inferred_types={"Case Study_": "str", "Qty": "int"})
    return facts | {"warnings": [LEXICAL, notice, label_notice] if encoding else [LEXICAL, label_notice]}


STATUS = {
    "ACTIVE": {"name": "ACTIVE", "available": True, "scope": "server", "source_kind": "env", "reason": None},
    "SAVED": {"name": "SAVED", "available": False, "scope": "user", "source_kind": "user_store", "reason": "value_decryption_failed"},
}
INVENTORY = [
    {"name": "ACTIVE", "scope": "server", "available": False, "source_kind": "env", "reason": "env_var_not_set"},
    {"name": "SAVED", "scope": "user", "available": True, "source_kind": "user_store", "reason": None},
]
EXPECTED: Row = {PAGE: content(NOTE), META: META_ROWS[LINES], ALL: listing(ALL), READY: listing(READY)}
EXPECTED.update({INSPECT: inspection(CSV), WHOLE: content(NOTE, whole=True), REFS: INVENTORY, CHECK: STATUS["SAVED"]})
ID = {"blob_id": {"type": "string"}}
HASH = {"expected_content_hash": {"type": ["string", "null"], "pattern": "^[0-9a-f]{64}$"}}
MAX = 9007199254740991
OFFSET = {"offset": {"type": "integer", "minimum": 0, "maximum": MAX}}
FIELDS: Row = {META: ID, WHOLE: ID | HASH, ALL: OFFSET, READY: OFFSET, REFS: {}, CHECK: {"name": {"type": "string"}}}
FIELDS[PAGE] = ID | HASH | {"offset_chars": {"type": "integer", "minimum": 0, "default": 0}}
FIELDS[INSPECT] = ID | {"encoding": {"type": ["string", "null"], "minLength": 1, "maxLength": 128}}
STRICT_FIELDS = FIELDS | {INSPECT: ID | {"encoding": {"type": ["string", "null"]}}}
STRICT_FIELDS[PAGE] = ID | HASH | {"offset_chars": {"type": ["integer", "null"], "minimum": 0}}
STRICT_FIELDS[ALL] = STRICT_FIELDS[READY] = {"offset": {"type": ["integer", "null"], "minimum": 0, "maximum": MAX}}
ARGS: dict[str, Row] = {n: {"blob_id": IDS[i]} for n, i in ((PAGE, NOTE), (META, LINES), (WHOLE, NOTE), (INSPECT, CSV))}
ARGS.update({ALL: {}, READY: {}, REFS: {}, CHECK: {"name": "SAVED"}})
UUID_ERROR = "blob_id is not a valid UUID. Use list_blobs or list_composer_blobs to select an uploaded blob, ask the user to upload the source file, or submit inline text if supported."
REPAIR = "This tool takes no arguments. Call it with {}."


def arguments(n: str, strict: bool = False) -> Row:
    defaults: Row = read.STRICT if n == REFS else dict.fromkeys(FIELDS[n])
    return defaults | ARGS[n] if strict else ARGS[n]


def rules(n: str, live: Any, start: Start) -> None:
    assert all(n in offered for offered in (live.web_none, live.web_strict, live.planner_none, live.planner_strict, live.discovery))
    assert n not in live.mcp and n not in live.proposal and not is_cacheable_discovery_tool(n)
    if n == REFS:
        for path in read.PROVIDER:
            read.check_rules(n, path, start)
        return
    schema = _dispatch._closed_root_schema(n)
    fields = FIELDS[n]
    required = ["name"] if n == CHECK else ["blob_id"] if n in (PAGE, META, INSPECT, WHOLE) else []
    assert {k: {a: b for a, b in v.items() if a != "description"} for k, v in schema["properties"].items()} == fields
    assert schema == read.PLAIN | {"required": required, "properties": schema["properties"]}
    model = _DECLARATIONS_BY_NAME[n].binding.model
    assert {k: v.is_required() for k, v in model.model_fields.items()} == {k: k in required for k in fields}
    args = ARGS[n]
    bad: list[Any] = [[], args | read.EXTRA, *(args | {k: []} for k in fields)]
    bad.extend([{}, dict.fromkeys(required)] if required else [])
    invalid: Row = {"offset": (-1, MAX + 1, None, True), "offset_chars": (-1, None, False), "encoding": ("", "x" * 129)}
    invalid["expected_content_hash"] = ("a" * 63, "A" * 64, "z" * 64)
    bad.extend(args | {k: v} for k in fields for v in invalid.get(k, ()))
    for value in bad:
        with pytest.raises(ToolArgumentError):
            _dispatch.require_schema_valid_arguments(n, value)
        with pytest.raises(ValidationError):
            model.model_validate(value)
    for decode in (vars(tool_batch)["decode_wire_arguments"], vars(pipeline_planner)["decode_wire_arguments"]):
        for dialect in (ToolContractDialect.NONE, _STRICT):
            decoded = decode(n, dialect, arguments(n, dialect == _STRICT))
            assert decoded.semantic == args and decoded.wire_conformant


WARN, TIP = drafts._NO_SHIELD, drafts._NO_RETENTION
CHECKS = ValidationSummary(True, (), (ValidationEntry(*WARN[:2], "medium"),), (ValidationEntry(*TIP[:2], "low"),))
VALID: Row = {"is_valid": True, "errors": [], "semantic_contracts": [], "graph_repair_suggestions": []}
for group, (component, message, severity, _) in (("warnings", WARN), ("suggestions", TIP)):
    VALID[group] = [{"component": component, "message": message, "severity": severity}]


def answers(n: str) -> tuple[Row, Row]:
    refusal: Row = {"success": False, "error_code": "schema_validation", "error": f"Tool '{n}' arguments do not match the declared schema."}
    refusal["validation_errors"] = [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}]
    refusal.update({"repair_instruction": REPAIR} if n == REFS else {})
    valid = {} if n in (PAGE, WHOLE) else {"validation": VALID}
    return refusal, SUCCESS | {"data": EXPECTED[n]} | valid


def expected_raw(n: str, draft: Row, snapshot: str, answer: Row, returning: bool) -> Row:
    ok = answer["success"]
    raw: Row = {
        "success": ok,
        "updated_state": draft,
        "data": answer if not ok else answer["data"],
        "affected_nodes": [],
        "post_call_hints": [],
    }
    raw.update(_state_validation_withheld=not ok, _validation_snapshot_hash=snapshot)
    if ok:
        return raw | {"validation": asdict(CHECKS)}
    code = answer["error_code"]
    if returning:
        error = ValidationEntry("rejected_mutation", answer["error"], "high", code)
        return raw | {"argument_error_category": "schema_shape", "validation": asdict(ValidationSummary(False, (error,)))}
    marker = code == "invalid_wire_envelope"
    models = {INSPECT: "InspectSourceArgumentsModel", CHECK: "_ValidateSecretRefArgumentsModel"}
    argument = f"{n} arguments" if n in models else "tool arguments"
    expected = f"object conforming to {models[n]}" if n in models else "an object conforming to the declared argument schema"
    if marker:
        expected += ". Match the tool's declared JSON types. Supply object and array fields as actual JSON objects and arrays, not strings containing JSON."
    violation = {"loc": [], "code": "unexpected", "remove_root_extras": n == REFS}
    reason: Row = {"argument": argument, "expected": expected, "actual_type": "invalid_schema", "code": code}
    reason.update(category="wire_envelope" if marker else "schema_shape", schema_violations=[] if marker else [violation])
    return reason | {"safe_message": f"'{argument}' must be {expected}, got invalid_schema"}


def safe(*outputs: Any) -> None:
    text = repr(outputs)
    assert all(value not in text for value in VALUES.values())


def setup(patch: pytest.MonkeyPatch, inventory: Inventory, draft: Row) -> list[str]:
    original, receipt = BoundToolCall.run, read.receipt
    ran: list[str] = []

    def run(call: Any, state: Any, context: Any) -> Any:
        n = call.tool_name
        inventory.calls.clear()  # Per worker, reset at entry to each synchronous handler.
        result = original(call, state, context)
        if n in RECORDINGS:
            ran.append(n)
            assert result.updated_state.to_dict() == state.to_dict() == draft and not result.affected_nodes
            expected: list[tuple[str, ...]] = [("list", USER)] if n in (CHECK, REFS) else []
            assert inventory.calls == expected + ([("has", USER, inventory.requested)] if n == CHECK else [])
        return result

    patch.setattr(read, "receipt", lambda inv: None if inv is None else dict(receipt(inv) or {}, invocation=inv))
    patch.setattr(BoundToolCall, "run", run)
    return ran


def compare(n: str, path: str, start: Start, draft: Row, pair: tuple[Row, Row], actual: Any, checks: Any) -> None:
    route, strict, passes, receipts = read.differences(path, start[0])
    provider = path in read.PROVIDER
    marker = strict and n == REFS
    assert checks == ([] if marker else [ARGS[n] | read.EXTRA]) + [ARGS[n]] * (4 if route == "loop" else passes)
    if route == "planner":
        assert actual[2]["credits"] == [[], next(v for k, v in GROUPS.items() if n in k), [], []]
    assert len(actual) == (3 if provider else 2)
    for i, got in enumerate(actual):
        answer = pair[bool(i)]
        sent = ARGS[n] if i else ARGS[n] | read.EXTRA
        if marker and not i:
            answer = {
                "success": False,
                "error_code": "invalid_wire_envelope",
                "error": read.STRICT_TEXT.replace("This tool", f"Tool '{n}'"),
            }
            sent = read.REDACTED if route == "loop" else {"_invalid_wire_arguments": True, "field_count": 2}
        if i and path == "audited" and n in (PAGE, WHOLE):
            answer = answer | {"validation": VALID}
        assert _json(got["raw"]) == _json(expected_raw(n, draft, start[1].snapshot.snapshot_hash, answer, route == "return_error"))
        if provider:
            assert _json(got["wire"]) == _json(answer)
        record: Row | None = None
        if receipts:
            key = f"call_{i}_{n}" if provider else ("read" if i else "extra")
            record = {
                "args": sent,
                "status": "success" if i else "arg_error",
                "hit": False,
                "result": answer,
                "strict": True if strict else None,
            }
            record["conform"] = bool(i) if provider else None
            inv = got["receipt"].pop("invocation")
            assert (inv.tool_name, inv.tool_call_id) == (n, key)
            assert (inv.arguments_canonical, inv.result_canonical) == (_json(sent), _json(answer))
            assert (inv.arguments_hash, inv.result_hash) == tuple(sha256(_json(x).encode()).hexdigest() for x in (sent, answer))
        assert _json(got["receipt"]) == _json(record), (n, path, i)


def batch_check(completion: Any) -> None:
    safe(completion.requests, completion.holdings)
    routine = {"sessions.updated_at", "chat_messages.added", "token_usage_ledger.added", "quota_provider_attempts.reserved_or_settled"}
    for a, b in pairwise(completion.holdings):
        changes = store.counted(a, b, information=obs.Missing.ABSENT, attempt=obs.Missing.ABSENT)
        assert isinstance(changes.changed, tuple)
        assert {k for k, _, _ in changes.changed} <= routine | {"composition_rejection_events"}
        assert a.contents["composition_rejection_events"] <= b.contents["composition_rejection_events"]


def sessions_for(*, data_dir: Path) -> Any:
    # Concurrent discoveries need separate connections to the same store.
    data_dir.mkdir(parents=True, exist_ok=True)
    engine = create_session_engine(f"sqlite:///{data_dir / 'sessions.db'}")
    initialize_session_schema(engine)
    return build_test_sessions_service(engine=engine, data_dir=data_dir)


async def provider(root: Path, start: Start, path: str, names: tuple[str, ...], draft: Row, patch: pytest.MonkeyPatch) -> Any:
    inventory = Inventory()
    fill, factory, offer = store.fill, ComposerServiceImpl.for_trained_operator, read.check_offer
    saved: dict[str, Any] = {}
    completion: Any = None

    async def populate(*args: Any) -> Any:
        state = await fill(*args)
        seed(args[1], root)
        return state

    def service(**kw: Any) -> Any:
        return factory(**kw, session_engine=kw["sessions_service"]._engine, secret_service=inventory)

    async def turn(*args: Any, **kwargs: Any) -> Any:
        result = await compose(*args, **kwargs)
        safe(result)
        assert "Verified checkpoint evidence covers 0 saved draft revisions." in result.message
        assert "There is no net authored change from the starting draft." in result.message
        return result

    class Observed(planning._Counting):
        async def count(self) -> None:
            nonlocal completion
            await super().count()
            completion = self
            if not self._responses:
                saved.update(evidence(await self._sessions.get_messages(self._session_id, limit=None), names))

    def offered(n: str, value: Row, strict: bool) -> None:
        offer(n, value, strict)
        if strict and n != REFS:
            fields = value["parameters"]["properties"]
            suffix = {"encoding": " At least 1 character. At most 128 characters.", "offset_chars": " Pass null to use the default (0)."}
            for k, field in _dispatch._closed_root_schema(n)["properties"].items():
                assert fields[k].get("description", "") == field.get("description", "") + suffix.get(k, "")
            assert {k: {a: b for a, b in v.items() if a != "description"} for k, v in fields.items()} == STRICT_FIELDS[n]

    ran = setup(patch, inventory, draft)
    compose = ComposerServiceImpl.compose
    patch.setattr(ComposerServiceImpl, "compose", turn)
    patch.setattr(store, "fill", populate)
    patch.setattr(read, "build_test_sessions_service", sessions_for)
    patch.setattr(read, "_custody", lambda folder: replace(_custody(folder), secret_service=inventory))
    patch.setattr(read, "ComposerServiceImpl", SimpleNamespace(for_trained_operator=service))
    patch.setattr(read, "check_offer", offered)
    patch.setattr(planning, "_Counting", Observed)
    checks = read.admission(patch)
    calls = await read.provider(root, start, path, patch, names)
    assert Counter(ran) == Counter(names * 2) and start[0].to_dict() == draft
    batch_check(completion)
    requests = completion.requests[-4:]
    if path.startswith(("planner", "senior")):
        assert requests[-1]["model"] == ("openrouter/advisor-under-test" if path.startswith("senior") else _PLANNER_MODEL)
        for request in requests[-2:]:
            assert request["messages"][-1]["content"] == planning._CLOSED
    for n in names:
        for i in range(3):
            key = f"call_{i}_{n}"
            item = saved.pop(key)
            private = ARGS[n] if i else ARGS[n] | read.EXTRA
            if not i and n == REFS and path.endswith("_strict"):
                # The loop preserves the supplied object privately even when its invocation records a refusal marker.
                sentinel = {"_invalid_wire_arguments": True, "field_count": 2}
                private = read.STRICT | read.EXTRA if path in ("web_strict", "stage_strict") else sentinel
            assert (item.tool_name, item.arguments.content) == (n, _json(private))
            assert item.arguments.retained_sha256 == sha256(_json(private).encode()).hexdigest()
            if i and n in (PAGE, WHOLE):
                assert len(_feedback(requests[i + 1]["messages"], key)[0].text.encode()) <= (4096 if n == PAGE else 262144)
    assert not saved
    return calls, checks


def evidence(rows: Any, names: tuple[str, ...]) -> Row:
    items = {}
    for row in rows:
        if row.role == "audit" and row.tool_calls and row.tool_calls[0]["_kind"] == "composer_diagnostic_evidence":
            item = ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=SID)
            if item.tool_name in names and item.status in ("success", "arg_error", "failed"):
                assert item.tool_call_id not in items
                items[item.tool_call_id] = item
    return items


@asynccontextmanager
async def local(root: Path, state: Any) -> AsyncIterator[tuple[Row, Any]]:
    sessions = sessions_for(data_dir=root)
    engine = sessions._engine
    try:
        with engine.begin() as conn:
            _make_session(conn, session_id=SID, user_id=USER)
            grant_test_pipeline_user(conn, identity_id=USER)
            seed_session_operation_fence(conn, SID, owner_instance_id=sessions.session_operation_owner_instance_id)
        async with acquire_compose_context(sessions, UUID(SID)) as ctx:
            await store.fill(sessions, engine, UUID(SID), root, ctx, state)
            seed(engine, root)
            opts = {"session_engine": engine, "session_id": SID, "data_dir": str(root), "user_id": USER, "secret_service": Inventory()}
            yield opts | {"session_operation_context": ctx, "session_operation_authority": sessions.session_operation_authority}, sessions
    finally:
        engine.dispose()


def held(opts: Row, root: Path) -> Any:
    with opts["session_engine"].connect() as conn:
        return store.held(conn, root)


@pytest.mark.parametrize("names", GROUPS)
async def test_paths(
    names: tuple[str, ...], catalog: Any, tmp_path: Path, caplog: Any, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, start = catalog[0], catalog[1]["ordinary"]
    monkeypatch.setattr(read, "arguments", arguments)
    monkeypatch.setattr(read, "NO_ARGS", (*read.NO_ARGS, REFS))
    assert set(RECORDINGS) == set(ARGS) == {name for group in GROUPS for name in group}
    caplog.set_level(logging.DEBUG)
    draft = deepcopy(start[0].to_dict())
    expected = {n: answers(n) for n in names}
    changed = []
    for n in names:
        rules(n, live, start)
    for path in read.PROVIDER:
        with pytest.MonkeyPatch.context() as patch:
            calls, checks = await provider(tmp_path / path, start, path, names, draft, patch)
            safe(calls)
            for n in names:
                if path == "web":
                    source = (read.HERE / f"{n}.json").read_bytes()
                    safe(source)
                    doc = json.loads(source, object_pairs_hook=_unique_json_object)
                    repair = UUID_ERROR if n in BY_ID else REPAIR if n == REFS else ""
                    texts = read.taught(n, live) if n in (ALL, READY) else read.read_teaching(n, live, repair)
                    for (said, label, proof), text in zip(doc["teaching"], texts, strict=True):
                        assert said == text and label in ("test_paths", "test_examples", "open", "known")
                        assert proof.strip() and (label == "open") == (proof == "recorded, not proved")
                    if _json(doc["web"]) != _json(read.recording(n, {"ordinary": calls})):
                        read.renew(n, doc, {"ordinary": calls}, tmp_path)
                        safe((tmp_path / f"{n}.json").read_bytes())
                        changed.append(n)
                    if doc["web"]:
                        steps = [
                            {"tool": n, "arguments": a, "answer": expected[n][i]} for i, a in enumerate((ARGS[n] | read.EXTRA, ARGS[n]))
                        ]
                        assert _json(blocks.unfold(doc["web"])) == _json([{"start": "ordinary", "steps": steps}])
                compare(n, path, start, draft, expected[n], calls[n], checks[n])
    async with local(tmp_path, start[0]) as (opts, _):
        before = held(opts, tmp_path)
        for path in sorted(read.LOCAL.keys() - {"mcp"}):
            for n in names:
                with pytest.MonkeyPatch.context() as patch:
                    ran = setup(patch, opts["secret_service"], draft)
                    patch.setattr(read, "ToolContext", partial(ToolContext, **opts))
                    patch.setattr(direct, "execute_tool", partial(execute_tool, **opts))
                    checks = read.admission(patch)
                    results = read.python_calls(n, start, path, live, patch)
                    after = held(opts, tmp_path)
                    safe(results, after)
                    assert before == after and ran == [n]
                    compare(n, path, start, draft, expected[n], results, checks[n])
    safe(caplog.text, [vars(r) for r in caplog.records], capsys.readouterr())
    assert not changed, f"Review Web candidates for {changed} in {tmp_path}"


@pytest.mark.parametrize("i", [*FOREIGN, UNKNOWN])
async def test_foreign(i: int, catalog: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state, view, _ = catalog[1]["ordinary"]
    draft, args = deepcopy(state.to_dict()), {"blob_id": IDS[i]}
    monkeypatch.setattr(store, "add_waiting_proposal", lambda connection, session_id: None)
    async with local(tmp_path, state) as (opts, sessions):
        ctx = opts["session_operation_context"]
        msg = await sessions.add_message(UUID(SID), "user", "Read.", writer_principal="route_user_message", session_operation_context=ctx)
        reply = _response(*[(n, args) for n in BY_ID])
        completion = planning._Counting(sessions, SID, tmp_path, reply, _text_response("I cannot propose a change."))
        settings = _settings_for(ToolContractDialect.NONE).model_copy(update={"data_dir": tmp_path, "composer_max_tool_calls_per_turn": 4})
        service = ComposerServiceImpl.for_trained_operator(
            catalog=view._full, settings=settings, sessions_service=sessions, session_engine=sessions._engine
        )
        monkeypatch.setattr("litellm.acompletion", completion)
        monkeypatch.setattr(service._advisor_checkpoint, "_run_advisor_checkpoint", _clean_advisor_checkpoint)
        origin: Row = {"session_id": SID, "current_state_id": str(store.SAVED_DRAFT), "user_id": USER, "user_message_id": str(msg.id)}
        result = await service.compose(msg.content, [], state, session_operation_context=ctx, **origin)
        await completion.count()
        batch_check(completion)
        assert result.state.to_dict() == draft
        saved = evidence(await sessions.get_messages(UUID(SID), limit=None), BY_ID)
        before = held(opts, tmp_path)
        for j, n in enumerate(BY_ID, 1):
            direct_result = execute_tool(n, args, state, view, plugin_snapshot=view.snapshot, **opts)
            assert direct_result.updated_state.to_dict() == draft and held(opts, tmp_path) == before
            key = f"call-{j}"
            item = saved.pop(key)
            assert (item.tool_name, item.status, item.arguments.content) == (n, "failed", _json(args))
            shown = _feedback(completion.requests[1]["messages"], key)[0].text
            message = "Blob not found for this session." if n == META else "Blob '<id>' not found."
            error = {"component": "rejected_mutation", "message": message, "severity": "high"}
            expected = {"success": False, "validation": VALID | {"is_valid": False, "errors": [error]}, "affected_nodes": [], "version": 1}
            for answer in direct_result.to_dict(), json.loads(shown), json.loads(item.result.content):
                assert _json(answer).replace(IDS[i], "<id>") == _json(expected)
        assert not saved


async def test_examples(catalog: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, capsys: Any) -> None:
    state, view, _ = catalog[1]["ordinary"]
    caplog.set_level(logging.DEBUG)
    with pytest.raises(AssertionError):
        safe({"record": [VALUES["SAVED"]]})
    async with local(tmp_path, state) as (opts, _):
        inventory = opts["secret_service"]
        setup(monkeypatch, inventory, deepcopy(state.to_dict()))

        def call(n: str, i: int = 0, *, ok: bool = True, **args: Any) -> Any:
            request = ({"blob_id": IDS[i]} if i else {}) | args
            inventory.requested = args.get("name")
            before = held(opts, tmp_path)
            try:
                result = execute_tool(n, request, state, view, plugin_snapshot=view.snapshot, **opts)
            finally:
                safe(before, after := held(opts, tmp_path))
                assert before == after
            assert result.success is ok
            safe(result, result.to_dict(), caplog.text, [vars(r) for r in caplog.records], capsys.readouterr())
            if not ok:
                assert result.data is None and not result.post_call_hints and len(result.validation.errors) == 1
            return result

        for n in BY_ID:
            if n != META:
                message = f"Blob '{IDS[PENDING]}' is not readable — status is 'pending', expected 'ready'."
                assert call(n, PENDING, ok=False).validation.errors[0].message == message
            assert call(n, blob_id="bad", ok=False).validation.errors[0].message == UUID_ERROR
        assert call(META, PENDING).data == META_ROWS[PENDING]
        assert call(META, NOTE).data["size_bytes"] == len(DATA[NOTE][2])
        assert call(WHOLE, NOTE).data == content(NOTE, whole=True)
        for n in (PAGE, WHOLE):
            call(n, PNG, ok=False)
            assert "262145 bytes, over the 262144-byte limit" in call(n, LARGE, ok=False).validation.errors[0].message
            for digest in (None, META_ROWS[LINES]["content_hash"]):
                assert call(n, LINES, expected_content_hash=digest).data == content(LINES, whole=n == WHOLE)
            mismatch = call(n, NOTE, ok=False, expected_content_hash="0" * 64)
            assert mismatch.validation.errors[0].message == "Blob content changed; restart inspection with its current content hash."
        assert len(json.dumps(SUCCESS | {"data": content(ESCAPED, whole=True)}).encode()) > 262144
        assert "complete serialized response" in call(WHOLE, ESCAPED, ok=False).validation.errors[0].message
        assert call(PAGE, ESCAPED).data == content(ESCAPED)
        digest = META_ROWS[NOTE]["content_hash"]
        offset: int | None = 0
        reconstructed = ""
        lengths: set[int] = set()
        while offset is not None:
            page = call(PAGE, NOTE, offset_chars=offset, expected_content_hash=digest).data
            assert page == content(NOTE, offset) and page["end_char"] > offset
            lengths.add(len(page["content"]))
            reconstructed += page["content"]
            offset = page["next_offset_chars"]
        assert len(lengths) > 1 and reconstructed.encode() == DATA[NOTE][2]
        end = len(reconstructed)
        assert call(PAGE, NOTE, offset_chars=end, expected_content_hash=digest).data == content(NOTE, end)
        beyond = call(PAGE, NOTE, ok=False, offset_chars=end + 1, expected_content_hash=digest)
        assert beyond.validation.errors[0].message == "Blob content offset exceeds its decoded character length."
        wrong = call(PAGE, NOTE, ok=False, offset_chars=1, expected_content_hash="0" * 64)
        assert wrong.validation.errors[0].message == "Blob content changed; restart inspection with its current content hash."
        with pytest.raises(ToolArgumentError):
            call(PAGE, NOTE, offset_chars=1)
        for i in (CSV, LINES, LARGE):
            assert deep_thaw(call(INSPECT, i, encoding=None).data) == inspection(i)
        numbers = inspect_blob_content(content=b'{"qty":42,"code":"42"}\n{"later":true}\n', filename="orders.txt", mime_type="text/jsonl")
        assert numbers.source_kind == "jsonl" and numbers.observed_headers == ("qty", "code", "later")
        assert numbers.inferred_types == {"qty": "int", "code": "int", "later": "bool"}
        headerless = inspect_blob_content(content=b"123,42\n456,43\n", filename="orders.csv", mime_type="text/csv")
        assert headerless.observed_headers == ("123", "42")
        assert headerless.inferred_types == {"123": "int", "42": "int"}
        assert deep_thaw(call(INSPECT, CSV, encoding="utf8").data) == inspection(CSV, True)
        call(INSPECT, CSV, ok=False, encoding="unsupported")
        call(INSPECT, LINES, ok=False, encoding="utf8")
        for name in (*LIVE, "missing", "", "saved"):
            assert call(CHECK, name=name).data == STATUS.get(name, {"name": name, "available": False})
        seed(opts["session_engine"], tmp_path, more=True)
        for n in (ALL, READY):
            total = 57 if n == READY else 58
            kind = "ready files" if n == READY else "files"
            for pos in (0, 1, 50, MAX):
                result = call(n, offset=pos)
                assert _json(deep_thaw(result.data)) == _json(listing(n, pos, more=True))
                (hint,) = result.post_call_hints
                if pos == 0:
                    assert IDS[ORDERS] not in _json(deep_thaw(result.data))
                    lead = f"the 50 newest of {total} {kind} in this session are shown; {total - 50} older {kind} are not listed."
                else:
                    lead = f"showing {max(0, min(50, total - pos))} of {total} {kind} at offset {pos}."
                    lead += f" {total - pos - 50} older {kind} are not listed." if pos + 50 < total else f" 0 older {kind} remain."
                next_page = f'To see older files, call this same tool with `{{"offset": {pos + 50}}}`.'
                tail = "Use eligible ready files on other pages by ID. No tool finds a file by name."
                assert hint.text == f"Incomplete list: {lead} {next_page if pos + 50 < total else 'End of list.'} {tail}"
        assert call(META, ORDERS).data == META_ROWS[ORDERS]
