"""JSONL events sidecar recorder for the standalone composer MCP server.

Every dispatch through ``_dispatch_tool`` records one
:class:`ComposerToolInvocation` line to
``{scratch_dir}/{session_id}.events.jsonl``. The sidecar is append-only;
each line contains a flat invocation with its public result attribution.

Pre-resolution buffering
------------------------
Standalone MCP sessions resolve their ID lazily on successful
``new_session`` or ``load_session``. Until then, ``record()`` buffers
lines in memory. The server calls :meth:`resolve_session` after binding
the active audit session so its pending lines reach the correct sidecar
even if the LLM emits no further tool calls.

Locking discipline
------------------
The recorder uses its own per-session ``threading.Lock`` (NOT the
:class:`~elspeth.composer_mcp.session.SessionManager` lock) — those guard
the canonical session JSON write contract (version-check + atomic
replace), which the events sidecar does not need. Reusing them would
serialize every tool dispatch behind any in-progress whole-session
save. Cross-process safety is out of scope: the standalone MCP server
is single-tenant per scratch dir.

Resolved writes are durable on return after write, flush, fsync and close.
An append failure stops this recorder. A failed write may have reached
disk, so inspect the sidecar before starting a new recorder.

Layer: L3 (application). Imports L0 (contracts), Pydantic JSON types and stdlib.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict

from pydantic import JsonValue

from elspeth.contracts.composer_audit import (
    ComposerToolInvocation,
    ComposerToolRecorder,
    ComposerToolStatus,
    PublicResultVariants,
    public_result_variants,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.json_parser import parse_json_strict

__all__ = ["JsonlEventRecorder", "events_sidecar_path", "verify_events_sidecar_integrity"]


# Per-session lock registry. Mirrors the pattern in ``composer_mcp/session.py``
# but is a SEPARATE registry — these locks guard appends to the events sidecar,
# not the canonical session JSON file. Sharing the registry would serialize
# every tool dispatch behind any in-progress whole-session save.
_EVENT_LOCKS: dict[str, threading.Lock] = {}
_EVENT_LOCKS_REGISTRY_MUTEX = threading.Lock()


def _event_lock(session_id: str) -> threading.Lock:
    """Return the process-local mutex guarding one session's events sidecar."""
    if session_id in _EVENT_LOCKS:
        return _EVENT_LOCKS[session_id]
    with _EVENT_LOCKS_REGISTRY_MUTEX:
        if session_id not in _EVENT_LOCKS:
            _EVENT_LOCKS[session_id] = threading.Lock()
        return _EVENT_LOCKS[session_id]


def events_sidecar_path(scratch_dir: Path, session_id: str) -> Path:
    """Return the canonical sidecar path for a session_id.

    Mirrors ``SessionManager._session_path`` shape — same scratch_dir,
    sibling file name with ``.events.jsonl`` suffix. The sidecar is
    append-only evidence and intentionally outlives ``SessionManager.delete``;
    delete_session appends its tombstone to the existing history after the
    canonical session JSON is removed.
    """
    return scratch_dir / f"{session_id}.events.jsonl"


def recovery_sidecar_path(scratch_dir: Path, session_id: str) -> Path:
    """Return the file that takes a session's records once its events sidecar refuses one."""
    return scratch_dir / f"{session_id}.events.recovered.jsonl"


def _check_digest(label: str, canonical: str, digest: str) -> None:
    try:
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise AuditIntegrityError(f"{label} canonical bytes are invalid") from None
    if digest != expected:
        raise AuditIntegrityError(f"{label}_hash mismatch")


def _sidecar_variants(
    status: ComposerToolStatus,
    arguments_canonical: JsonValue,
    arguments_hash: JsonValue,
    result_canonical: JsonValue,
    result_hash: JsonValue,
) -> PublicResultVariants:
    """Check the dispatch bindings before attributing the retained public result."""
    if type(arguments_canonical) is not str or type(arguments_hash) is not str:
        raise AuditIntegrityError("arguments digest pair must contain strings")
    _check_digest("arguments", arguments_canonical, arguments_hash)
    if result_canonical is not None or result_hash is not None:
        if type(result_canonical) is not str or type(result_hash) is not str:
            raise AuditIntegrityError("result digest pair must contain two strings or two nulls")
        _check_digest("result", result_canonical, result_hash)
    return public_result_variants(status, result_canonical is not None)


