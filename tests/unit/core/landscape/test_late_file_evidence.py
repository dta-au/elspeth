"""The recorded calls and the journal name a file that storage has not shown yet as late, not as damage."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from time import monotonic

import pytest

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.row_data import CallDataState
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.journal_payloads import prepare_field
from elspeth.core.payload_ledger import files, inline
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.unit.core.landscape.test_call_payload_publication import _Run, _run

_CONTENT = b"registered bytes"
_DIGEST = sha256(_CONTENT).hexdigest()


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(files, "sleep", lambda _: None)


def _shared(run: _Run) -> RunPayloadStore:
    """A second worker of the same RUN on shared storage. It holds nothing yet."""
    return RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token, policy=RunPayloadPolicy.for_storage(shared=True))


def _file(root: Path, digest: str) -> Path:
    return root / "payloads" / digest[:2] / digest


def test_a_recorded_call_names_a_late_file_as_late_and_not_as_damage(tmp_path: Path) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        call = run.factory.execution.record_operation_call(
            run.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": 1}),
            RawCallPayload({"answer": 2}),
            coordination_token=run.token,
        )
        execution = RecorderFactory(run.db, payload_store=_shared(run)).execution
        for ref, read in ((call.request_ref, execution.get_call_request_data), (call.response_ref, execution.get_call_response_data)):
            assert ref is not None
            path = _file(tmp_path, ref)
            hidden = path.with_name("not-shown-yet")
            path.rename(hidden)
            with pytest.raises(files.PayloadUnavailableError):
                read(call.call_id)
            hidden.rename(path)
            assert read(call.call_id).state is CallDataState.AVAILABLE


def test_the_journal_records_a_late_file_as_a_read_failure(tmp_path: Path) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        run.store.store(_CONTENT)
        hold = _shared(run).journal_hold(refs=(_DIGEST,))
        # Commit the claims of this process, as another server's are when its file is late here.
        inline.settle_naming(run.store._ledger, [_DIGEST], deadline=monotonic() + 10)
        path = _file(tmp_path, _DIGEST)
        path.rename(path.with_name("not-shown-yet"))
        reader = FilesystemPayloadStore(tmp_path / "payloads")
        field = prepare_field(reader, _DIGEST, supplied=None, hold=hold, max_bytes=1024)
        assert field is not None
        content, error = field.resolve(strict=False)
        assert content is None
        assert error is not None and error.startswith("payload_read_failed: ") and "has not shown" in error
        with pytest.raises(OSError, match="has not shown"):
            field.resolve(strict=True)


def _failing(*_: object, **__: object) -> bytes:
    raise files.PayloadUnavailableError("Payload filesystem operation failed")


def test_a_storage_failure_without_a_lookup_result_is_not_called_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        call = run.factory.execution.record_operation_call(
            run.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": 1}),
            RawCallPayload({"answer": 2}),
            coordination_token=run.token,
        )
        monkeypatch.setattr(RunPayloadStore, "retrieve", _failing)
        with pytest.raises(AuditIntegrityError, match="Call request payload retrieval failed"):
            run.factory.execution.get_call_request_data(call.call_id)
        with pytest.raises(AuditIntegrityError, match="Payload integrity check failed"):
            run.factory.execution.get_call_response_data(call.call_id)
        reader = FilesystemPayloadStore(tmp_path / "payloads")
        monkeypatch.setattr(reader, "retrieve_bounded", _failing)
        with pytest.raises(files.PayloadUnavailableError, match="operation failed"):
            prepare_field(reader, _DIGEST, supplied=None, hold=None, max_bytes=1024)


def test_a_recorded_call_whose_file_is_gone_from_local_storage_is_still_damage(tmp_path: Path) -> None:
    with _run(f"sqlite:///{tmp_path / 'run.db'}", tmp_path, journal=False) as run:
        call = run.factory.execution.record_operation_call(
            run.operation_id, CallType.HTTP, CallStatus.SUCCESS, RawCallPayload({"prompt": 1}), coordination_token=run.token
        )
        assert call.request_ref is not None
        _file(tmp_path, call.request_ref).unlink()
        with pytest.raises(AuditIntegrityError, match="Call request payload retrieval failed"):
            run.factory.execution.get_call_request_data(call.call_id)
