"""Availability of payload purge in this release.

Payload purge is not available in this release. ``elspeth purge`` raises
:class:`PurgeUnavailableError` before it reads settings or opens any store, so
stored payloads are kept and ``payload_store.retention_days`` has no effect.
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
