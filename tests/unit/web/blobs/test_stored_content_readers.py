"""Every reader of a stored file returns the version that its row records, or refuses."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, cast
from uuid import UUID

import pytest
from sqlalchemy import Engine

from elspeth.contracts.blobs import BlobContentMissingError, BlobIntegrityError, BlobRecord
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl, inline_custody_staging_path
from elspeth.web.composer.source_demand import sample_header_for_source
from elspeth.web.composer.state import SourceSpec
from elspeth.web.composer.tools.blobs import _locked_read_ready_blob, _prepare_blob_create
from elspeth.web.composer.tools.sources import _header_only_inline_csv_conflict
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.execution.fanout_guard import _estimate_source_rows
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.execution.retained_inputs import read_retained_input, retain_execution_inputs
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.blobs import test_service as blob_tests
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _session_engine_with_session, execute_tool

_HEADER: Final = ("name", "email")
_STORED: Final = b"name,email\nAda,ada@example.com\n"
# The same size and the same header: only the digest tells the two apart.
_OTHER: Final = b"name,email\nEve,eve@example.com\n"
assert len(_STORED) == len(_OTHER)


@dataclass(frozen=True)
class _Stored:
    engine: Engine
    data_dir: Path
    service: BlobServiceImpl
    record: BlobRecord

    @property
    def session_id(self) -> UUID:
        return self.record.session_id

    @property
    def storage(self) -> Path:
        return Path(self.record.storage_path)

    @property
    def source(self) -> SourceSpec:
        options = {"path": self.record.storage_path, "blob_ref": str(self.record.id), "schema": {"mode": "observed"}}
        return SourceSpec(plugin="csv", on_success="rows", options=options, on_validation_failure="discard")


@pytest.fixture
def stored(tmp_path: Path) -> _Stored:
    engine, session_id = _session_engine_with_session()
    service = BlobServiceImpl(engine, tmp_path)
    with fenced_operation_context(engine, session_id) as context:
        record = asyncio.run(
            service.create_blob(
                UUID(session_id), "people.csv", _STORED, "text/csv", session_operation_context=context, origin=UserRequest()
            )
        )
    return _Stored(engine, tmp_path, service, record)


def _content(stored: _Stored, context: SessionOperationContext) -> bytes:
    return asyncio.run(stored.service.read_blob_content(stored.record.id, session_operation_context=context))


def _prefix(stored: _Stored, context: SessionOperationContext) -> bytes:
    prefix, _digest, total = asyncio.run(
        stored.service.read_blob_content_prefix_verified(stored.record.id, prefix_bytes=10, session_operation_context=context)
    )
    assert total == len(_STORED)
    return prefix


def _preview(stored: _Stored, context: SessionOperationContext) -> bytes:
    preview, truncated = asyncio.run(stored.service.read_blob_preview(stored.record.id, limit_bytes=10, session_operation_context=context))
    assert truncated
    return preview


def _tool_content(stored: _Stored, context: SessionOperationContext) -> bytes:
    _row, content = _locked_read_ready_blob(
        stored.engine,
        str(stored.session_id),
        str(stored.record.id),
        data_dir=str(stored.data_dir),
        session_operation_context=context,
        session_operation_authority=SQLiteLocalSessionOperationAuthority(stored.engine),
    )
    if content is None:
        raise BlobContentMissingError(str(stored.record.id), storage_path=stored.record.storage_path)
    return content


def _inspected(stored: _Stored, context: SessionOperationContext) -> bytes:
    result = execute_tool(
        "inspect_source",
        {"blob_id": str(stored.record.id)},
        _empty_state(),
        _mock_catalog(),
        data_dir=str(stored.data_dir),
        session_engine=stored.engine,
        session_id=str(stored.session_id),
        session_operation_context=context,
        session_operation_authority=SQLiteLocalSessionOperationAuthority(stored.engine),
    )
    if not result.success:
        assert "storage file missing" in str(result.to_dict())
        raise BlobContentMissingError(str(stored.record.id), storage_path=stored.record.storage_path)
    return ",".join(result.data["observed_headers"]).encode()


def _header_scan(stored: _Stored, _context: SessionOperationContext) -> bytes:
    prepared = _prepare_blob_create(
        filename="typed.csv",
        mime_type="text/csv",
        content="name,email\n",
        data_dir=str(stored.data_dir),
        session_id=str(stored.session_id),
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
    )
    refusal = _header_only_inline_csv_conflict(prepared, session_engine=stored.engine, session_id=str(stored.session_id))
    assert refusal is not None
    assert str(stored.record.id) in refusal.message
    return b"name,email"


def _retained(stored: _Stored, _context: SessionOperationContext) -> bytes:
    config = {"source": {"plugin": "csv", "options": {"path": stored.record.storage_path}}}
    frozen = FrozenRunSettings(cast(Any, None), config, {}, None)
    root = stored.data_dir / "retained"
    try:
        _frozen, (retained,) = retain_execution_inputs(frozen, root=root, source_blobs={stored.record.storage_path: stored.record})
    except BaseException:
        assert not root.exists() or list(root.iterdir()) == []
        raise
    return read_retained_input(retained)


def _fork_copy(stored: _Stored, _context: SessionOperationContext) -> bytes:
    fork = blob_tests.TestCopyBlobsForFork()
    target = fork._insert_session(stored.engine, forked_from_session_id=stored.session_id)

    async def copy() -> bytes:
        plan = await fork._plan(stored.service, stored.session_id, target)
        fence = await fork._authorize_copy(stored.service, stored.session_id, target, plan)
        copied = await stored.service.copy_blobs_for_fork(stored.session_id, target, plan, fence, checkpoint=fork._checkpoint)
        return Path(copied[stored.record.id].storage_path).read_bytes()

    return asyncio.run(copy())


_READERS: Final[dict[str, Callable[[_Stored, SessionOperationContext], bytes]]] = {
    "content": _content,
    "verified prefix": _prefix,
    "preview": _preview,
    "tool content": _tool_content,
    "inspect_source": _inspected,
    "header scan": _header_scan,
    "run input": _retained,
    "fork copy": _fork_copy,
}


def _staged_other_bytes(stored: _Stored, _outside: Path) -> None:
    stored.storage.unlink()
    inline_custody_staging_path(stored.storage).write_bytes(_OTHER)


def _missing_bytes(stored: _Stored, _outside: Path) -> None:
    stored.storage.unlink()


def _stage_name(stored: _Stored, _outside: Path) -> None:
    stored.storage.rename(stored.storage.with_name(".not-a-blob.inline-custody-staged"))


def _other_bytes(stored: _Stored, _outside: Path) -> None:
    stored.storage.write_bytes(_OTHER)


def _linked(*, session: bool, content: bytes) -> Callable[[_Stored, Path], None]:
    def damage(stored: _Stored, outside: Path) -> None:
        kept = stored.storage.parent if session else stored.storage
        kept.rename(outside)
        kept.symlink_to(outside, target_is_directory=session)
        stored.storage.write_bytes(content)

    return damage


_DAMAGES: Final[dict[str, tuple[Callable[[_Stored, Path], None], type[Exception]]]] = {
    "staged other bytes": (_staged_other_bytes, BlobContentMissingError),
    "missing bytes": (_missing_bytes, BlobContentMissingError),
    "stage name": (_stage_name, BlobContentMissingError),
    "other bytes": (_other_bytes, BlobIntegrityError),
    "linked session, stored bytes": (_linked(session=True, content=_STORED), AuditIntegrityError),
    "linked session, other bytes": (_linked(session=True, content=_OTHER), AuditIntegrityError),
    "linked file, stored bytes": (_linked(session=False, content=_STORED), AuditIntegrityError),
    "linked file, other bytes": (_linked(session=False, content=_OTHER), AuditIntegrityError),
}


@pytest.mark.parametrize("reader", _READERS)
def test_a_reader_returns_the_stored_version(stored: _Stored, reader: str) -> None:
    with fenced_operation_context(stored.engine, stored.session_id) as context:
        content = _READERS[reader](stored, context)
    assert _STORED.startswith(content)
    assert content


@pytest.mark.parametrize("damage", _DAMAGES)
@pytest.mark.parametrize("reader", _READERS)
def test_a_reader_refuses_a_damaged_file(stored: _Stored, tmp_path: Path, reader: str, damage: str) -> None:
    apply, refusal = _DAMAGES[damage]
    apply(stored, tmp_path / "outside")
    if reader == "header scan" and refusal is BlobContentMissingError:
        refusal = AuditIntegrityError
    with fenced_operation_context(stored.engine, stored.session_id) as context, pytest.raises(refusal) as refused:
        _READERS[reader](stored, context)
    assert type(refused.value) is refusal


@pytest.mark.parametrize("damage", [name for name, (_apply, refusal) in _DAMAGES.items() if refusal is not BlobIntegrityError])
def test_an_estimate_or_a_sample_abstains_where_the_file_is_not_the_blobs_own(stored: _Stored, tmp_path: Path, damage: str) -> None:
    assert sample_header_for_source(stored.source) == _HEADER
    assert _estimate_source_rows(stored.source, data_dir=stored.data_dir) == 1
    _DAMAGES[damage][0](stored, tmp_path / "outside")
    assert sample_header_for_source(stored.source) is None
    assert _estimate_source_rows(stored.source, data_dir=stored.data_dir) is None


@pytest.mark.parametrize("kind", ["composer tool", "run output", "fork copy"])
def test_a_file_that_no_upload_wrote_is_read_the_same_way(stored: _Stored, kind: str) -> None:
    service = stored.service
    if kind == "composer tool":
        with fenced_operation_context(stored.engine, stored.session_id) as context:
            created = execute_tool(
                "create_blob",
                {"filename": "typed.csv", "mime_type": "text/csv", "content": _OTHER.decode()},
                _empty_state(),
                _mock_catalog(),
                data_dir=str(stored.data_dir),
                session_engine=stored.engine,
                session_id=str(stored.session_id),
                session_operation_context=context,
                session_operation_authority=SQLiteLocalSessionOperationAuthority(stored.engine),
                **_typed_by_the_user(stored),
            )
        assert created.success, json.dumps(created.to_dict(), default=str)
        session_id, blob_id, expected = stored.session_id, UUID(created.data["blob_id"]), _OTHER
    elif kind == "run output":
        with fenced_operation_context(stored.engine, stored.session_id) as context:
            run_id = UUID(
                asyncio.run(
                    blob_tests._seed_active_run(
                        stored.engine, stored.session_id, session_operation_context=context, source=blob_tests._RUN_SOURCE, status="running"
                    )
                )
            )
        with fenced_operation_context(stored.engine, stored.session_id, operation_kind=SessionOperationKind.EXECUTE) as context:
            pending = blob_tests.reserve_output_blob(service, stored.session_id, run_id, context)
            Path(pending.storage_path).write_bytes(_OTHER)
            finalized = asyncio.run(service.finalize_run_output_blobs(run_id, success=True, session_operation_context=context))
        assert finalized.errors == ()
        session_id, blob_id, expected = stored.session_id, pending.id, _OTHER
    else:
        with fenced_operation_context(stored.engine, stored.session_id) as context:
            assert _fork_copy(stored, context) == _STORED
        with stored.engine.connect() as conn:
            copied = conn.exec_driver_sql("SELECT id, session_id FROM blobs WHERE id != ?", (str(stored.record.id),)).one()
        blob_id, session_id, expected = UUID(copied[0]), UUID(copied[1]), _STORED
        # The fork is finished: its session is opened and the copying operation has ended.
        with stored.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE sessions SET archived_at = NULL WHERE id = ?", (str(session_id),))
        ended = blob_tests.seed_live_compose_context(stored.engine, session_id)
        SQLiteLocalSessionOperationAuthority(stored.engine).release(ended)

    with fenced_operation_context(stored.engine, session_id) as context:
        record, content = service.read_blob_content_sync(blob_id, context)
        preview = asyncio.run(service.read_blob_preview(blob_id, limit_bytes=1000, session_operation_context=context))
    assert content == expected
    assert preview == (expected, False)
    assert Path(record.storage_path).read_bytes() == expected


def _typed_by_the_user(stored: _Stored) -> dict[str, str]:
    from tests.unit.web.composer.test_tools import _verbatim_blob_context

    return _verbatim_blob_context(stored.engine, str(stored.session_id), _OTHER.decode())
