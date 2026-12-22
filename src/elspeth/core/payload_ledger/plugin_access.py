"""The payload port that plugins receive for a live run.

A plugin reads digests that arrive in row data. This worker may have no
receipt for such a digest, because a queued row was published by its claimed
item's writer, by a follower, or by the process that ran before a resume. The
engine's own evidence reads must name the publication that they rely on, so
the RUN store refuses an unheld digest. A plugin cannot name one. This port
acquires a verified hold first, and reports an unregistered digest as the
documented miss.
"""

from __future__ import annotations

from elspeth.contracts.hashing import is_lower_sha256_hex
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.core.payload_ledger.runtime import RunPayloadStore


class PluginPayloadStore:
    """Read any registered payload under this RUN's own hold, and store new ones."""

    __slots__ = ("_run",)

    def __init__(self, run: RunPayloadStore) -> None:
        if not isinstance(run, RunPayloadStore):
            raise TypeError("Expected a RUN payload store")
        self._run = run

    @property
    def run(self) -> RunPayloadStore:
        return self._run

    def _hold(self, content_hash: str) -> None:
        if type(content_hash) is not str:
            raise TypeError("Expected a payload reference as text")
        if not is_lower_sha256_hex(content_hash):
            # No payload can be stored under this name. Row data supplied it.
            raise PayloadNotFoundError(content_hash or "(empty reference)")
        self._run.hold_registered(content_hash)

    def store(self, content: bytes) -> str:
        return self._run.store(content)

    def retrieve(self, content_hash: str) -> bytes:
        self._hold(content_hash)
        return self._run.retrieve(content_hash)

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        self._hold(content_hash)
        return self._run.retrieve_bounded(content_hash, max_bytes=max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            self._hold(content_hash)
        except PayloadNotFoundError:
            return False
        return self._run.exists(content_hash)
