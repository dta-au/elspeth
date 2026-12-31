"""Landscape-specific recorder error taxonomy.

Separate durable audit-write failures from ordinary programmer bugs so
callers can add context without masking unrelated exceptions.
"""

from __future__ import annotations

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.tier_registry import tier_1_error


@tier_1_error(
    reason="ADR-010: narrow recorder failure marker for durable audit write/materialization faults",
    caller_module=__name__,
)
class LandscapeRecordError(AuditIntegrityError):
    """Recorder failed to durably write or materialize audit evidence.

    This remains a Tier-1 audit failure via ``AuditIntegrityError`` but
    gives higher layers a narrow marker they can catch without also
    swallowing arbitrary ``ValueError``/``RuntimeError`` bugs.
    """


class SinkEffectLeaseLiveError(LandscapeRecordError):
    """A sink-effect lease verb refused because another worker's lease is live at Landscape database time.

    Raised by ``claim_preparation`` (a live foreign preparation claim) and
    ``takeover_expired`` (a lease that has not expired). The repository is
    the only clock authority for that decision (ADR-047); a caller that wants
    to wait rather than fail catches this type instead of re-deciding
    liveness from its own process clock.
    """


class SinkEffectPredecessorOpenError(LandscapeRecordError):
    """What a sink effect builds on is not known yet, because an earlier effect of its output is not finalized."""


@tier_1_error(
    reason="ADR-010: narrow recorder failure marker for update targets missing their required audit row",
    caller_module=__name__,
)
class LandscapeRecordNotFoundError(LandscapeRecordError):
    """Recorder update found no target audit row to mutate."""


@tier_1_error(
    reason="ADR-010: terminal audit row persisted, but post-commit materialization failed",
    caller_module=__name__,
)
class LandscapePostCommitError(LandscapeRecordError):
    """Recorder durably wrote audit evidence but failed after the write.

    Use this when the database update succeeded and the recorder later failed
    while materializing or validating the just-written Tier-1 row. Callers can
    use this to avoid double-writing a fallback terminal state on top of an
    already-persisted terminal transition.
    """
