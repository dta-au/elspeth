"""Real paired roots and physical names, including test-created file damage."""

import hashlib
import os
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from time import time
from uuid import uuid4

import pytest

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.contracts.payload_policy import ReopenPolicy, RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_arbitration import limits

DATA = b"known payload bytes"
X = hashlib.sha256(b"first payload").hexdigest()
Y = hashlib.sha256(b"second payload").hexdigest()
KEY = hashlib.sha256(DATA).hexdigest()
LOCAL = ReopenPolicy(shared=False, max_reopens=2, retry_seconds=0, budget_seconds=1)
SHARED = replace(LOCAL, shared=True)
_DATA = b"fresh independent payload"
_KEY = hashlib.sha256(_DATA).hexdigest()


@pytest.fixture(name="ledger_db")
def sqlite_ledger(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


def ledger_store(db: LandscapeDB, root: Path, *, run_id: str = "owner", policy: RunPayloadPolicy | None = None) -> LedgerStore:
    policy = policy or RunPayloadPolicy(limits=limits(), reopen_policy=LOCAL)
    store = active_run_payload(db, root, run_id, policy=policy)
    return LedgerStore(db, store.binding, store.authority, policy)


def _file(binding: PayloadBinding, digest: str) -> Path:
    return binding.root / digest[:2] / digest


def _leftover(root: Path, data: bytes, *, age: float = 600.0) -> str:
    """Leave an unregistered file as a writer killed after rename would."""
    key = hashlib.sha256(data).hexdigest()
    path = root / key[:2] / key
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    old = time() - age
    os.utime(path, (old, old))
    return key


@dataclass(frozen=True)
class _Root:
    db: LandscapeDB
    binding: PayloadBinding

    @property
    def path(self) -> Path:
        return _file(self.binding, KEY)

    def plant(self, content: bytes = DATA) -> None:
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        self.path.write_bytes(content)

    def temporary(self, content: bytes = DATA) -> Path:
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        temp = self.path.with_name(f".{KEY}.{uuid4().hex}.tmp")
        temp.write_bytes(content)
        return temp

    def verify(self, *, policy: ReopenPolicy = LOCAL) -> None:
        assert files.read(self.binding, KEY, policy=policy) == DATA


@pytest.fixture(name="root")
def payload_root(tmp_path: Path) -> Iterator[_Root]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield _Root(db, ledger_store(db, tmp_path / "payloads").binding)
