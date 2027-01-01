import hashlib
import json
from uuid import UUID

import pytest
import pytest_asyncio

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.errors import FrameworkBugError
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.advisor_transcript import AdvisorTranscriptHistory, AdvisorTranscriptOwner
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tools.blobs import _locked_read_ready_blob
from elspeth.web.composer.turn_effects import TurnEvidence
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.composer.conftest import build_test_sessions_service
from tests.unit.web.composer.test_blob_inline_tools import execute_tool
from tests.unit.web.composer.test_source_rebind_keeps_description import _empty_state, _execute

pytestmark = pytest.mark.asyncio
_READERS = ("get_blob_content", "read_attachment")
_CODECS = ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
_TAGS = {"utf-8": "utf-8-sig", **{codec: codec for codec in _CODECS[1:]}}
_UTF7 = b"+/v8-" + "Zürich".encode("utf-7")


@pytest_asyncio.fixture
async def marked_files(tmp_path):
    sessions = build_test_sessions_service(data_dir=tmp_path)
    engine = sessions._engine
    try:
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="reader")
        session_id = (await sessions.create_session("reader", "Marked files", "local")).id
        storage = BlobServiceImpl(engine, tmp_path)
        with fenced_operation_context(engine, session_id) as operation:
            environment = {
                "engine": engine,
                "session_id": str(session_id),
                "data_dir": str(tmp_path),
                "operation": operation,
                "authority": sessions.session_operation_authority,
            }

            async def upload(body: bytes):
                return await storage.create_blob(
                    session_id,
                    "text.txt",
                    body,
                    "text/plain",
                    session_operation_context=operation,
                    origin=UserRequest(),
                )

            yield environment, upload, sessions
    finally:
        engine.dispose()


@pytest.mark.parametrize("tool", _READERS)
@pytest.mark.parametrize("raw", [_UTF7, b"caf\xe9", *(("\ufeffA").encode(codec) + b"\xff" for codec in _CODECS)])
async def test_readers_refuse_unsupported_or_invalid_marked_text(marked_files, tool, raw):
    environment, upload, _sessions = marked_files
    blob = await upload(raw)
    result = _execute(tool, {"blob_id": str(blob.id)}, _empty_state(), environment)
    assert not result.success
    assert result.data is None
    if raw == _UTF7:
        assert tuple(error.message for error in result.validation.errors) == (
            f"Blob '{blob.id}' uses marked UTF-7 text, which is not supported. Save it as UTF-8, UTF-16, or UTF-32 and upload it again.",
            "No source configured.",
            "No sinks configured.",
        )


@pytest.mark.parametrize("tool", _READERS)
@pytest.mark.parametrize("codec", [None, *_CODECS])
async def test_readers_decode_one_leading_encoding_mark_and_keep_raw_identity(marked_files, tool, codec):
    environment, upload, _sessions = marked_files
    text = "Zürich😀"
    raw = ("\ufeff" + text).encode(codec) if codec else text.encode()
    blob = await upload(raw)

    result = _execute(tool, {"blob_id": str(blob.id)}, _empty_state(), environment)

    assert result.success, result.validation.errors
    assert result.data["content"] == text
    assert result.data["size_bytes"] == len(raw)
    assert result.data["content_hash"] == hashlib.sha256(raw).hexdigest()
    if tool == "read_attachment":
        assert result.data["encoding"] == ("utf-8" if codec is None else _TAGS[codec])
    else:
        assert "encoding" not in result.data


