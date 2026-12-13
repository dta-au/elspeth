"""Availability of payload purge in this release.

Payload purge is not available in this release. :func:`refuse_payload_purge`
is the one refusal. It is the first statement of both purge entries: the
``elspeth purge`` command, before it reads settings or opens any store, and
``PurgeManager.purge_payloads``, the only caller of the private body that
deletes from a payload store. Stored payloads are kept and
``payload_store.retention_days`` has no effect.
"""

from __future__ import annotations

PURGE_UNAVAILABLE_MESSAGE = (
    "Payload purge is not available in this release. Stored payloads are kept, "
    "and payload_store.retention_days has no effect. See the upgrade notes for this release."
)


class PurgeUnavailableError(Exception):
    """Payload purge was requested in a release that does not offer it."""

    def __init__(self) -> None:
        super().__init__(PURGE_UNAVAILABLE_MESSAGE)


def refuse_payload_purge() -> None:
    """Refuse payload purge. Raises :class:`PurgeUnavailableError` on every call.

    Annotated ``-> None`` rather than ``NoReturn`` so the statements after the
    refusal (the CLI's handler and ``PurgeManager.purge_payloads``'s call to its
    private body) stay type-checked as reachable code.
    """
    raise PurgeUnavailableError
