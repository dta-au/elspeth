"""Run the real command line in a process of its own, with an optional fault at the removal of one payload file.

Used by the tests of a pipeline run that meets a removal in progress. The
environment names the fault:

RECONCILE_AGE_HOURS  move the clocks that reconcile-payloads reads forward
RECONCILE_KEY        the path whose unlink is the fault point
RECONCILE_FLAG       written when the fault point is reached
RECONCILE_MODE       hold: wait until RECONCILE_RELEASE exists, then unlink. kill: end the process before the unlink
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

    key, mode = os.environ.get("RECONCILE_KEY"), os.environ.get("RECONCILE_MODE")
    if key and mode:
        real_unlink = os.unlink
        fired: list[int] = []

        def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
            if str(path) == key and not fired:
                fired.append(1)
                Path(os.environ["RECONCILE_FLAG"]).write_text("at-unlink")
                if mode == "kill":
                    os._exit(137)
                limit = time.time() + 180
                while not Path(os.environ["RECONCILE_RELEASE"]).exists() and time.time() < limit:
                    time.sleep(0.05)
            real_unlink(path, *args, **kwargs)

        os.unlink = unlink

    from elspeth.cli import app

    sys.argv = ["elspeth", *sys.argv[1:]]
    app()


if __name__ == "__main__":
    main()
