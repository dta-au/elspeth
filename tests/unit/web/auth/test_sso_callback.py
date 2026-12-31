"""The callback: from the browser's return to the handoff redirect.

Spec §2 callback, §ID-token validation, §Userinfo, §Handoff, §Failure
categories.

Three layers, tested separately because each has decisions of its own:

* the two Tier-3 parses (token response, userinfo body) are pure and are
  tested with hand-built inputs — that is where a wrong shape is refused;
* ``open_callback``, ``redeem_authorization_code`` and ``fetch_userinfo``
  are each tested against the in-process fake IdP so a refusal is a real
  counterparty behaving badly, not a string failing a parser;
* ``login_callback`` is the ORDER: what runs before what, what is never
  reached after a refusal, and that the login row exists before the handoff.

The injected callables are recorded into one shared sequence so that "the
login row is written before the handoff is issued" is an assertion on
observed order, not on line order in the source.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import json
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from elspeth.contracts.auth import AuthProviderType
from elspeth.web.auth.claims import IdTokenClaims
from elspeth.web.auth.id_token import JWKSTokenValidator
from elspeth.web.auth.models import AuthenticationError, AuthProviderUnavailable, IdentityClaims
from elspeth.web.auth.providers import _mechanics
from elspeth.web.auth.sso import (
    SSO_FAILURE_CATEGORIES,
    CallbackQuery,
    CompletedCallback,
    ConsumedHandoff,
    RedeemedTokens,
    SsoAccessPending,
    SsoClaimCheckFailed,
    SsoClient,
    SsoCookieInvalid,
    SsoCookieMissing,
    SsoIdentityDisabled,
    SsoIdpError,
    SsoIdTokenInvalid,
    SsoStateMismatch,
    SsoTokenExchangeFailed,
    SsoUserinfoInvalid,
    admit,
    authorization_redirect,
    failure_category,
    failure_location,
    fetch_userinfo,
    handoff_cookie_name,
    handoff_location,
    login_callback,
    open_callback,
    parse_token_response,
    parse_userinfo,
    pkce_challenge,
    redeem_authorization_code,
)
from elspeth.web.auth.urls import DiscoveredEndpoints
from tests.helpers.fake_idp import FakeIdP
from tests.unit.web.auth.conftest import saturated_worker_pool

SECRET = "an-operator-transaction-secret-of-adequate-length-0123456789"
REDIRECT = "https://elspeth.example.gov.au/api/auth/sso/callback"
PUBLIC_BASE = "https://elspeth.example.gov.au"
REQUEST_ID = "req-0001"


# ==========================================================================
# Doubles for the injected seams, recording into ONE sequence.
# ==========================================================================


@dataclass(frozen=True)
class _Identity:
    identity_id: str
    username: str
    access_state: str


class _Handoffs:
    def __init__(self, journal: list[tuple[str, Any]], threads: list[tuple[str, int]]) -> None:
        self.journal = journal
        self.threads = threads
        self.issued: list[tuple[str, str, str]] = []

    def issue(self, *, code_hash: str, identity_id: str, request_id: str) -> None:
        self.threads.append(("handoff", threading.get_ident()))
        self.issued.append((code_hash, identity_id, request_id))
        self.journal.append(("handoff", code_hash))

    def consume(self, *, code_hash: str) -> ConsumedHandoff | None:
        raise AssertionError("the callback never consumes")


class _Substrate:
    """The upsert, the audit write and the handoff store, sharing a journal."""

    def __init__(self, *, access_state: str = "active") -> None:
        self.journal: list[tuple[str, Any]] = []
        # Which THREAD each synchronous seam ran on. All three are database
        # work, and ``login_callback`` is async, so the thread that ran them
        # is a property of the callback worth pinning — see
        # ``test_the_injected_sync_seams_never_run_on_the_event_loop``.
        self.threads: list[tuple[str, int]] = []
        self.access_state = access_state
        self.handoffs = _Handoffs(self.journal, self.threads)
        self.upserted: list[IdentityClaims] = []
        self.recorded: list[_Identity] = []

    def upsert(self, claims: IdentityClaims) -> _Identity:
        self.threads.append(("upsert", threading.get_ident()))
        self.upserted.append(claims)
        identity = _Identity(identity_id=f"id-{claims.subject}", username=claims.username, access_state=self.access_state)
        self.journal.append(("upsert", identity))
        return identity

    def record_login(self, identity: Any) -> None:
        self.threads.append(("login", threading.get_ident()))
        self.recorded.append(identity)
        self.journal.append(("login", identity))


class _CountedBodyStream(httpx.AsyncByteStream):
    """A response body handed over in chunks, counting what the reader PULLED.

    "The oversized body was refused" is not the property the size caps exist
    for, and a test that asserts only that passes against the buffered form
    too: ``len(response.content) > cap`` refuses just as loudly, having
    already paid for every byte a hostile or broken IdP chose to send. So
    this double records what it actually yielded, and the assertions are on
    that number — a cap enforced WHILE streaming stops pulling within one
    chunk of the bound, while the buffered form pulls ``total_bytes``.
    """

    def __init__(self, content: bytes, *, chunk_bytes: int) -> None:
        self.content = content
        self.chunk_bytes = chunk_bytes
        self.yielded_bytes = 0

    @property
    def total_bytes(self) -> int:
        return len(self.content)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.content), self.chunk_bytes):
            chunk = self.content[start : start + self.chunk_bytes]
            self.yielded_bytes += len(chunk)
            yield chunk


class _StreamingTransport(httpx.AsyncBaseTransport):
    """Answers every request with one chunked body from a :class:`_CountedBodyStream`.

    ``httpx.MockTransport`` cannot stand in here: it hands back a fully
    materialised body, so nothing distinguishes a reader that streamed from
    one that buffered.
    """

    def __init__(
        self,
        stream: _CountedBodyStream,
        *,
        status_code: int = 200,
        content_type: str = "application/json",
    ) -> None:
        self._stream = stream
        self._status_code = status_code
        self._content_type = content_type
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status_code, headers={"content-type": self._content_type}, stream=self._stream)


def _endpoints(idp: FakeIdP) -> DiscoveredEndpoints:
    return DiscoveredEndpoints(
        authorization_endpoint=idp.authorization_endpoint,
        token_endpoint=idp.token_endpoint,
        jwks_uri=idp.jwks_uri,
        userinfo_endpoint=idp.userinfo_endpoint,
    )


def _client(idp: FakeIdP, *, provider: AuthProviderType = "oidc", userinfo: bool = False) -> SsoClient:
    return SsoClient(
        provider=provider,
        client_id=idp.client_id,
        client_secret=idp.client_secret,
        redirect_uri=REDIRECT,
        transaction_secret=SECRET,
        public_base_url=PUBLIC_BASE,
        endpoints=_endpoints(idp),
        userinfo=userinfo,
    )


def _validator(idp: FakeIdP) -> JWKSTokenValidator:
    return JWKSTokenValidator(
        issuer=idp.issuer, audience=idp.client_id, algorithms=("RS256",), jwks_uri=idp.jwks_uri, transport=idp.transport()
    )


@dataclass(frozen=True)
class _Browser:
    """What the browser holds after ``start``: the cookie, and what the IdP saw."""

    cookie: str
    state: str
    nonce: str
    code_challenge: str


def _start(idp: FakeIdP, client: SsoClient) -> _Browser:
    redirect = authorization_redirect(
        authorization_endpoint=client.endpoints.authorization_endpoint,
        client_id=client.client_id,
        redirect_uri=client.redirect_uri,
        scopes=("openid",),
        transaction_secret=client.transaction_secret,
        provider=client.provider,
    )
    # Read state/nonce the way the IdP does — from the URL — not by opening
    # the cookie, so the test sees exactly what a real counterparty sees.
    sent = parse_qs(urlsplit(redirect.location).query)
    return _Browser(
        cookie=redirect.cookie_value,
        state=sent["state"][0],
        nonce=sent["nonce"][0],
        code_challenge=sent["code_challenge"][0],
    )


def _no_checks(claims: Any) -> None:
    del claims


async def _walk(
    idp: FakeIdP,
    client: SsoClient,
    substrate: _Substrate,
    *,
    subject: str = "ada",
    claim_checks: Any = _no_checks,
    map_identity: Any = _mechanics.map_generic_oidc,
    nonce_override: str | None = None,
    **id_claims: Any,
) -> CompletedCallback:
    browser = _start(idp, client)
    code = idp.authorize(nonce=nonce_override if nonce_override is not None else browser.nonce, subject=subject, **id_claims)
    return await login_callback(
        CallbackQuery(code=code, state=browser.state, error=None),
        browser.cookie,
        client=client,
        validator=_validator(idp),
        claim_checks=claim_checks,
        map_identity=map_identity,
        upsert_identity=substrate.upsert,
        record_login=substrate.record_login,
        handoffs=substrate.handoffs,
        request_id=REQUEST_ID,
        transport=idp.transport(),
    )


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


# ==========================================================================
# The token-response boundary.
# ==========================================================================


class TestTokenResponseBoundary:
    def test_parse_token_response_non_dict_raises(self) -> None:
        with pytest.raises(SsoTokenExchangeFailed):
            parse_token_response(document=["not", "a", "dict"])

    def test_a_well_formed_response_yields_both_tokens(self) -> None:
        tokens = parse_token_response({"token_type": "Bearer", "id_token": "id.tok.en", "access_token": "acc"})
        assert (tokens.id_token, tokens.access_token) == ("id.tok.en", "acc")

    @pytest.mark.parametrize("token_type", ["bearer", "BEARER", "Bearer"])
    def test_token_type_is_case_insensitive(self, token_type: str) -> None:
        assert parse_token_response({"token_type": token_type, "id_token": "x", "access_token": "y"}).id_token == "x"

    @pytest.mark.parametrize(
        "document",
        [
            {"token_type": "mac", "id_token": "x", "access_token": "y"},
            {"id_token": "x", "access_token": "y"},
            {"token_type": "Bearer", "access_token": "y"},
            {"token_type": "Bearer", "id_token": "", "access_token": "y"},
            {"token_type": "Bearer", "id_token": None, "access_token": "y"},
            {"token_type": "Bearer", "id_token": ["x"], "access_token": "y"},
            {"token_type": "Bearer", "id_token": "x"},
            {"token_type": "Bearer", "id_token": "x", "access_token": ""},
            {"token_type": 1, "id_token": "x", "access_token": "y"},
        ],
        ids=[
            "not-bearer",
            "no-token_type",
            "no-id_token",
            "empty-id_token",
            "null-id_token",
            "list-id_token",
            "no-access_token",
            "empty-access_token",
            "int-token_type",
        ],
    )
    def test_a_malformed_response_is_refused(self, document: dict[str, Any]) -> None:
        with pytest.raises(SsoTokenExchangeFailed):
            parse_token_response(document)

    def test_a_refresh_token_is_never_read(self) -> None:
        """The owned type has no slot for it; the parse cannot have kept it."""
        tokens = parse_token_response({"token_type": "Bearer", "id_token": "x", "access_token": "y", "refresh_token": "SECRET"})
        assert "refresh" not in {*RedeemedTokens.__slots__}
        assert "SECRET" not in repr(tokens)

    def test_repr_hides_both_tokens(self) -> None:
        tokens = RedeemedTokens(id_token="ID-SECRET", access_token="ACCESS-SECRET")
        assert "ID-SECRET" not in repr(tokens) and "ACCESS-SECRET" not in repr(tokens)


# ==========================================================================
# The userinfo boundary.
# ==========================================================================


class TestUserinfoBoundary:
    def test_parse_userinfo_non_dict_raises(self) -> None:
        with pytest.raises(SsoUserinfoInvalid):
            parse_userinfo(document=["not", "a", "dict"], expected_subject="ada")

    def test_a_matching_subject_yields_the_owned_claims_for_the_profile_to_read(self) -> None:
        body = {"sub": "ada", "given_name": "Ada", "abn": "12 345 678 901", "family_name": 7, "picture": "https://x/y.png"}
        parsed = parse_userinfo(body, expected_subject="ada")
        assert (parsed.subject, parsed.given_name, parsed.abn) == ("ada", "Ada", "12 345 678 901")
        assert parsed.family_name is None, "a non-string cosmetic claim reads as absent"
        # Asserted against the DECLARED fields: UserinfoClaims is an owned
        # type, so its shape is knowable statically and probing it would be
        # attribute masquerading.
        assert "picture" not in {declared.name for declared in dataclasses.fields(parsed)}, "nothing outside the closed set is carried"

    @pytest.mark.parametrize(
        "document",
        [{"sub": "not-ada"}, {}, {"sub": None}, {"sub": ["ada"]}, {"sub": "ada "}, {"sub": "Ada"}],
        ids=["different", "absent", "null", "list", "trailing-space", "case"],
    )
    def test_a_subject_that_does_not_match_exactly_is_refused(self, document: dict[str, Any]) -> None:
        with pytest.raises(SsoUserinfoInvalid):
            parse_userinfo(document, expected_subject="ada")

    def test_a_non_ascii_subject_does_not_crash_the_comparison(self) -> None:
        """compare_digest on str raises for non-ASCII; the bytes form must not."""
        with pytest.raises(SsoUserinfoInvalid):
            parse_userinfo({"sub": "adà"}, expected_subject="ada")
        assert parse_userinfo({"sub": "adà"}, expected_subject="adà").subject == "adà"


# ==========================================================================
# open_callback: everything that costs nothing remote.
# ==========================================================================


class TestOpenCallback:
    @staticmethod
    def _open(browser: _Browser, query: CallbackQuery, cookie: str | None = "use-browser") -> tuple[str, Any]:
        return open_callback(
            query,
            browser.cookie if cookie == "use-browser" else cookie,
            transaction_secret=SECRET,
            provider="oidc",
            redirect_uri=REDIRECT,
        )

    def test_a_matching_state_yields_the_code_and_the_transaction(self, idp: FakeIdP) -> None:
        browser = _start(idp, _client(idp))
        code, transaction = self._open(browser, CallbackQuery(code="the-code", state=browser.state, error=None))
        assert code == "the-code"
        assert transaction.nonce == browser.nonce
        assert pkce_challenge(transaction.verifier) == browser.code_challenge

    def test_no_cookie_is_its_own_category(self, idp: FakeIdP) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoCookieMissing):
            self._open(browser, CallbackQuery(code="c", state=browser.state, error=None), cookie=None)

    def test_a_tampered_cookie_is_refused_before_anything_else_is_read(self, idp: FakeIdP) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoCookieInvalid):
            self._open(browser, CallbackQuery(code="c", state=browser.state, error=None), cookie=browser.cookie[:-4] + "AAAA")

    @pytest.mark.parametrize("state", [None, "", "some-other-state"], ids=["absent", "empty", "different"])
    def test_a_state_that_does_not_match_is_refused(self, idp: FakeIdP, state: str | None) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoStateMismatch):
            self._open(browser, CallbackQuery(code="c", state=state, error=None))

    def test_a_non_ascii_state_is_a_mismatch_not_a_crash(self, idp: FakeIdP) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoStateMismatch):
            self._open(browser, CallbackQuery(code="c", state="stâte", error=None))

    def test_another_browsers_cookie_is_a_mismatch(self, idp: FakeIdP) -> None:
        """Two tabs each called start; the callback carries tab A's state and tab B's cookie."""
        tab_a = _start(idp, _client(idp))
        tab_b = _start(idp, _client(idp))
        with pytest.raises(SsoStateMismatch):
            self._open(tab_b, CallbackQuery(code="c", state=tab_a.state, error=None))

    @pytest.mark.parametrize(
        ("error", "reason"),
        [("access_denied", "access_denied"), ("server_error", "other"), ("", "other"), ("<script>", "other")],
    )
    def test_an_idp_error_is_mapped_onto_two_values_and_never_echoed(self, idp: FakeIdP, error: str, reason: str) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoIdpError) as caught:
            self._open(browser, CallbackQuery(code=None, state=browser.state, error=error))
        assert caught.value.reason == reason
        assert error not in str(caught.value) or error == ""

    def test_an_idp_error_is_only_honoured_once_the_state_matches(self, idp: FakeIdP) -> None:
        """A crafted ?error= link must not write an idp_error row against a walk it was not part of."""
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoStateMismatch):
            self._open(browser, CallbackQuery(code=None, state="forged", error="access_denied"))

    @pytest.mark.parametrize(
        "code",
        [None, "", "x" * 2049, "code\nwith-newline", "code\x00null"],
        ids=["absent", "empty", "too-long", "newline", "nul"],
    )
    def test_a_callback_with_no_usable_code_is_refused(self, idp: FakeIdP, code: str | None) -> None:
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoIdpError) as caught:
            self._open(browser, CallbackQuery(code=code, state=browser.state, error=None))
        assert caught.value.reason == "other"

    def test_a_code_at_the_length_bound_is_accepted(self, idp: FakeIdP) -> None:
        browser = _start(idp, _client(idp))
        code, _ = self._open(browser, CallbackQuery(code="x" * 2048, state=browser.state, error=None))
        assert len(code) == 2048


# ==========================================================================
# The token exchange, against the fake provider.
# ==========================================================================


def _basic(client_id: str, client_secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()


class TestRedeem:
    @staticmethod
    async def _redeem(
        idp: FakeIdP, code: str, *, verifier: str = "v" * 43, transport: httpx.AsyncBaseTransport | None = None
    ) -> RedeemedTokens:
        return await redeem_authorization_code(
            code,
            verifier=verifier,
            token_endpoint=idp.token_endpoint,
            client_id=idp.client_id,
            client_secret=idp.client_secret,
            redirect_uri=REDIRECT,
            transport=transport or idp.transport(),
        )

    @pytest.mark.asyncio
    async def test_a_valid_code_is_exchanged_with_client_secret_basic_and_the_verifier(self, idp: FakeIdP) -> None:
        code = idp.authorize(nonce="n", subject="ada")
        tokens = await self._redeem(idp, code, verifier="the-verifier-" + "v" * 30)

        assert tokens.id_token and tokens.access_token
        request = idp.token_requests[-1]
        assert request.headers["authorization"] == _basic(idp.client_id, idp.client_secret)
        form = dict(httpx.QueryParams(request.content.decode()))
        assert form["grant_type"] == "authorization_code"
        assert form["code"] == code
        assert form["code_verifier"] == "the-verifier-" + "v" * 30
        assert form["redirect_uri"] == REDIRECT
        assert "client_secret" not in form, "the secret travels in the header, never the body"
        assert idp.codes[code].redeemed

    @pytest.mark.asyncio
    async def test_the_basic_credentials_are_form_encoded_before_base64(self) -> None:
        """RFC 6749 §2.3.1. A ':' in the id would otherwise split the pair in the wrong place."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["authorization"])
            return httpx.Response(200, json={"token_type": "Bearer", "id_token": "x", "access_token": "y"})

        await redeem_authorization_code(
            "c",
            verifier="v",
            token_endpoint="https://idp.example/token",
            client_id="id:with:colons",
            client_secret="s&cret=",
            redirect_uri=REDIRECT,
            transport=httpx.MockTransport(handler),
        )
        assert seen == ["Basic " + base64.b64encode(b"id%3Awith%3Acolons:s%26cret%3D").decode()]

    @pytest.mark.asyncio
    async def test_an_unknown_code_is_refused_and_the_status_is_named(self, idp: FakeIdP) -> None:
        with pytest.raises(SsoTokenExchangeFailed, match="HTTP 400"):
            await self._redeem(idp, "not-a-code-the-idp-issued")

    @pytest.mark.asyncio
    async def test_a_redeemed_code_cannot_be_redeemed_again(self, idp: FakeIdP) -> None:
        """Single use is the PROVIDER's; this proves the fake enforces it, so replay tests mean something."""
        code = idp.authorize(nonce="n", subject="ada")
        await self._redeem(idp, code)
        with pytest.raises(SsoTokenExchangeFailed, match="HTTP 400"):
            await self._redeem(idp, code)

    @pytest.mark.asyncio
    async def test_a_redirect_at_the_token_endpoint_is_not_followed(self, idp: FakeIdP) -> None:
        """Following it would post the client secret and the code to the redirect target."""
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(307, headers={"location": "https://attacker.example.net/token"})

        with pytest.raises(SsoTokenExchangeFailed, match="HTTP 307"):
            await self._redeem(idp, "c", transport=httpx.MockTransport(handler))
        assert seen == [idp.token_endpoint]

    @pytest.mark.asyncio
    async def test_an_oversized_response_is_refused_before_it_is_parsed(self, idp: FakeIdP) -> None:
        idp.token_response_override = {"token_type": "Bearer", "id_token": "x" * (64 * 1024), "access_token": "y"}
        with pytest.raises(SsoTokenExchangeFailed, match="maximum accepted size"):
            await self._redeem(idp, "c")

    @pytest.mark.asyncio
    async def test_an_oversized_response_is_refused_without_reading_the_whole_body(self, idp: FakeIdP) -> None:
        """The cap bounds what this worker READS, not what it has already read.

        A 1 MiB body against a 64 KiB bound: the refusal must land after one
        chunk past the cap, not after the megabyte is in memory. Buffering
        first hands an unauthenticated counterparty the memory cost of every
        login attempt it cares to start.
        """
        stream = _CountedBodyStream(b"x" * (1024 * 1024), chunk_bytes=8 * 1024)
        with pytest.raises(SsoTokenExchangeFailed, match="maximum accepted size"):
            await self._redeem(idp, "c", transport=_StreamingTransport(stream))
        # 64 KiB is _MAX_TOKEN_RESPONSE_BYTES; one whole chunk may cross it
        # before the bound is seen, and nothing beyond that may be pulled.
        assert stream.yielded_bytes <= 64 * 1024 + stream.chunk_bytes
        assert stream.yielded_bytes < stream.total_bytes

    @pytest.mark.asyncio
    async def test_a_non_200_costs_no_body_bytes_at_all(self, idp: FakeIdP) -> None:
        """Headers arrive before the body, so the status refusal reads none of it."""
        stream = _CountedBodyStream(b"x" * (128 * 1024), chunk_bytes=8 * 1024)
        with pytest.raises(SsoTokenExchangeFailed, match="HTTP 500"):
            await self._redeem(idp, "c", transport=_StreamingTransport(stream, status_code=500))
        assert stream.yielded_bytes == 0

    @pytest.mark.asyncio
    async def test_a_non_json_body_is_refused(self, idp: FakeIdP) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"<html>not json</html>")

        with pytest.raises(SsoTokenExchangeFailed, match="not valid JSON"):
            await self._redeem(idp, "c", transport=httpx.MockTransport(handler))

    @pytest.mark.asyncio
    async def test_a_transport_failure_names_the_class_and_never_the_address(self, idp: FakeIdP) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("[Errno 111] Connection refused to 10.0.0.7:443")

        with pytest.raises(SsoTokenExchangeFailed) as caught:
            await self._redeem(idp, "c", transport=httpx.MockTransport(handler))
        assert "ConnectError" in str(caught.value)
        assert "10.0.0.7" not in str(caught.value)


