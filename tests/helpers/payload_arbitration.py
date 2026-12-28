from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import Connection

from elspeth.contracts import payload_policy
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.contracts.payload_policy import ArbitrationLimits
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.binding import recheck_payload_binding
from elspeth.core.payload_ledger.provisioning import provision_payload_root


@pytest.fixture(name="binding")
def supplied_binding(ledger_db: LandscapeDB, tmp_path: Path) -> PayloadBinding:
    return provision_payload_root(ledger_db, tmp_path / "payload")


def limits() -> ArbitrationLimits:
    return ArbitrationLimits(lock_timeout_ms=80, statement_timeout_ms=2000, idle_timeout_ms=3000, confirmation_timeout_ms=1000)


@contextmanager
def one_clock(now: float, *modules: ModuleType) -> Iterator[MagicMock]:
    """The test's own time for the arbitration, the deadlines and ``modules``.

    A deadline measures the work of its operation itself. With a second clock
    a test would judge how fast the machine is, and not the budget.
    """
    clock = MagicMock(spec=monotonic, return_value=now)
    with ExitStack() as patches:
        for module in (arbitration, payload_policy, *modules):
            patches.enter_context(patch.object(module, "monotonic", clock))
        yield clock


@contextmanager
def writer(db: LandscapeDB, binding: PayloadBinding) -> Iterator[Connection]:
    with arbitration._transaction(db, limits(), monotonic() + 10) as conn:
        recheck_payload_binding(conn, binding)
        yield conn
