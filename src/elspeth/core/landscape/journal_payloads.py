"""Frozen, statement-local evidence for inlining call payloads in the JSONL journal."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

import structlog

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError

if TYPE_CHECKING:
    from elspeth.contracts.payload_admission import SealedAttempt
    from elspeth.core.payload_ledger.store import LedgerStore
    from elspeth.core.payload_store import FilesystemPayloadStore

logger = structlog.get_logger(__name__)

JOURNAL_CALLS = "elspeth_journal_calls"


@dataclass(frozen=True, slots=True)
class JournalHold:
    """A caller's sealed attempt, rechecked when reading its existing refs."""

    store: LedgerStore
    sealed: SealedAttempt

    def __post_init__(self) -> None:
        from elspeth.contracts.payload_admission import SealedAttempt
        from elspeth.core.payload_ledger.store import LedgerStore

        if not isinstance(self.store, LedgerStore) or not isinstance(self.sealed, SealedAttempt):
            raise TypeError("Expected a ledger store and a sealed attempt")


@dataclass(frozen=True, slots=True)
class _Failure:
    """Reconstruct a surviving error without retaining exception tracebacks."""

    kind: Literal["integrity", "missing", "io", "decode"]
    detail: str
    decode_args: tuple[str, bytes, int, int, str] | None = None


@dataclass(frozen=True, slots=True)
class PreparedField:
    ref: str
    value: str | _Failure

    def resolve(self, *, strict: bool) -> tuple[str | None, str | None]:
        if isinstance(self.value, str):
            return self.value, None
        failure = self.value
        if failure.kind == "integrity":
            raise AuditIntegrityError(
                f"Payload integrity check failed for ref={self.ref!r}: {failure.detail}. "
                "This indicates data corruption or tampering in the payload store."
            )
        if failure.decode_args is not None:
            logger.error("journal_payload_decode_failed", error=failure.detail, ref=self.ref)
            if strict:
                raise UnicodeDecodeError(*failure.decode_args)
            return None, f"payload_decode_failed: {failure.detail}"
        logger.error("journal_payload_read_failed", error=failure.detail, ref=self.ref)
        if strict:
            if failure.kind == "missing":
                raise PayloadNotFoundError(self.ref)
            raise OSError(failure.detail)
        return None, f"payload_read_failed: {failure.detail}"


@dataclass(frozen=True, slots=True)
class PreparedJournalCall:
    """Prepared fields from exactly one configured journal, before ID remapping."""

    owner: object
    request: PreparedField | None
    response: PreparedField | None

    def bind(self, call_id: str, *others: tuple[str, PreparedJournalCall]) -> dict[str, tuple[JournalBinding, ...]]:
        """Use only as execute's statement-local options, in actual row order."""
        return {JOURNAL_CALLS: (JournalBinding(call_id, self), *(JournalBinding(key, value) for key, value in others))}


@dataclass(frozen=True, slots=True)
class JournalBinding:
    call_id: str
    prepared: PreparedJournalCall

    def __post_init__(self) -> None:
        if type(self.call_id) is not str or not self.call_id or not isinstance(self.prepared, PreparedJournalCall):
            raise AuditIntegrityError("Expected a final call ID and its prepared journal fields")


def prepare_field(
    reader: FilesystemPayloadStore, ref: str | None, *, supplied: bytes | None, hold: JournalHold | None, max_bytes: int
) -> PreparedField | None:
    """Read from the configured destination or consume its verified same-root bytes."""
    if ref is None:
        return None
    from elspeth.core.payload_ledger.files import PayloadUnavailableError

    try:
        if supplied is not None:
            if type(supplied) is not bytes or sha256(supplied).hexdigest() != ref:
                raise IntegrityError("Supplied call bytes differ from their declared reference")
            content = supplied if len(supplied) <= max_bytes else None
        elif hold is not None:
            content = hold.store.read_held(hold.sealed, ref, max_bytes=max_bytes)
        else:
            content = reader.retrieve_bounded(ref, max_bytes=max_bytes)
        if content is None:
            raise OSError(f"Journal payload exceeds the {max_bytes} byte preparation limit")
        return PreparedField(ref, content.decode("utf-8"))
    except IntegrityError as exc:
        return PreparedField(ref, _Failure("integrity", str(exc)))
    except PayloadNotFoundError as exc:
        return PreparedField(ref, _Failure("missing", str(exc)))
    except OSError as exc:
        return PreparedField(ref, _Failure("io", str(exc)))
    except PayloadUnavailableError as exc:
        if exc.observation is None:
            raise
        return PreparedField(ref, _Failure("io", str(exc)))
    except UnicodeDecodeError as exc:
        return PreparedField(ref, _Failure("decode", str(exc), (exc.encoding, exc.object, exc.start, exc.end, exc.reason)))