# ==========================================================================
# Userinfo, against the fake provider.
# ==========================================================================


class TestFetchUserinfo:
    @staticmethod
    async def _fetch(idp: FakeIdP, *, subject: str = "ada", transport: httpx.AsyncBaseTransport | None = None) -> Any:
        code = idp.authorize(nonce="n", subject=subject)
        idp.codes[code].redeemed = True  # the fake serves the last redeemed subject
        return await fetch_userinfo(
            userinfo_endpoint=idp.userinfo_endpoint,
            access_token="access-token",
            expected_subject=subject,
            transport=transport or idp.transport(),
        )

    @pytest.mark.asyncio
    async def test_the_body_for_the_verified_subject_is_returned(self, idp: FakeIdP) -> None:
        idp.userinfo_extra_claims = {"given_name": "Ada", "family_name": "Lovelace", "abn": "12 345 678 901"}
        body = await self._fetch(idp)
        assert body.subject == "ada" and body.abn == "12 345 678 901"

    @pytest.mark.asyncio
    async def test_the_access_token_is_presented_as_a_bearer(self, idp: FakeIdP) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["authorization"])
            return idp.respond(request)

        await self._fetch(idp, transport=httpx.MockTransport(handler))
        assert seen == ["Bearer access-token"]

    @pytest.mark.asyncio
    async def test_a_body_about_someone_else_is_refused(self, idp: FakeIdP) -> None:
        idp.userinfo_subject_override = "not-ada"
        with pytest.raises(SsoUserinfoInvalid, match="sub does not match"):
            await self._fetch(idp)

    @pytest.mark.asyncio
    async def test_a_non_json_content_type_is_refused_even_when_the_body_parses(self, idp: FakeIdP) -> None:
        idp.userinfo_content_type = "text/plain"
        with pytest.raises(SsoUserinfoInvalid, match="not application/json"):
            await self._fetch(idp)

    @pytest.mark.asyncio
    async def test_content_type_parameters_do_not_defeat_the_check(self, idp: FakeIdP) -> None:
        idp.userinfo_content_type = "application/json; charset=utf-8"
        assert (await self._fetch(idp)).subject == "ada"

    @pytest.mark.asyncio
    async def test_a_non_200_is_refused(self, idp: FakeIdP) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "invalid_token"})

        with pytest.raises(SsoUserinfoInvalid, match="HTTP 401"):
            await self._fetch(idp, transport=httpx.MockTransport(handler))

    @pytest.mark.asyncio
    async def test_an_oversized_body_is_refused(self, idp: FakeIdP) -> None:
        idp.userinfo_extra_claims = {"padding": "x" * (64 * 1024)}
        with pytest.raises(SsoUserinfoInvalid, match="maximum accepted size"):
            await self._fetch(idp)

    @pytest.mark.asyncio
    async def test_an_oversized_body_is_refused_without_reading_the_whole_body(self, idp: FakeIdP) -> None:
        """Spec §Userinfo bounds the body at 64 KiB; the bound must cost 64 KiB, not a megabyte."""
        stream = _CountedBodyStream(b"x" * (1024 * 1024), chunk_bytes=8 * 1024)
        with pytest.raises(SsoUserinfoInvalid, match="maximum accepted size"):
            await self._fetch(idp, transport=_StreamingTransport(stream))
        # 64 KiB is _MAX_USERINFO_BYTES; one whole chunk may cross it before
        # the bound is seen, and nothing beyond that may be pulled.
        assert stream.yielded_bytes <= 64 * 1024 + stream.chunk_bytes
        assert stream.yielded_bytes < stream.total_bytes

    @pytest.mark.asyncio
    async def test_a_body_split_across_chunks_is_reassembled_exactly(self, idp: FakeIdP) -> None:
        """Under the cap, the streamed document must be the one the parse sees.

        Every other transport in this file hands the body over in one piece,
        which is the shape that cannot fail. Accumulating chunk by chunk is
        what enforcing the bound mid-stream costs, and a reassembly that
        dropped, duplicated or reordered a chunk would surface only here — as
        a JSON parse failure on a body the buffered read used to hand over
        intact. The chunk size divides nothing evenly, so the last chunk is
        short and every boundary falls inside a token.
        """
        document = json.dumps({"sub": "ada", "given_name": "Ada", "family_name": "Lovelace", "abn": "12 345 678 901"}).encode()
        stream = _CountedBodyStream(document, chunk_bytes=7)
        claims = await self._fetch(idp, transport=_StreamingTransport(stream))
        assert (claims.subject, claims.given_name, claims.family_name, claims.abn) == ("ada", "Ada", "Lovelace", "12 345 678 901")
        assert stream.yielded_bytes == len(document), "under the cap every byte is read exactly once"

    @pytest.mark.asyncio
    async def test_the_header_checks_cost_no_body_bytes_at_all(self, idp: FakeIdP) -> None:
        """Status and content-type are decided from headers, which arrive first.

        Both refusals must therefore read none of the body — the order the
        function already had, now paid for at the price the order implies.
        """
        wrong_status = _CountedBodyStream(b"x" * (128 * 1024), chunk_bytes=8 * 1024)
        with pytest.raises(SsoUserinfoInvalid, match="HTTP 500"):
            await self._fetch(idp, transport=_StreamingTransport(wrong_status, status_code=500))
        assert wrong_status.yielded_bytes == 0

        wrong_media_type = _CountedBodyStream(b"x" * (128 * 1024), chunk_bytes=8 * 1024)
        with pytest.raises(SsoUserinfoInvalid, match="not application/json"):
            await self._fetch(idp, transport=_StreamingTransport(wrong_media_type, content_type="text/plain"))
        assert wrong_media_type.yielded_bytes == 0

    @pytest.mark.asyncio
    async def test_a_redirect_is_not_followed(self, idp: FakeIdP) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(302, headers={"location": "https://attacker.example.net/userinfo"})

        with pytest.raises(SsoUserinfoInvalid, match="HTTP 302"):
            await self._fetch(idp, transport=httpx.MockTransport(handler))
        assert seen == [idp.userinfo_endpoint]

    @pytest.mark.asyncio
    async def test_a_transport_failure_is_the_same_category(self, idp: FakeIdP) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        with pytest.raises(SsoUserinfoInvalid, match="ReadTimeout"):
            await self._fetch(idp, transport=httpx.MockTransport(handler))


