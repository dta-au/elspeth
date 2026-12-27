"""Web retries distinguish Sessions visibility, registration and actual byte supply."""

from collections.abc import Iterable, Sequence
from dataclasses import replace
from hashlib import sha256

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.bind_budget import BIND_BUDGET_PER_STATEMENT
from elspeth.core.payload_ledger.uses import PayloadUse, membership_uses, web_eligible

_SHARED = sha256(b"SESSION-FILE").hexdigest()
_UNKNOWN = sha256(b"unknown").hexdigest()
_POLICY = RunPayloadPolicy(read_user_id="reader", read_auth_provider_type="local")
_SUPPLY = PayloadUse("ns", "RUN", "source", "SUPPLIED", "", _SHARED)
type Hit = tuple[str, str, str, str]
type Joined = tuple[PayloadUse, str, str, str]


def _no_query(namespace: str, user: str, provider: str, page: Sequence[str]) -> Iterable[Joined]:
    pytest.fail(f"Unexpected lookup of {len(page)} files")


def test_borrowed_digest_needs_current_visibility_and_registration() -> None:
    ready = replace(_POLICY, read_content_hashes=frozenset({_SHARED, _UNKNOWN}))
    cache: set[Hit] = set()
    assert web_eligible(
        namespace="ns",
        policy=ready,
        requested=(_SHARED, _UNKNOWN),
        registered={_SHARED},
        verified_supply=set(),
        positive_hits=cache,
        lookup=_no_query,
    ) == {_SHARED}
    assert not cache
    borrowed = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="reader-run", content=(_SHARED,), supplied=(), web_run=True, snapshot=None
    )
    assert borrowed == (PayloadUse("ns", "RUN", "reader-run", "CONTENT", "", _SHARED),)


def test_retry_without_the_only_sessions_entitlement_treats_foreign_like_unknown() -> None:
    def foreign(namespace: str, user: str, provider: str, page: Sequence[str]) -> Iterable[Joined]:
        assert tuple(page) == (_SHARED,)
        return ((_SUPPLY, "source", "owner", provider),)

    cache: set[Hit] = set()
    ready = replace(_POLICY, read_content_hashes=frozenset({_SHARED}))
    assert web_eligible(
        namespace="ns",
        policy=ready,
        requested=(_SHARED,),
        registered={_SHARED},
        verified_supply=set(),
        positive_hits=cache,
        lookup=_no_query,
    ) == {_SHARED}
    assert not web_eligible(
        namespace="ns",
        policy=_POLICY,
        requested=(_SHARED, _UNKNOWN),
        registered={_SHARED},
        verified_supply=set(),
        positive_hits=cache,
        lookup=foreign,
    )
    assert not cache


@pytest.mark.parametrize("payload", [b"current run content", b"current run journal content"])
def test_equal_bytes_survive_dedup_and_later_adoption_on_a_fresh_worker(payload: bytes) -> None:
    digest = sha256(payload).hexdigest()
    assert web_eligible(
        namespace="ns",
        policy=_POLICY,
        requested=(digest,),
        registered=set(),
        verified_supply={digest},
        positive_hits=set(),
        lookup=_no_query,
    ) == {digest}
    supplied = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="source", content=(digest,), snapshot=None, supplied=(digest, digest), web_run=True
    )
    adopted = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="source", content=(digest,), snapshot=None, supplied=(), web_run=True
    )
    assert set(supplied) | set(adopted) == {
        PayloadUse("ns", "RUN", "source", "CONTENT", "", digest),
        PayloadUse("ns", "RUN", "source", "SUPPLIED", "", digest),
    }
    assert len(supplied) == 2

    def cold(namespace: str, user: str, provider: str, page: Sequence[str]) -> Iterable[Joined]:
        return ((use, "source", "reader", "local") for use in (*supplied, *adopted))

    assert web_eligible(
        namespace="ns", policy=_POLICY, requested=(digest,), registered={digest}, verified_supply=set(), positive_hits=set(), lookup=cold
    ) == {digest}


