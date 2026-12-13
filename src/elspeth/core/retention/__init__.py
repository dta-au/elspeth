"""Retention management for PayloadStore content.

Payload purge is not available in this release: the package exports only the
refusal (``elspeth.core.retention.availability``). The purge manager stays in
``elspeth.core.retention.purge`` and refuses before it deletes anything.
"""

from elspeth.core.retention.availability import PURGE_UNAVAILABLE_MESSAGE, PurgeUnavailableError, refuse_payload_purge

__all__ = ["PURGE_UNAVAILABLE_MESSAGE", "PurgeUnavailableError", "refuse_payload_purge"]
