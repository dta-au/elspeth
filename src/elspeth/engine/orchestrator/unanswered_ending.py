"""The ending of a leader whose audit database gave no answer.

A run ends as failed when anything goes wrong. One caller may ask for a
different ending for one kind of error: when the audit database did not
answer, the leader records nothing, gives up its seat and leaves the run
RUNNING, and the caller provides a successor that continues it.

That ending is taken only when all four hold:

- the caller asked for it (``StoreUnansweredPolicy.LEAVE``);
- the error is the database not answering or refusing a write, as
  ``core.landscape.unanswered`` names it;
- the heartbeat thread holds no other fatal error. What it found is raised
  after the ending is decided, so it is asked for here;
- every source of the run was read to its end. A resume never opens a
  source again, so a run that is still reading cannot be continued and is
  recorded as failed, as before.

The lifecycle states come from this process's own knowledge of the run. The
database that would hold them is the one that did not answer.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from elspeth.contracts.coordination import StoreUnansweredPolicy
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.core.landscape.unanswered import store_deferral_reason

logger = logging.getLogger(__name__)


def leaves_run_for_successor[SourceKey](
    policy: StoreUnansweredPolicy,
    error: BaseException,
    lifecycle_by_source: Mapping[SourceKey, str],
    *,
    run_id: str,
    heartbeat_failure: BaseException | None,
) -> bool:
    """Decide the ending for ``error``, and say so once when the run is left.

    True means: stamp nothing, vacate the seat, re-raise. False means the
    ending that every other error has.
    """
    if policy is not StoreUnansweredPolicy.LEAVE:
        return False
    if not lifecycle_by_source or incomplete_sources(lifecycle_by_source):
        return False
    reason = store_deferral_reason(error)
    if reason is None:
        return False
    if heartbeat_failure is not None and store_deferral_reason(heartbeat_failure) is None:
        return False
    if reason == "write_refused":
        # The worker reports this hold once per run, across successive leaders.
        return True
    # The audit database is the thing that failed, so it cannot hold this. A
    # pool that had no free connection does not say whose it was, and a payload
    # step also waits for the payload folder, so the text names neither.
    logger.warning(
        "Storage gave no answer (%s) to run %r; the run is left RUNNING for a successor and nothing is recorded as failed",
        reason,
        run_id,
    )
    return True