def test_supply_without_registration_and_registration_without_supply_are_insufficient() -> None:
    supply_only = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="source", content=(), snapshot=None, supplied=(_SHARED,), web_run=True
    )
    assert supply_only == (_SUPPLY,)
    assert not web_eligible(
        namespace="ns",
        policy=_POLICY,
        requested=(_SHARED,),
        registered=set(),
        verified_supply=set(),
        positive_hits={("ns", "reader", "local", _SHARED)},
        lookup=_no_query,
    )
    inherited = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="replay", content=(_SHARED,), snapshot=None, supplied=(), web_run=True
    )
    assert not web_eligible(
        namespace="ns",
        policy=_POLICY,
        requested=(_SHARED,),
        registered={_SHARED},
        verified_supply=set(),
        positive_hits=set(),
        lookup=lambda *_: [(inherited[0], "replay", "reader", "local")],
    )


def test_five_rows_use_one_lookup_and_only_unresolved_hashes_are_paged() -> None:
    pages: list[tuple[str, ...]] = []
    cache: set[Hit] = set()

    def lookup(namespace: str, user: str, provider: str, page: Sequence[str]) -> Iterable[Joined]:
        assert (namespace, user, provider) == ("ns", "reader", "local")
        pages.append(tuple(page))
        return [(_SUPPLY._replace(digest=digest), "source", user, provider) for digest in page]

    for _ in range(5):
        assert web_eligible(
            namespace="ns",
            policy=_POLICY,
            requested=(_SHARED,),
            registered={_SHARED},
            verified_supply=set(),
            positive_hits=cache,
            lookup=lookup,
        ) == {_SHARED}
    assert pages == [(_SHARED,)]
    ready, verified = "e" * 64, "f" * 64
    pending = [f"{index:064x}" for index in range(BIND_BUDGET_PER_STATEMENT + 1)]
    requested = [*reversed(pending), _SHARED, ready, verified, pending[0]]
    policy = replace(_POLICY, read_content_hashes=frozenset({ready}))
    assert web_eligible(
        namespace="ns",
        policy=policy,
        requested=requested,
        registered=set(requested),
        verified_supply={verified},
        positive_hits=cache,
        lookup=lookup,
    ) == set(requested)
    assert pages[1:] == [tuple(pending[:-1]), (pending[-1],)]


def test_cold_lookup_and_positive_hits_require_the_same_attribution() -> None:
    cache: set[Hit] = {("ns", "reader", "local", _SHARED)}
    changed = replace(_POLICY, read_auth_provider_type="external")
    operator = membership_uses(
        namespace="ns", owner_kind="RUN", owner_id="operator", content=(_SHARED,), supplied=(_SHARED,), snapshot=None, web_run=False
    )
    assert operator == (PayloadUse("ns", "RUN", "operator", "CONTENT", "", _SHARED),)

    def misses(namespace: str, user: str, provider: str, page: Sequence[str]) -> Iterable[Joined]:
        assert tuple(page) == (_SHARED,)
        return [
            (_SUPPLY, "source", "reader", "local"),
            (_SUPPLY, "source", "other", provider),
            (_SUPPLY, "different-run", user, provider),
            (_SUPPLY._replace(namespace="other"), "source", user, provider),
            (_SUPPLY._replace(owner_kind="IMPORT"), "source", user, provider),
            (_SUPPLY._replace(purpose="CONTENT"), "source", user, provider),
            (operator[0], "operator", user, provider),
        ]

    assert not web_eligible(
        namespace="ns",
        policy=changed,
        requested=(_SHARED,),
        registered={_SHARED},
        verified_supply=set(),
        positive_hits=cache,
        lookup=misses,
    )
    assert cache == {("ns", "reader", "local", _SHARED)}
    for namespace, policy in (("other", _POLICY), ("ns", replace(_POLICY, read_user_id="other"))):
        assert not web_eligible(
            namespace=namespace,
            policy=policy,
            requested=(_SHARED,),
            registered={_SHARED},
            verified_supply=set(),
            positive_hits=cache,
            lookup=lambda *_: (),
        )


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