class _ResultVariantTags(TypedDict):
    """What the events sidecar adds to a recorded call: the variants of its result."""

    display_result_variant: str
    result_variant: NotRequired[str]


def _check_ordered_arguments(tool_name: JsonValue, status: ComposerToolStatus, canonical: JsonValue, digest: JsonValue) -> None:
    """Check the arguments in their declared order, which only a ``set_pipeline`` call has.

    A refused argument leaves no ordered form beside its value-free record.
    """
    if canonical is None and digest is None:
        if tool_name == "set_pipeline" and status is ComposerToolStatus.SUCCESS:
            raise AuditIntegrityError("successful set_pipeline record has no ordered arguments")
        return
    if type(canonical) is not str or type(digest) is not str:
        raise AuditIntegrityError("ordered arguments digest pair must contain two strings or be absent")
    if tool_name != "set_pipeline" or status is ComposerToolStatus.ARG_ERROR:
        raise AuditIntegrityError("record must not carry ordered arguments")
    _check_digest("authority_arguments", canonical, digest)


def _sidecar_line(invocation: ComposerToolInvocation) -> str:
    variants = _sidecar_variants(
        invocation.status, invocation.arguments_canonical, invocation.arguments_hash, invocation.result_canonical, invocation.result_hash
    )
    _check_ordered_arguments(
        invocation.tool_name, invocation.status, invocation.authority_arguments_canonical, invocation.authority_arguments_hash
    )
    tags: _ResultVariantTags = {"display_result_variant": variants.display.value}
    if variants.canonical is not None:
        tags["result_variant"] = variants.canonical.value
    return json.dumps({**invocation.to_dict(), **tags}, sort_keys=True, separators=(",", ":")) + "\n"