async def _recover(marked_files, tool, arguments, result, admission):
    environment, _upload, sessions = marked_files
    session_id = UUID(environment["session_id"])
    operation = environment["operation"]
    audit = begin_dispatch("call-1", tool, arguments, version_before=1, actor="composer", admission=admission)
    invocation = finish_success(audit, result_payload=result.to_dict(), version_after=1)
    content, envelope = redacted_tool_invocation_content_and_envelope(invocation)
    await sessions.add_message(
        session_id,
        "audit",
        content,
        writer_principal="compose_loop",
        tool_calls=[envelope],
        session_operation_context=operation,
    )
    current = await sessions.add_message(
        session_id,
        "user",
        "Continue",
        writer_principal="route_user_message",
        session_operation_context=operation,
    )
    history = AdvisorTranscriptHistory.from_records(
        session_id=str(session_id),
        actor_user_id="reader",
        current_request_id=str(current.id),
        request=current.content,
        records=await sessions.get_messages(session_id, limit=None),
    )

    def read(blob_id):
        return _locked_read_ready_blob(
            environment["engine"],
            str(session_id),
            blob_id,
            data_dir=environment["data_dir"],
            session_operation_context=operation,
            session_operation_authority=environment["authority"],
        )

    owner = AdvisorTranscriptOwner(request=current.content, history=history, blob_reader=read)
    (event,) = [event for event in json.loads(owner.snapshot().provider_json)["events"] if event["role"] == "tool"]
    assert "recovered_read" in event, event.get("read_body_availability")
    return event["recovered_read"]


@pytest.mark.parametrize("tool", _READERS)
@pytest.mark.parametrize("codec", [None, *_CODECS])
async def test_delivery_admission_and_recovery_use_the_same_marked_text(marked_files, tool, codec):
    environment, upload, _sessions = marked_files
    text = ("\ufeff" if codec else "") + "Zürich😀\r\n" * 650
    raw = ("\ufeff" + text).encode(codec) if codec else text.encode()
    digest = hashlib.sha256(raw).hexdigest()
    blob = await upload(raw)
    state = _empty_state()
    evidence = TurnEvidence(
        session_id=environment["session_id"],
        session_operation_context=environment["operation"],
        request_id="test",
        request="Read",
        initial_state_id=None,
        initial_state=state,
    )
    arguments = {"blob_id": str(blob.id)}
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    first = None
    start = 0
    while True:
        admission = AdmissionCapture.for_call(
            tool,
            state,
            session_scope="session:" + environment["session_id"],
            plugin_snapshot=snapshot,
        )
        result = execute_tool(
            tool,
            arguments,
            state,
            catalog,
            session_engine=environment["engine"],
            session_id=environment["session_id"],
            data_dir=environment["data_dir"],
            session_operation_context=environment["operation"],
            session_operation_authority=environment["authority"],
            admission=admission,
        )
        assert result.success, result.validation.errors
        admitted = admit_discovery_result(tool, result)
        wire = serialize_admitted_discovery_result(admitted)
        data = json.loads(wire)["data"]
        assert evidence.register_blob_page(
            tool_call_id=f"page-{start}",
            admitted=admitted,
            selected_content=wire,
            producer_call_id=f"producer-{start}",
        )
        assert data["content_hash"] == digest and data["size_bytes"] == len(raw)
        assert data["total_chars"] == len(text) and data["start_char"] == start
        end = data["end_char"]
        assert start < end <= len(text) and data["content"] == text[start:end]
        if start == 0:
            first = arguments, result, admission, end
            assert data["truncated"] is (tool == "get_blob_content")
        if tool == "read_attachment":
            assert data["encoding"] == ("utf-8" if codec is None else _TAGS[codec])
            for key, wrong in (
                ("content", text.replace("Z", "X")),
                ("size_bytes", len(raw) - 1),
                ("content_hash", "0" * 64),
                ("encoding", "utf-8" if codec else "utf-16-le"),
            ):
                with pytest.raises(FrameworkBugError):
                    admitted.contract.admit(data | {key: wrong})
        else:
            assert "encoding" not in data
        if not data["truncated"]:
            assert end == len(text) and data["next_offset_chars"] is None
            break
        assert data["next_offset_chars"] == end and len(wire.encode()) <= 4096
        start = end
        arguments = {"blob_id": str(blob.id), "expected_content_hash": digest, "offset_chars": start}

    original_arguments, original_result, original_admission, first_end = first
    recovered = await _recover(marked_files, tool, original_arguments, original_result, original_admission)
    assert recovered["content"] == text[:first_end] and recovered["content_hash"] == digest
    if tool == "read_attachment":
        assert recovered["encoding"] == ("utf-8" if codec is None else _TAGS[codec])
    else:
        assert "encoding" not in recovered
