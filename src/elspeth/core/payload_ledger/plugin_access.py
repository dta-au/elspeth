"""The payload port that plugins receive for a live run.

Successful reads register the digest under the consuming run before returning bytes.

A reference that the RUN refused for a row stays refused, for the same reason,
while a step works on that row, even after the bytes appear. A retry or a
resumed run then gives the row the same result as an uninterrupted one.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from elspeth.contracts.errors import PayloadNotYetVisibleError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyManifest, PayloadDependency
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.rejections import record_refused_references
from elspeth.core.payload_ledger.runtime import RunPayloadStore


class PluginPayloadStore:
    """Read eligible registered payloads and store new ones."""

    __slots__ = ("_declaration_lock", "_declared", "_node_id", "_row_ids", "_run", "_state")

    def __init__(self, run: RunPayloadStore) -> None:
        if not isinstance(run, RunPayloadStore):
            raise TypeError("Expected a RUN payload store")
        self._run = run
        self._node_id: str | None = None
        self._row_ids: tuple[str, ...] = ()
        self._state: tuple[str, PipelineRow] | None = None
        self._declared: dict[str, list[PayloadDependency]] | None = None
        self._declaration_lock = Lock()

    @property
    def run(self) -> RunPayloadStore:
        return self._run

    @contextmanager
    def reading_rows(
        self, row_ids: tuple[str, ...], *, node_id: str | None, state: tuple[str, PipelineRow] | None = None
    ) -> Iterator[None]:
        """Scope reads to the step and the rows of one plugin call. A plugin's own threads share the scope.

        ``state`` gives the node state ID and the input of a call that works on one row.
        """
        with self._declaration_lock:
            previous = self._row_ids, self._node_id, self._state, self._declared
            self._row_ids, self._node_id, self._state, self._declared = row_ids, node_id, state, None
        try:
            yield
        finally:
            with self._declaration_lock:
                self._row_ids, self._node_id, self._state, self._declared = previous

    @contextmanager
    def _row_error(self, content_hash: str) -> Iterator[None]:
        """Report a file that storage has not shown yet as the failure of the row that needs it.

        An operational failure carries no observation. It says nothing about
        this one file, so it stops the run as before.
        """
        try:
            yield
        except PayloadUnavailableError as exc:
            if exc.unseen_digest != content_hash:
                raise
            raise self._late(content_hash) from exc

    def _late(self, content_hash: str) -> Exception:
        """Record the late read as this step's refusal, so a resume and a replay give the step the same answer."""
        if self._state is None or self._declared is None or content_hash not in self._declared:
            return PayloadNotYetVisibleError(content_hash)
        (row_id,), (state_id, row) = self._row_ids, self._state
        declared = DependencyManifest(tuple(self._declared[content_hash]))
        own = declared.refuse({content_hash: DependencyFailure.NOT_YET_VISIBLE}).rejections
        record_refused_references(
            self._run._ledger,
            row_id=row_id,
            unreadable={},
            further_steps={content_hash: own},
            owner_table="node_states",
            owner_key=state_id,
            envelope_sha256=stable_hash(row.to_dict()),
        )
        return PayloadNotYetVisibleError(content_hash, fields=tuple(sorted({r.field for r in own})))

    def _check(self, content_hash: str) -> bool:
        """Only an exact declared reader may reuse its run membership."""
        if type(content_hash) is not str:
            raise TypeError("Expected a payload reference as text")
        if not is_lower_sha256_hex(content_hash):
            # No payload can be stored under this name. Row data supplied it.
            raise PayloadNotFoundError(content_hash or "(empty reference)")
        plan = self._run.dependencies
        with self._declaration_lock:
            if plan is None or self._state is None or self._node_id is None:
                return False
            if self._declared is None:
                # The PipelineRow is frozen. Share its declarations across this
                # call's readers, retaining every location for late refusals.
                declared: dict[str, list[PayloadDependency]] = {}
                for entry in plan.classify(self._state[1], node_id=self._node_id).entries:
                    if entry.node_id == self._node_id:
                        declared.setdefault(entry.sha256, []).append(entry)
                self._declared = declared
            return content_hash in self._declared

    def _read(self, key: str, *, max_bytes: int | None = None, collect: bool = True) -> bytes | None:
        declared = self._check(key)
        plan = self._run.dependencies
        step = None if not self._row_ids or plan is None else plan.reading_step(self._node_id)
        return self._run.read_registered(key, declared=declared, row_ids=self._row_ids, step=step, max_bytes=max_bytes, collect=collect)

    def store(self, content: bytes) -> str:
        return self._run.store(content)

    def retrieve(self, content_hash: str) -> bytes:
        with self._row_error(content_hash):
            data = self._read(content_hash)
            if data is None:
                raise RuntimeError("An unbounded read returned no bytes")
            return data

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        with self._row_error(content_hash):
            return self._read(content_hash, max_bytes=max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            with self._row_error(content_hash):
                self._read(content_hash, collect=False)
        except PayloadNotFoundError:
            return False
        return True


def plugin_payload_port(store: PayloadStore) -> PayloadStore:
    """Give plugins the port over a RUN store. An audit-only store uses its own port."""
    return PluginPayloadStore(store) if isinstance(store, RunPayloadStore) else store
