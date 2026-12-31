"""Preserve leader refusal attribution when payload work precedes the owner write."""

from collections.abc import Iterator
from contextlib import contextmanager

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.core.landscape._helpers import now
from elspeth.core.landscape.database import Tier1Engine
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository


@contextmanager
def leader_payload_preparation(engine: Tier1Engine, *, coordination_token: CoordinationToken, verb: str) -> Iterator[None]:
    """Attribute an acquisition fence miss to its enclosing leader operation.

    Acquisition has rolled back before we write the forensic event. Keep
    the business transaction outside this scope, since it reports its own
    refusal after rollback.
    """
    try:
        yield
    except RunLeadershipLostError as lost:
        if (
            lost.verb != "payload_acquisition"
            or lost.run_id != coordination_token.run_id
            or lost.worker_id != coordination_token.worker_id
            or lost.leader_epoch != coordination_token.leader_epoch
        ):
            raise
        RunCoordinationRepository(engine).record_fence_refusal(
            run_id=lost.run_id, worker_id=lost.worker_id, leader_epoch=lost.leader_epoch, verb=verb, now=now()
        )
        raise RunLeadershipLostError(run_id=lost.run_id, worker_id=lost.worker_id, leader_epoch=lost.leader_epoch, verb=verb) from lost
