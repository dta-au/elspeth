"""Pause a run during file adoption or interrupt a specified row before staging."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import Connection, Engine, Insert, event

from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.runtime import RunPayloadStore


def main() -> None:
    from elspeth.cli import app

    interrupt = os.environ.get("RECONCILE_INTERRUPT")
    before = os.environ.get("RECONCILE_BEFORE_VERIFY")
    installed = os.environ.get("RECONCILE_INSTALLED")
    verified = os.environ.get("RECONCILE_VERIFIED")
    committing = os.environ.get("RECONCILE_COMMIT")
    paused = False
    real_verify, real_install = RunPayloadStore.verify, files.install

    def pause(name: str) -> None:
        nonlocal paused
        if paused:
            return
        paused = True
        Path(os.environ["RECONCILE_FLAG"]).write_text(name)
        limit = time.monotonic() + 180
        while not Path(os.environ["RECONCILE_RELEASE"]).exists():
            if time.monotonic() >= limit:
                raise TimeoutError(name)
            time.sleep(0.05)

    def verify(store: RunPayloadStore, keys: Any, **kwargs: Any) -> Any:
        if interrupt and interrupt in keys:
            raise PayloadLedgerError("Interrupted before payload staging")
        if before and before in keys:
            pause("before_verify")
        result = real_verify(store, keys, **kwargs)
        if verified and verified in keys:
            pause("verified")
        return result

    def install(binding: Any, key: str, content: bytes, **kwargs: Any) -> None:
        real_install(binding, key, content, **kwargs)
        if installed == key:
            pause("installed")

    def writing(conn: Connection, statement: object, many: Any, params: Any, result: Any) -> None:
        if (
            isinstance(statement, Insert)
            and statement.table is payload_uses_table
            and any(row["digest"] == committing and row["owner_kind"] == "RUN" and row["purpose"] == "CONTENT" for row in many or [params])
        ):
            event.listen(conn, "commit", lambda _: pause("commit"), once=True)

    sys.argv = ["elspeth", *sys.argv[1:]]
    if committing:
        event.listen(Engine, "after_execute", writing)
    try:
        with patch.object(RunPayloadStore, "verify", verify), patch.object(files, "install", install):
            app()
    finally:
        if committing:
            event.remove(Engine, "after_execute", writing)


if __name__ == "__main__":
    main()
