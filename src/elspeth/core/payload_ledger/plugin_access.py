"""The payload port that plugins receive for a live run.

Successful reads register the digest under the consuming run before returning bytes.

A reference that the RUN refused for a row stays refused, for the same reason,
while a step works on that row, even after the bytes appear. A retry or a
resumed run then gives the row the same result as an uninterrupted one.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from elspeth.contracts.errors import PayloadNotYetVisibleError
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.payload_dependencies import DependencyFailure
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.rejections import RefusedReference, record_refused_references, refusal_for_step_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore


class PluginPayloadStore:
    """Read eligible registered payloads and store new ones."""

    __slots__ = ("_node_id", "_row_ids", "_run", "_state")

    def __init__(self, run: RunPayloadStore) -> None:
        if not isinstance(run, RunPayloadStore):
            raise TypeError("Expected a RUN payload store")
        self._run = run
        self._node_id: str | None = None
        self._row_ids: tuple[str, ...] = ()
        self._state: tuple[str, PipelineRow] | None = None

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
        previous = self._row_ids, self._node_id, self._state
        self._row_ids, self._node_id, self._state = row_ids, node_id, state
        try:
            yield
        finally:
            self._row_ids, self._node_id, self._state = previous

    def _refused(self, content_hash: str) -> RefusedReference | None:
        if not self._row_ids:
            return None
        run = self._run
        step = None if run.dependencies is None else run.dependencies.reading_step(self._node_id)
        with run.db.read_only_connection() as conn:
            return refusal_for_step_on(
                conn,
                namespace=run.binding.namespace,
                run_id=run.run_id,
                row_ids=self._row_ids,
                sha256=content_hash,
                step=step,
            )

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
        plan = self._run.dependencies
        if plan is None or self._state is None or self._node_id is None:
            return PayloadNotYetVisibleError(content_hash)
        (row_id,), (state_id, row) = self._row_ids, self._state
        declared = plan.classify(row, node_id=self._node_id).refuse({content_hash: DependencyFailure.NOT_YET_VISIBLE})
        own = tuple(r for r in declared.rejections if r.node_id == self._node_id)
        if own:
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
        """Check the saved refusal first. Only an exact declared reader may reuse its run membership."""
        if type(content_hash) is not str:
            raise TypeError("Expected a payload reference as text")
        if not is_lower_sha256_hex(content_hash):
            # No payload can be stored under this name. Row data supplied it.
            raise PayloadNotFoundError(content_hash or "(empty reference)")
        refused = self._refused(content_hash)
        if refused is not None:
            raise refused.error()
        plan = self._run.dependencies
        if plan is None or self._state is None or self._node_id is None:
            return False
        manifest = plan.classify(self._state[1], node_id=self._node_id)
        return any(entry.node_id == self._node_id and entry.sha256 == content_hash for entry in manifest.entries)

    def store(self, content: bytes) -> str:
        return self._run.store(content)

    def retrieve(self, content_hash: str) -> bytes:
        with self._row_error(content_hash):
            declared = self._check(content_hash)
            data = self._run.read_registered(content_hash, declared=declared)
            if data is None:
                raise RuntimeError("An unbounded read returned no bytes")
            return data

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        with self._row_error(content_hash):
            declared = self._check(content_hash)
            return self._run.read_registered(content_hash, declared=declared, max_bytes=max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            with self._row_error(content_hash):
                declared = self._check(content_hash)
                self._run.read_registered(content_hash, declared=declared, collect=False)
        except PayloadNotFoundError:
            return False
        return True


def plugin_payload_port(store: PayloadStore) -> PayloadStore:
    """Give plugins the port over a RUN store. An audit-only store uses its own port."""
    return PluginPayloadStore(store) if isinstance(store, RunPayloadStore) else store
