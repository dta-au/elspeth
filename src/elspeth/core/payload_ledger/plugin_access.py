"""The payload port that plugins receive for a live run.

A plugin reads digests that arrive in row data. This worker may have no
receipt for such a digest, because a queued row was published by its claimed
item's writer, by a follower, or by the process that ran before a resume. The
engine's own evidence reads must name the publication that they rely on, so
the RUN store refuses an unheld digest. A plugin cannot name one. This port
acquires a verified hold first, and reports an unregistered digest as the
documented miss. A registered file that shared storage has not shown yet is
the failure of the one row that needs it.

A reference that the RUN refused for a row stays refused, for the same reason,
while a step works on that row, even after the bytes appear. A retry or a
resumed run then gives the row the same result as an uninterrupted one.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from elspeth.contracts.errors import PayloadNotYetVisibleError
from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.payload_store import PayloadNotFoundError, PayloadStore
from elspeth.core.payload_ledger.files import PayloadUnavailableError
from elspeth.core.payload_ledger.rejections import RefusedReference, refused_references_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore


class PluginPayloadStore:
    """Read any registered payload under this RUN's own hold, and store new ones."""

    __slots__ = ("_row_ids", "_run")

    def __init__(self, run: RunPayloadStore) -> None:
        if not isinstance(run, RunPayloadStore):
            raise TypeError("Expected a RUN payload store")
        self._run = run
        self._row_ids: tuple[str, ...] = ()

    @property
    def run(self) -> RunPayloadStore:
        return self._run

    @contextmanager
    def reading_rows(self, row_ids: tuple[str, ...]) -> Iterator[None]:
        """Scope reads to the rows of one plugin call. A plugin's own threads share the scope."""
        previous, self._row_ids = self._row_ids, row_ids
        try:
            yield
        finally:
            self._row_ids = previous

    def _refused(self, content_hash: str) -> RefusedReference | None:
        if not self._row_ids:
            return None
        run = self._run
        with run.db.read_only_connection() as conn:
            references = [(row_id, content_hash) for row_id in self._row_ids]
            found = refused_references_on(conn, namespace=run.binding.namespace, holder=run.authority.holder, references=references)
        return next((found[reference] for reference in references if reference in found), None)

    @contextmanager
    def _row_error(self, content_hash: str) -> Iterator[None]:
        """Report a file that storage has not shown yet as the failure of the row that needs it.

        An operational failure carries no observation. It says nothing about
        this one file, so it stops the run as before.
        """
        try:
            yield
        except PayloadUnavailableError as exc:
            if exc.observation is None:
                raise
            raise PayloadNotYetVisibleError(content_hash) from exc

    def _hold(self, content_hash: str) -> None:
        if type(content_hash) is not str:
            raise TypeError("Expected a payload reference as text")
        if not is_lower_sha256_hex(content_hash):
            # No payload can be stored under this name. Row data supplied it.
            raise PayloadNotFoundError(content_hash or "(empty reference)")
        refused = self._refused(content_hash)
        if refused is not None:
            raise refused.error()
        self._run.hold_registered(content_hash)

    def store(self, content: bytes) -> str:
        return self._run.store(content)

    def retrieve(self, content_hash: str) -> bytes:
        with self._row_error(content_hash):
            self._hold(content_hash)
            return self._run.retrieve(content_hash)

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        with self._row_error(content_hash):
            self._hold(content_hash)
            return self._run.retrieve_bounded(content_hash, max_bytes=max_bytes)

    def exists(self, content_hash: str) -> bool:
        with self._row_error(content_hash):
            try:
                self._hold(content_hash)
            except PayloadNotFoundError:
                return False
            return self._run.exists(content_hash)


def plugin_payload_port(store: PayloadStore) -> PayloadStore:
    """Give plugins the port over a RUN store. An audit-only store has no holds to acquire."""
    return PluginPayloadStore(store) if isinstance(store, RunPayloadStore) else store
