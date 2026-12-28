"""Web retries distinguish Sessions visibility, registration and actual byte supply."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, event

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.bind_budget import BIND_BUDGET_PER_STATEMENT
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import PayloadUse, membership_uses, registered_on, web_eligible
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload

_SHARED = sha256(b"SESSION-FILE").hexdigest()
_UNKNOWN = sha256(b"unknown").hexdigest()
_POLICY = RunPayloadPolicy(read_user_id="reader", read_auth_provider_type="local")
type Hit = tuple[str, str, str, str]


@pytest.fixture
def supplier(ledger_db: LandscapeDB, tmp_path: Path) -> RunPayloadStore:
    return active_run_payload(ledger_db, tmp_path / "payload", "source", policy=_POLICY)


def _lookup_pages(conn: Connection) -> list[tuple[str, ...]]:
    pages: list[tuple[str, ...]] = []

    def observe(_conn: Connection, _cursor: Any, statement: str, parameters: tuple[str, ...], *_: Any) -> None:
        if "run_attributions" in statement:
            pages.append(tuple(value for value in parameters if len(value) == 64))

    event.listen(conn, "before_cursor_execute", observe)
    return pages


def test_borrowed_digest_needs_current_visibility_and_registration(supplier: RunPayloadStore) -> None:
    ns = supplier.binding.namespace
    ready = replace(_POLICY, read_content_hashes=frozenset({_SHARED, _UNKNOWN}))
    cache: set[Hit] = set()
    borrowed = membership_uses(namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(_SHARED,), web_run=True)
    assert borrowed == (PayloadUse(ns, "RUN", supplier.run_id, "CONTENT", "", _SHARED),)
    supplier._ledger.register(borrowed)
    with supplier.db.read_only_connection() as conn:
        registered = registered_on(conn, ns, (_SHARED, _UNKNOWN))
        pages = _lookup_pages(conn)
        assert web_eligible(conn, ns, ready, registered, cache) == {_SHARED}
        assert not cache and not pages


def test_retry_without_the_only_sessions_entitlement_treats_foreign_like_unknown(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    owner = active_run_payload(ledger_db, tmp_path / "payload", "source", policy=replace(_POLICY, read_user_id="owner"))
    assert owner.store(b"SESSION-FILE") == _SHARED
    ns = owner.binding.namespace
    cache: set[Hit] = set()
    ready = replace(_POLICY, read_content_hashes=frozenset({_SHARED}))
    with ledger_db.read_only_connection() as conn:
        registered = registered_on(conn, ns, (_SHARED, _UNKNOWN))
        pages = _lookup_pages(conn)
        assert web_eligible(conn, ns, ready, registered, cache) == {_SHARED}
        assert not pages
        assert not web_eligible(conn, ns, _POLICY, registered, cache)
        assert pages == [(_SHARED,)]
        assert not cache


@pytest.mark.parametrize("payload", [b"current run content", b"current run journal content"])
def test_equal_bytes_survive_dedup_and_later_adoption_on_a_fresh_worker(payload: bytes, supplier: RunPayloadStore) -> None:
    digest = sha256(payload).hexdigest()
    ns = supplier.binding.namespace
    supplied = supplier.verify((digest,), content={digest: payload})
    assert supplied == (PayloadUse(ns, "RUN", supplier.run_id, "SUPPLIED", "", digest),)
    adopted = membership_uses(namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(digest,), web_run=True)
    combined = membership_uses(
        namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(digest,), supplied=(digest, digest), web_run=True
    )
    assert len(combined) == 2 and set(combined) == set(supplied + adopted)
    supplier._ledger.register(combined)
    supplier._ledger.register(adopted)
    with supplier.db.read_only_connection() as conn:
        registered = registered_on(conn, ns, (digest,))
        assert web_eligible(conn, ns, _POLICY, registered, set()) == {digest}


def test_supply_without_registration_and_registration_without_supply_are_insufficient(supplier: RunPayloadStore) -> None:
    ns = supplier.binding.namespace
    supply_only = membership_uses(namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(), supplied=(_SHARED,), web_run=True)
    assert supply_only == (PayloadUse(ns, "RUN", supplier.run_id, "SUPPLIED", "", _SHARED),)
    supplier._ledger.register(supply_only)
    inherited = membership_uses(namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(_UNKNOWN,), web_run=True)
    supplier._ledger.register(inherited)
    with supplier.db.read_only_connection() as conn:
        registered = registered_on(conn, ns, (_SHARED, _UNKNOWN))
        assert registered == {_UNKNOWN}
        pages = _lookup_pages(conn)
        assert not web_eligible(conn, ns, _POLICY, registered, {(ns, "reader", "local", _SHARED)})
        assert pages == [(_UNKNOWN,)]


def test_five_rows_use_one_lookup_and_only_unresolved_hashes_are_paged(supplier: RunPayloadStore) -> None:
    ns = supplier.binding.namespace
    cache: set[Hit] = set()
    ready = "e" * 64
    assert supplier.store(b"SESSION-FILE") == _SHARED
    pending = [f"{index:064x}" for index in range(BIND_BUDGET_PER_STATEMENT + 1)]
    requested = [*reversed(pending), _SHARED, ready, pending[0]]
    facts = membership_uses(
        namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=requested, supplied=(*pending, _SHARED), web_run=True
    )
    supplier._ledger.register(facts)
    policy = replace(_POLICY, read_content_hashes=frozenset({ready}))
    with supplier.db.read_only_connection() as conn:
        registered = registered_on(conn, ns, requested)
        assert registered == set(requested)
        pages = _lookup_pages(conn)
        for _ in range(5):
            assert web_eligible(conn, ns, _POLICY, {_SHARED}, cache) == {_SHARED}
        assert pages == [(_SHARED,)]
        assert cache == {(ns, "reader", "local", _SHARED)}
        assert web_eligible(conn, ns, policy, registered, cache) == registered
        assert pages[1:] == [tuple(pending[:-1]), (pending[-1],)]

    # A current input is verified locally before the attribution lookup for borrowed bytes.
    supplied = b"new supply"
    verified = sha256(supplied).hexdigest()
    supplier._ledger.register(membership_uses(namespace=ns, owner_kind="RUN", owner_id=supplier.run_id, content=(verified,)))
    lookups = []

    def observe(_conn: Connection, _cursor: Any, statement: str, parameters: tuple[str, ...], *_: Any) -> None:
        if "run_attributions" in statement and "payload_uses" in statement:
            lookups.append(tuple(value for value in parameters if len(value) == 64))

    event.listen(supplier.db.engine, "before_cursor_execute", observe)
    try:
        assert supplier.verify((_SHARED, verified), content={verified: supplied}) == (
            PayloadUse(ns, "RUN", supplier.run_id, "SUPPLIED", "", verified),
        )
    finally:
        event.remove(supplier.db.engine, "before_cursor_execute", observe)
    assert lookups == [(_SHARED,)]


def test_cold_lookup_and_positive_hits_require_the_same_attribution(supplier: RunPayloadStore, tmp_path: Path) -> None:
    ns = supplier.binding.namespace
    assert supplier.store(b"SESSION-FILE") == _SHARED
    changed = replace(_POLICY, read_auth_provider_type="oidc")
    other = active_run_payload(supplier.db, tmp_path / "payload", "other", policy=replace(changed, read_user_id="other"))
    assert other.store(b"SESSION-FILE") == _SHARED
    borrower = active_run_payload(supplier.db, tmp_path / "payload", "borrower", policy=changed)
    borrower._ledger.register(membership_uses(namespace=ns, owner_kind="RUN", owner_id="borrower", content=(_SHARED,), web_run=True))
    operator = membership_uses(namespace=ns, owner_kind="RUN", owner_id="operator", content=(_SHARED,), supplied=(_SHARED,), web_run=False)
    assert operator == (PayloadUse(ns, "RUN", "operator", "CONTENT", "", _SHARED),)
    cache: set[Hit] = set()
    with supplier.db.read_only_connection() as conn:
        assert web_eligible(conn, ns, _POLICY, {_SHARED}, cache) == {_SHARED}
        for namespace, policy in ((ns, changed), ("other", _POLICY), (ns, replace(_POLICY, read_user_id="other"))):
            assert not web_eligible(conn, namespace, policy, {_SHARED}, cache)
        assert cache == {(ns, "reader", "local", _SHARED)}


def test_grant_snapshot_and_attachment_can_have_equal_bytes() -> None:
    assert membership_uses(
        namespace="review", owner_kind="GRANT", owner_id="issue", content=(_SHARED, _SHARED), snapshot=_SHARED, supplied=(), web_run=False
    ) == (
        PayloadUse("review", "GRANT", "issue", "CONTENT", "", _SHARED),
        PayloadUse("review", "GRANT", "issue", "SNAPSHOT", "", _SHARED),
    )
    with pytest.raises(AuditIntegrityError, match="Web supply"):
        membership_uses(
            namespace="review", owner_kind="IMPORT", owner_id="copy", content=(), snapshot=None, supplied=(_SHARED,), web_run=True
        )
