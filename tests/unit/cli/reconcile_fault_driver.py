"""Pause a run during file adoption or interrupt a specified row before staging."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any


def main() -> None:
    interrupted = os.environ.get("RECONCILE_INTERRUPT")
    if interrupted:
        from elspeth.contracts.payload_identity import PayloadAttemptError
        from elspeth.core.payload_ledger import inline

        original = inline.stage

        def interrupt(store: Any, contents: Any, **kwargs: Any) -> Any:
            if interrupted in contents:
                raise PayloadAttemptError("Interrupted before payload staging")
            return original(store, contents, **kwargs)

        inline.stage = interrupt

    def reach_fault_point(name: str) -> None:
        Path(os.environ["RECONCILE_FLAG"]).write_text(name)

    def wait_for_release(name: str = "RECONCILE_RELEASE") -> None:
        limit = time.time() + 180
        while not Path(os.environ[name]).exists() and time.time() < limit:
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

    looked_up, verified = os.environ.get("RECONCILE_LOOKED_UP"), os.environ.get("RECONCILE_VERIFIED")
    if looked_up or verified:
        from elspeth.core.payload_ledger import inline

        real_look, real_verify = inline._outside, inline._verified
        met: list[int] = []

        def meet() -> None:
            met.append(1)
            reach_fault_point("met")
            wait_for_release()

        def look(store: Any, keys: Any, attempts: Any) -> Any:
            view = real_look(store, keys, attempts)
            if looked_up in keys and not met:
                meet()
            return view

        def verify(root_fd: int, digest: str, **kwargs: Any) -> Any:
            found = real_verify(root_fd, digest, **kwargs)
            if digest == verified and not met:
                meet()
            return found

        inline._outside, inline._verified = look, verify

    from elspeth.cli import app

    sys.argv = ["elspeth", *sys.argv[1:]]
    app()


if __name__ == "__main__":
    main()
