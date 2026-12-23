"""Run the real command line in a process of its own, with an optional fault around the removal of one payload file.

Used by the tests of a pipeline run that meets a removal. The environment
names the fault:

RECONCILE_AGE_HOURS  move the clocks that reconcile-payloads reads forward
RECONCILE_KEY        the path whose unlink is the fault point
RECONCILE_FLAG       written when the fault point is reached
RECONCILE_MODE       hold: wait until RECONCILE_RELEASE exists, then unlink. kill: end the process before the unlink.
                     kill before the request: end it when the file is reserved and nothing has been requested.
                     hold frozen, kill frozen: the same when a purge has frozen its first content and reserved nothing (no key)
RECONCILE_BUDGET     the seconds of one payload operation, for a run that must stop when nobody works on a removal
RECONCILE_STAGED     the digest whose first acquisition by a run waits, once it is staged, until RECONCILE_RELEASE exists
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


def main() -> None:
    hours = float(os.environ.get("RECONCILE_AGE_HOURS", "0"))
    if hours:
        from sqlalchemy import Connection

        from elspeth.core.landscape.database_clock import read_landscape_decision_time
        from elspeth.core.payload_ledger import leftovers

        def database_clock(conn: Connection) -> datetime:
            return read_landscape_decision_time(conn) + timedelta(hours=hours)

        leftovers._wall_clock = lambda: time.time() + hours * 3600
        leftovers._database_clock = database_clock

    budget = os.environ.get("RECONCILE_BUDGET")
    if budget:
        from elspeth.contracts.payload_policy import RunPayloadPolicy

        def deadline(policy: RunPayloadPolicy) -> float:
            return time.monotonic() + float(budget)

        RunPayloadPolicy.deadline = deadline

    def reach_fault_point(name: str) -> None:
        Path(os.environ["RECONCILE_FLAG"]).write_text(name)

    def wait_for_release() -> None:
        limit = time.time() + 180
        while not Path(os.environ["RECONCILE_RELEASE"]).exists() and time.time() < limit:
            time.sleep(0.05)

    held = os.environ.get("RECONCILE_STAGED")
    if held:
        from elspeth.core.payload_ledger import inline

        real_stage = inline.stage
        waited: list[int] = []

        def stage(store: Any, contents: Any, **kwargs: Any) -> Any:
            sealed = real_stage(store, contents, **kwargs)
            if sealed is not None and held in contents and not waited:
                waited.append(1)
                reach_fault_point("staged")
                wait_for_release()
            return sealed

        inline.stage = stage

    key, mode = os.environ.get("RECONCILE_KEY"), os.environ.get("RECONCILE_MODE")
    if mode in ("hold frozen", "kill frozen"):
        from elspeth.core.payload_ledger import executor

        real_executor = executor._Batch._executor
        reached: list[int] = []

        def first_executor(batch: Any) -> Any:
            if not reached:
                reached.append(1)
                reach_fault_point("frozen")
                if mode == "kill frozen":
                    os._exit(137)
                wait_for_release()
            return real_executor(batch)

        executor._Batch._executor = first_executor
    if key and mode == "kill before the request":
        from elspeth.core.payload_ledger import effects

        real_issue = effects.PayloadIssuer.issue

        def issue(issuer: Any, reservation: Any, **kwargs: Any) -> Any:
            if reservation.member.sha256 == key:
                reach_fault_point("reserved")
                os._exit(137)
            return real_issue(issuer, reservation, **kwargs)

        effects.PayloadIssuer.issue = issue
    elif key and mode:
        real_unlink = os.unlink
        fired: list[int] = []

        def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            if str(path) == key and not fired:
                fired.append(1)
                reach_fault_point("at-unlink")
                if mode == "kill":
                    os._exit(137)
                wait_for_release()
            real_unlink(path, *args, **kwargs)

        os.unlink = unlink

    from elspeth.cli import app

    sys.argv = ["elspeth", *sys.argv[1:]]
    app()


if __name__ == "__main__":
    main()