# ==========================================================================
# The whole walk.
# ==========================================================================


class TestLoginCallback:
    @pytest.mark.asyncio
    async def test_the_well_behaved_provider_yields_a_handoff_in_the_fragment(self, idp: FakeIdP) -> None:
        """THE POSITIVE CONTROL. Every refusal below is vacuous without it."""
        substrate = _Substrate()
        completed = await _walk(idp, _client(idp), substrate, subject="ada", preferred_username="ada.l")

        parts = urlsplit(completed.location)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{PUBLIC_BASE}/"
        assert parts.query == "", "nothing in the query string: it would reach the ALB and uvicorn logs"
        fragment = parse_qs(urlsplit("x://x/" + parts.fragment).query)
        (code,) = fragment["code"]

        cookie = completed.binding_cookie
        assert cookie["key"] == handoff_cookie_name(code)
        expected = hmac.new(cookie["value"].encode(), code.encode(), hashlib.sha256).hexdigest()
        assert substrate.handoffs.issued == [(expected, "id-ada", REQUEST_ID)]
        assert [c.username for c in substrate.upserted] == ["ada.l"]
        assert substrate.recorded == [_Identity("id-ada", "ada.l", "active")]

    @pytest.mark.asyncio
    async def test_the_login_row_is_written_before_the_handoff_is_issued(self, idp: FakeIdP) -> None:
        """A handoff must never be redeemable for a login the trail does not record."""
        substrate = _Substrate()
        await _walk(idp, _client(idp), substrate)
        assert [entry for entry, _ in substrate.journal] == ["upsert", "login", "handoff"]

    @pytest.mark.asyncio
    async def test_the_handoff_code_is_never_stored_only_its_hash(self, idp: FakeIdP) -> None:
        substrate = _Substrate()
        completed = await _walk(idp, _client(idp), substrate)
        code = parse_qs(urlsplit("x://x/" + urlsplit(completed.location).fragment).query)["code"][0]
        assert code not in json.dumps(substrate.handoffs.issued)
        assert completed.binding_cookie["value"] not in json.dumps(substrate.handoffs.issued)
        assert code not in repr(completed) and completed.binding_cookie["value"] not in repr(completed)
        assert len(code) >= 43, "token_urlsafe(32) is 43 characters: sized as a credential"

    @pytest.mark.asyncio
    async def test_the_injected_sync_seams_never_run_on_the_event_loop(self, idp: FakeIdP) -> None:
        """All three are database work, and this function is async.

        ``upsert_identity``, ``record_login`` and ``handoffs.issue`` are plain
        ``def``s doing synchronous round trips — under external-postgresql,
        over a network. Called inline from a coroutine they hold the event
        loop for the whole trip, so one contended identity table stalls every
        unrelated request on that worker.

        The thread ident is the instrument: a seam that ran inline reports the
        loop's own thread, and no assertion about ordering or results can tell
        the two apart.
        """
        loop_thread = threading.get_ident()
        substrate = _Substrate()
        await _walk(idp, _client(idp), substrate)

        assert [name for name, _ in substrate.threads] == ["upsert", "login", "handoff"]
        assert all(thread != loop_thread for _, thread in substrate.threads), (
            "a seam ran on the event loop's thread: the offload is not in the path"
        )

    @pytest.mark.asyncio
    async def test_a_saturated_worker_pool_is_a_wait_rather_than_an_escaping_timeout(self, idp: FakeIdP) -> None:
        """The offload's own failure mode must be a category the routes catch.

        ``run_sync_in_worker`` refuses admission once the process-wide pool is
        full. Untranslated that is a bare ``TimeoutError`` leaving
        ``login_callback`` — past a route handler that catches only
        ``SsoLoginError`` and ``AuthProviderUnavailable`` — and therefore an
        UNAUDITED 500 on the one path where every other outcome is audited.

        ``AuthProviderUnavailable`` is the honest destination: it is the one
        member of the closed category set whose remedy is "wait" rather than
        "start again" (see ``PROVIDER_UNAVAILABLE_CATEGORY``), and a saturated
        pool is a container that cannot serve this login right now.
        """
        substrate = _Substrate()
        async with saturated_worker_pool():
            with pytest.raises(AuthProviderUnavailable):
                await _walk(idp, _client(idp), substrate)
        assert substrate.handoffs.issued == [], "no handoff may exist for a login that never completed"

    @pytest.mark.asyncio
    async def test_a_token_minted_for_a_different_nonce_is_refused(self, idp: FakeIdP) -> None:
        substrate = _Substrate()
        with pytest.raises(SsoIdTokenInvalid):
            await _walk(idp, _client(idp), substrate, nonce_override="a-nonce-from-some-other-login")
        assert substrate.journal == [], "nothing was upserted, recorded or issued"

    @pytest.mark.asyncio
    async def test_algorithm_confusion_is_refused(self, idp: FakeIdP) -> None:
        idp.id_token_algorithm = "HS256"
        substrate = _Substrate()
        with pytest.raises(SsoIdTokenInvalid):
            await _walk(idp, _client(idp), substrate)
        assert substrate.journal == []

    @pytest.mark.asyncio
    async def test_a_token_from_another_provider_with_the_same_issuer_string_is_refused(self, idp: FakeIdP) -> None:
        """Same issuer, different key. The JWKS is the authority, not the iss claim."""
        impostor = FakeIdP(issuer=idp.issuer, client_id=idp.client_id, client_secret=idp.client_secret)
        substrate = _Substrate()
        browser = _start(idp, _client(idp))
        code = impostor.authorize(nonce=browser.nonce, subject="ada")

        def handler(request: httpx.Request) -> httpx.Response:
            # Token exchange answered by the impostor; keys served by the real provider.
            if str(request.url) == idp.token_endpoint:
                return impostor.respond(request)
            return idp.respond(request)

        with pytest.raises(SsoIdTokenInvalid):
            await login_callback(
                CallbackQuery(code=code, state=browser.state, error=None),
                browser.cookie,
                client=_client(idp),
                validator=_validator(idp),
                claim_checks=_no_checks,
                map_identity=_mechanics.map_generic_oidc,
                upsert_identity=substrate.upsert,
                record_login=substrate.record_login,
                handoffs=substrate.handoffs,
                request_id=REQUEST_ID,
                transport=httpx.MockTransport(handler),
            )
        assert substrate.journal == []

    @pytest.mark.asyncio
    async def test_the_profiles_claim_check_runs_after_verification_and_refuses(self, idp: FakeIdP) -> None:
        substrate = _Substrate()
        seen: list[IdTokenClaims] = []

        def refuse(claims: IdTokenClaims) -> None:
            seen.append(claims)
            raise AuthenticationError("wrong tenant")

        with pytest.raises(SsoClaimCheckFailed):
            await _walk(idp, _client(idp), substrate, claim_checks=refuse, tid="tenant-b")
        assert seen and seen[0].tenant_id == "tenant-b", "the check saw the VERIFIED claims"
        assert substrate.journal == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("access_state", ["pending", "disabled"])
    async def test_a_non_active_identity_still_gets_its_login_row_and_a_handoff(self, idp: FakeIdP, access_state: str) -> None:
        """R6 (elspeth-61b35227fa comment 9156): the IdP authenticated this person, and the
        login row records that fact — a first login is how a pending row comes to exist.
        The refusal belongs to ``complete``, where the token would be minted, and the
        complete tests pin it. A callback that refused here would leave the trail with no
        record that a pending person ever tried."""
        substrate = _Substrate(access_state=access_state)
        completed = await _walk(idp, _client(idp), substrate)
        assert [entry for entry, _ in substrate.journal] == ["upsert", "login", "handoff"]
        assert "#/auth/callback?code=" in completed.location

    @pytest.mark.asyncio
    async def test_a_jwks_outage_is_a_503_not_a_refusal(self, idp: FakeIdP) -> None:
        """The browser's remedy differs: 'wait', not 'start again'. Reclassifying it would say the wrong thing."""

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == idp.jwks_uri:
                return httpx.Response(503)
            return idp.respond(request)

        substrate = _Substrate()
        browser = _start(idp, _client(idp))
        code = idp.authorize(nonce=browser.nonce, subject="ada")
        validator = JWKSTokenValidator(
            issuer=idp.issuer,
            audience=idp.client_id,
            algorithms=("RS256",),
            jwks_uri=idp.jwks_uri,
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(AuthProviderUnavailable):
            await login_callback(
                CallbackQuery(code=code, state=browser.state, error=None),
                browser.cookie,
                client=_client(idp),
                validator=validator,
                claim_checks=_no_checks,
                map_identity=_mechanics.map_generic_oidc,
                upsert_identity=substrate.upsert,
                record_login=substrate.record_login,
                handoffs=substrate.handoffs,
                request_id=REQUEST_ID,
                transport=idp.transport(),
            )
        assert substrate.journal == []

    @pytest.mark.asyncio
    async def test_a_bad_cookie_costs_no_token_endpoint_call(self, idp: FakeIdP) -> None:
        substrate = _Substrate()
        browser = _start(idp, _client(idp))
        with pytest.raises(SsoStateMismatch):
            await login_callback(
                CallbackQuery(code="c", state="forged", error=None),
                browser.cookie,
                client=_client(idp),
                validator=_validator(idp),
                claim_checks=_no_checks,
                map_identity=_mechanics.map_generic_oidc,
                upsert_identity=substrate.upsert,
                record_login=substrate.record_login,
                handoffs=substrate.handoffs,
                request_id=REQUEST_ID,
                transport=idp.transport(),
            )
        assert idp.token_requests == []

    # ── the userinfo profile ───────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_a_userinfo_profile_builds_the_identity_from_the_bound_body(self, idp: FakeIdP) -> None:
        idp.userinfo_extra_claims = {"given_name": "Ada", "family_name": "Lovelace", "abn": "12 345 678 901"}
        substrate = _Substrate()
        await _walk(idp, _client(idp, provider="vanguard", userinfo=True), substrate, map_identity=_mechanics.map_vanguard)
        (claims,) = substrate.upserted
        assert (claims.display_name, claims.organisation_id) == ("Ada Lovelace", "12 345 678 901")

    @pytest.mark.asyncio
    async def test_a_userinfo_body_about_someone_else_is_refused_before_upsert(self, idp: FakeIdP) -> None:
        idp.userinfo_subject_override = "someone-else"
        substrate = _Substrate()
        with pytest.raises(SsoUserinfoInvalid):
            await _walk(idp, _client(idp, provider="vanguard", userinfo=True), substrate, map_identity=_mechanics.map_vanguard)
        assert substrate.journal == []

    @pytest.mark.asyncio
    async def test_a_profile_without_userinfo_never_calls_it(self, idp: FakeIdP) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return idp.respond(request)

        substrate = _Substrate()
        browser = _start(idp, _client(idp))
        code = idp.authorize(nonce=browser.nonce, subject="ada")
        await login_callback(
            CallbackQuery(code=code, state=browser.state, error=None),
            browser.cookie,
            client=_client(idp),
            validator=_validator(idp),
            claim_checks=_no_checks,
            map_identity=_mechanics.map_generic_oidc,
            upsert_identity=substrate.upsert,
            record_login=substrate.record_login,
            handoffs=substrate.handoffs,
            request_id=REQUEST_ID,
            transport=httpx.MockTransport(handler),
        )
        assert idp.userinfo_endpoint not in seen

    def test_a_userinfo_profile_against_a_provider_without_the_endpoint_cannot_be_built(self, idp: FakeIdP) -> None:
        endpoints = _endpoints(idp)._replace(userinfo_endpoint=None)
        with pytest.raises(ValueError, match="requires userinfo"):
            SsoClient(
                provider="vanguard",
                client_id=idp.client_id,
                client_secret=idp.client_secret,
                redirect_uri=REDIRECT,
                transaction_secret=SECRET,
                public_base_url=PUBLIC_BASE,
                endpoints=endpoints,
                userinfo=True,
            )

    def test_the_client_repr_hides_both_secrets(self, idp: FakeIdP) -> None:
        text = repr(_client(idp))
        assert idp.client_secret not in text and SECRET not in text


# ==========================================================================
# admit, and the redirect vocabulary.
# ==========================================================================


class TestAdmitAndLocations:
    def test_admit_passes_only_active(self) -> None:
        admit(_Identity("i", "u", "active"))
        with pytest.raises(SsoIdentityDisabled):
            admit(_Identity("i", "u", "disabled"))
        with pytest.raises(SsoAccessPending):
            admit(_Identity("i", "u", "pending"))
        with pytest.raises(AuthenticationError):
            admit(_Identity("i", "u", ""))

    def test_handoff_and_failure_share_one_spa_route_in_the_fragment(self) -> None:
        assert handoff_location(PUBLIC_BASE, "abc") == f"{PUBLIC_BASE}/#/auth/callback?code=abc"
        assert handoff_location(PUBLIC_BASE + "/", "abc") == f"{PUBLIC_BASE}/#/auth/callback?code=abc"
        assert failure_location(PUBLIC_BASE, "sso_state_mismatch") == f"{PUBLIC_BASE}/#/auth/callback?error=sso_state_mismatch"

    def test_a_failure_location_refuses_anything_outside_the_closed_set(self) -> None:
        with pytest.raises(ValueError):
            failure_location(PUBLIC_BASE, "access_denied: <script>")
        for category in SSO_FAILURE_CATEGORIES:
            assert failure_location(PUBLIC_BASE, category).endswith(f"error={category}")

    def test_failure_category_is_total_over_what_the_route_catches(self) -> None:
        assert failure_category(SsoStateMismatch()) == "sso_state_mismatch"
        assert failure_category(SsoIdpError(reason="other")) == "sso_idp_error"
        assert failure_category(AuthProviderUnavailable()) == "provider_unavailable"
        assert failure_category(AuthProviderUnavailable()) in SSO_FAILURE_CATEGORIES