class JsonlEventRecorder(ComposerToolRecorder):
    """Append-only JSONL recorder for composer tool dispatches.

    Args:
        scratch_dir: The MCP scratch dir (same as ``SessionManager``).
        session_id_provider: Callable returning the current session_id
            (``None`` until ``new_session``/``load_session`` resolves it).
            The recorder reads this on every ``record()`` under the
            same lock used by :meth:`resolve_session`.

    The recorder lock orders session lookup, buffering, and writes with
    resolution. Per-session locks serialize appends across recorders.
    """

    def __init__(
        self,
        scratch_dir: Path,
        session_id_provider: Callable[[], str | None],
    ) -> None:
        self._dir = scratch_dir
        self._provider = session_id_provider
        self._buffer: list[str] = []
        self._buffer_lock = threading.Lock()
        self._append_failed = False
        self._unwritable_sessions: set[str] = set()

    def events_unwritable(self, session_id: str) -> bool:
        """Report whether this session's events sidecar refused a record."""
        with self._buffer_lock:
            return session_id in self._unwritable_sessions

    def _require_writable(self) -> None:
        if self._append_failed:
            raise AuditIntegrityError("MCP audit append failed earlier. Inspect the sidecar before restarting the recorder.")

    def require_dispatch_ready(self) -> None:
        """Refuse new work once a previous append has an uncertain outcome."""
        with self._buffer_lock:
            self._require_writable()

    def record(self, invocation: ComposerToolInvocation) -> None:
        """Persist one invocation. Buffers if no session_id is resolved yet.

        **Pre-resolution data loss** (documented deliberately): records
        pushed before the first session_id resolution live in process
        memory. If the process exits before resolution (e.g. the very
        first ``new_session`` call raises and the MCP server dies), the
        buffered records are lost. This is acceptable for the standalone
        MCP — the records describe an attempt that itself failed before
        any session existed; there is no canonical session id to attach
        them to. The same dispatch's failure is observable from the LLM
        side (the ``CallToolResult`` carried ``isError=True``) and from
        upstream LiteLLM tracing. If durable pre-resolution audit becomes
        required, ``_pending_{pid}_{started_ns}.events.jsonl`` with an
        atomic rename on resolve is the canonical fix — flagged but not
        implemented.
        """
        # Resolution must not drain the buffer between observing an
        # unresolved session and adding its line. Bind the destination
        # before serialization so a session change during encoding cannot
        # redirect this call or the buffered calls it resolves.
        with self._buffer_lock:
            self._require_writable()
            sid = self._provider()
            line = _sidecar_line(invocation)
            if sid is None:
                self._buffer.append(line)
                return
            self._drain_buffer_to(sid)
            self._append(line, sid)

    def record_for_session(self, invocation: ComposerToolInvocation, session_id: str) -> None:
        """Record a call bound to its session before an await.

        The current buffer may belong to a later unsaved checkout. Only
        resolution of that checkout may claim those lines.
        """
        with self._buffer_lock:
            self._require_writable()
            self._append(_sidecar_line(invocation), session_id)

    def resolve_session(self, session_id: str) -> None:
        """Drain the pre-resolution buffer to ``session_id``'s sidecar.

        Called by the MCP server immediately after binding the active
        audit session so the buffer flushes even if no further
        tool calls follow. Idempotent — repeated calls with the same
        ``session_id`` are no-ops once the buffer is drained.
        """
        with self._buffer_lock:
            self._require_writable()
            self._drain_buffer_to(session_id)

    def _drain_buffer_to(self, session_id: str) -> None:
        """Drain while the caller holds the recorder lock across the write."""
        if not self._buffer:
            return
        self._append("".join(self._buffer), session_id)
        self._buffer.clear()

    def _append(self, payload: str, session_id: str) -> None:
        """Append one or more JSONL lines to the session's sidecar.

        fsync after each batch — audit primacy: the dispatch must not
        report success to the LLM without the audit record durable on
        disk. See the logging-telemetry-policy skill §The Primacy Test:
        audit always fires first, synchronously.
        """
        # All callers hold the recorder lock. Only a successful close can
        # confirm the batch. When neither file of the session takes it, the
        # directory is at fault: propagate the first failure unchanged and
        # refuse every subsequent attempt, even if the provider changes.
        self._append_failed = True
        recovery_path = recovery_sidecar_path(self._dir, session_id)
        if session_id in self._unwritable_sessions:
            self._write(payload, recovery_path, session_id)
        else:
            try:
                self._write(payload, events_sidecar_path(self._dir, session_id), session_id)
            except OSError as exc:
                # The next file in the same directory tells one bad file from
                # a bad store, and keeps the batch with its own session. The
                # sidecar may hold part of the batch or all of it.
                try:
                    self._write(payload, recovery_path, session_id)
                except OSError:
                    raise exc from None
                self._unwritable_sessions.add(session_id)
        self._append_failed = False

    def _write(self, payload: str, path: Path, session_id: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Open / write / fsync / close pattern — one durability barrier
        # per batch. ``"a"`` mode positions the file pointer at EOF on
        # every open, so concurrent processes cannot interleave bytes
        # within a single ``write()`` of POSIX-atomic size; lines >
        # PIPE_BUF (4 KiB) are still safe under our process-local lock.
        # See module docstring on cross-process scope.
        with _event_lock(session_id), open(path, "a", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())


def _verify_sidecar_line(line: bytes) -> None:
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError:
        raise AuditIntegrityError("invalid UTF-8 in sidecar") from None
    record, error = parse_json_strict(text)
    if error is not None or type(record) is not dict:
        # Parser diagnostics can include user-supplied object keys.
        raise AuditIntegrityError("invalid sidecar JSON object")
    status = record["status"]
    if type(status) is not str or status not in ComposerToolStatus:
        raise AuditIntegrityError("invalid sidecar status")
    variants = _sidecar_variants(
        ComposerToolStatus(status),
        record["arguments_canonical"],
        record["arguments_hash"],
        record["result_canonical"],
        record["result_hash"],
    )
    variants.require_tags(record)
    _check_ordered_arguments(
        record["tool_name"],
        ComposerToolStatus(status),
        record["authority_arguments_canonical"] if "authority_arguments_canonical" in record else None,
        record["authority_arguments_hash"] if "authority_arguments_hash" in record else None,
    )


def verify_events_sidecar_integrity(path: Path) -> None:
    """Verify stored byte digests and public result attribution on every line.

    Untagged older evidence is refused. The verifier checks the exact UTF-8
    strings on disk without re-canonicalizing them. It cannot detect a
    consistent rewrite of both a payload and its digest.

    Invalid records raise ValueError with the path and physical line number.
    """
    with path.open("rb") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                _verify_sidecar_line(line)
            except KeyError:
                raise ValueError(f"Tier-1 audit anomaly at {path}:{lineno}: missing sidecar field") from None
            except AuditIntegrityError as exc:
                raise ValueError(f"Tier-1 audit anomaly at {path}:{lineno}: {exc}") from None
