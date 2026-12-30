"""The three SSO routes over the service and their required runtime wiring.

Spec §2. The service (``web/auth/sso.py``) is tested on its own; this file
is about the ROUTE layer's obligations: reading the request, clearing the
cookie on every callback outcome, ``no-store`` on the sensitive responses,
the audit rows the service leaves to the route, and the owned runtime contract.

Nonlocal authentication requires lifespan startup to bind ``app.state.sso``
before serving requests. The ASGITransport harness installs that binding
explicitly because it does not run lifespan. A missing or wrong runtime is
a broken application contract, not a provider outage or a local-auth mode.

The walk runs through the real router against the in-process fake IdP, the
real SQLite handoff store and the real session-token issuer. The audit
recorder is a recording double: the rows are what the trail would carry, and
the join between the callback's ``login`` row and complete's
``token_issued`` row is asserted by reading the callback's request id back
out of the token row.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretBytes
from sqlalchemy import func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from elspeth.contracts.errors import FrameworkBugError
from elspeth.web import async_workers
from elspeth.web.app import create_app
from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError
from elspeth.web.auth.id_token import JWKSTokenValidator
from elspeth.web.auth.models import IdentityClaims
from elspeth.web.auth.providers import _mechanics
from elspeth.web.auth.routes import create_auth_router
from elspeth.web.auth.session_token import SessionTokenIssuer
from elspeth.web.auth.sso import COOKIE_NAME, HANDOFF_TTL_SECONDS, SsoClient, SsoRuntime, handoff_cookie_name
from elspeth.web.auth.urls import DiscoveredEndpoints
from elspeth.web.config import WebSettings
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.middleware.request_id import RequestIdMiddleware
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import identities_table, sso_handoffs_table
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.sso_handoff_repository import SsoHandoffRepository
from tests.fixtures.auth_sessions import TestSessionFamilies
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.fake_idp import FakeIdP
from tests.unit.web.auth.conftest import saturated_worker_pool

PUBLIC_BASE = "https://elspeth.example.gov.au"
REDIRECT_URI = f"{PUBLIC_BASE}/api/auth/sso/callback"
SPA_CALLBACK = f"{PUBLIC_BASE}/#/auth/callback"


# ==========================================================================
# Doubles.
# ==========================================================================


class _RecordingRecorder:
    """Every audit write the routes make, in order, with its kwargs."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, dict[str, Any]]] = []
        # Which THREAD each row was written on. An audit write is a database
        # write, so it must not happen on the event loop — pinned by
        # ``test_complete_never_runs_its_database_work_on_the_event_loop``.
        self.threads: list[tuple[str, int]] = []

    def record_login_success_and_token_issued(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append(("login_success_and_token_issued", kwargs))

    def record_login_success(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append(("login_success", kwargs))

    def record_login_failure(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append(("login_failure", kwargs))

    def record_token_issued(self, *args: Any, **kwargs: Any) -> None:
        self.threads.append(("token_issued", threading.get_ident()))
        self.rows.append(("token_issued", kwargs))

    def record_auth_failure(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append(("auth_failure", kwargs))

    def record_identity_admitted(self, *args: Any, **kwargs: Any) -> None:
        self.rows.append(("identity_admitted", kwargs))

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [kwargs for name, kwargs in self.rows if name == kind]


@dataclass(frozen=True)
class _Identity:
    identity_id: str
    username: str
    access_state: str


class _Substrate:
    """The identity rows and the handoff store, on one in-memory sessions DB."""

    def __init__(self, engine: Engine, *, access_state: str = "active") -> None:
        self.engine = engine
        self.handoffs = SsoHandoffRepository(engine)
        self.access_state = access_state
        self.identities: dict[str, _Identity] = {}
        # Which THREAD each substrate call ran on; see
        # ``test_complete_never_runs_its_database_work_on_the_event_loop``.
        self.threads: list[tuple[str, int]] = []

    def upsert(self, claims: IdentityClaims) -> _Identity:
        self.threads.append(("upsert", threading.get_ident()))
        identity = _Identity(f"id-{claims.subject}", claims.username, self.access_state)
        if identity.identity_id not in self.identities:
            # The handoff row's identity_id is a foreign key; give it a target.
            with self.engine.begin() as conn:
                conn.execute(
                    insert(identities_table).values(
                        identity_id=identity.identity_id,
                        provider=claims.provider,
                        subject=claims.subject,
                        username=claims.username,
                        first_seen_at=database_now(conn),
                    )
                )
        self.identities[identity.identity_id] = identity
        return identity

    def read(self, identity_id: str) -> _Identity | None:
        self.threads.append(("read", threading.get_ident()))
        return self.identities.get(identity_id)


def _engine() -> Engine:
    engine = create_session_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    initialize_session_schema(engine)
    return engine


def _settings(provider: str) -> WebSettings:
    if provider == "local":
        return WebSettings(
            auth_provider="local",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        )
    return WebSettings(
        auth_provider=provider,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        # Every setting the profile registry requires of an ``oidc`` deployment:
        # ``WebSettings`` refuses a partial one, so there is no lighter shape.
        sso_issuer="https://idp.example.gov.au",
        sso_client_id="elspeth-test-client",
        sso_client_secret="s" * 40,
        sso_transaction_secret="t" * 40,
        public_base_url=PUBLIC_BASE,
        compartment_id="example-compartment",
        quota_default_tokens_per_day=100_000,
        quota_default_storage_bytes=1_000_000,
    )


def _runtime(idp: FakeIdP, substrate: _Substrate, *, jwks_transport: httpx.AsyncBaseTransport | None = None) -> SsoRuntime:
    client = SsoClient(
        provider="oidc",
        client_id=idp.client_id,
        client_secret=idp.client_secret,
        redirect_uri=REDIRECT_URI,
        transaction_secret="t" * 40,
        public_base_url=PUBLIC_BASE,
        endpoints=DiscoveredEndpoints(
            authorization_endpoint=idp.authorization_endpoint,
            token_endpoint=idp.token_endpoint,
            jwks_uri=idp.jwks_uri,
            userinfo_endpoint=idp.userinfo_endpoint,
        ),
        userinfo=False,
    )
    return SsoRuntime(
        client=client,
        validator=JWKSTokenValidator(
            issuer=idp.issuer,
            audience=idp.client_id,
            algorithms=("RS256",),
            jwks_uri=idp.jwks_uri,
            transport=jwks_transport or idp.transport(),
        ),
        claim_checks=lambda _claims: None,
        map_identity=_mechanics.map_generic_oidc,
        handoffs=substrate.handoffs,
        upsert_identity=substrate.upsert,
        read_identity=substrate.read,
        issuer=SessionTokenIssuer(
            signing_key=b"k" * 32,
            provider="oidc",
            audience="elspeth-web",
            token_expiry_hours=1,
            max_refresh_chain_hours=2,
            principal_is_active=lambda _identity_id: True,
            sessions=TestSessionFamilies(),
        ),
        transport=idp.transport(),
    )


def _app(*, provider: str = "oidc", sso: object | None = None, recorder: _RecordingRecorder | None = None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    app.state.auth_provider = object()  # the SSO routes never touch it
    app.state.settings = _settings(provider)
    app.state.auth_audit_recorder = recorder or _RecordingRecorder()
    app.state.auth_rate_limiter = ComposerRateLimiter(limit=100)
    if sso is not None:
        app.state.sso = sso
    app.include_router(create_auth_router())
    return app


def _client(app: FastAPI) -> AsyncClient:
    # https, not http: the transaction cookie is Secure, and the jar (correctly)
    # withholds Secure cookies from a plain-http origin. ASGITransport does not
    # care about the scheme.
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


def _present_cookie(client: AsyncClient, value: str) -> None:
    """Hold the transaction cookie the way a browser would, in the jar."""
    client.cookies.set(COOKIE_NAME, value, domain="test", path="/")


def _set_cookie(response: Response) -> SimpleCookie:
    cookie: SimpleCookie = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookie.load(header)
    return cookie


def _cookies_set(response: Response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _fragment_params(location: str) -> dict[str, list[str]]:
    parts = urlsplit(location)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{PUBLIC_BASE}/"
    assert parts.query == "", "nothing in the query string: it would reach the ALB and uvicorn"
    return parse_qs(urlsplit("x://x/" + parts.fragment).query)


@dataclass(frozen=True)
class _Started:
    cookie_value: str
    state: str
    nonce: str


async def _start(client: AsyncClient) -> _Started:
    response = await client.get("/api/auth/sso/start")
    assert response.status_code == 302
    sent = parse_qs(urlsplit(response.headers["location"]).query)
    return _Started(cookie_value=_set_cookie(response)[COOKIE_NAME].value, state=sent["state"][0], nonce=sent["nonce"][0])


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


# ==========================================================================
# Required runtime wiring, with local authentication as the optional case.
# ==========================================================================


class TestRuntimeWiring:
    """Nonlocal runtime defects propagate instead of looking like provider refusal."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/auth/sso/start"),
            ("GET", "/api/auth/sso/callback"),
            ("POST", "/api/auth/sso/complete"),
            ("GET", "/api/auth/config"),
        ],
    )
    async def test_missing_nonlocal_runtime_exposes_wiring_failure(self, method: str, path: str) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(recorder=recorder)) as client:
            with pytest.raises(AttributeError, match="sso"):
                await client.request(method, path, json={"code": "x"} if method == "POST" else None)
        assert recorder.rows == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/auth/sso/start"),
            ("GET", "/api/auth/sso/callback"),
            ("POST", "/api/auth/sso/complete"),
            ("GET", "/api/auth/config"),
        ],
    )
    async def test_wrong_nonlocal_runtime_exposes_framework_bug(self, method: str, path: str) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=object(), recorder=recorder)) as client:
            with pytest.raises(FrameworkBugError, match="SsoRuntime"):
                await client.request(method, path, json={"code": "x"} if method == "POST" else None)
        assert recorder.rows == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"), [("GET", "/api/auth/sso/start"), ("GET", "/api/auth/sso/callback"), ("POST", "/api/auth/sso/complete")]
    )
    async def test_a_local_deployment_has_no_sso_routes(self, method: str, path: str) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(provider="local", recorder=recorder)) as client:
            response = await client.request(method, path, json={"code": "x"} if method == "POST" else None)
        assert response.status_code == 404
        assert recorder.rows == [], "a route that does not exist writes nothing"

    @pytest.mark.asyncio
    async def test_a_local_deployment_reports_no_start_url(self) -> None:
        async with _client(_app(provider="local")) as client:
            response = await client.get("/api/auth/config")
        assert response.json()["sso_start_url"] is None


# ==========================================================================
# Wired: the walk through the routes.
# ==========================================================================


class TestStart:
    @pytest.mark.asyncio
    async def test_start_redirects_to_the_idp_and_seals_the_cookie(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as client:
            response = await client.get("/api/auth/sso/start")

        assert response.status_code == 302
        location = urlsplit(response.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == idp.authorization_endpoint
        sent = parse_qs(location.query)
        assert sent["response_type"] == ["code"]
        assert sent["client_id"] == [idp.client_id]
        assert sent["redirect_uri"] == [REDIRECT_URI]
        assert sent["code_challenge_method"] == ["S256"]
        assert "openid" in sent["scope"][0].split()
        assert response.headers["cache-control"] == "no-store"

        cookie = _set_cookie(response)[COOKIE_NAME]
        assert cookie.value
        assert cookie["secure"] and cookie["httponly"]
        assert cookie["samesite"].lower() == "lax"
        assert cookie["path"] == "/"
        assert cookie["max-age"] == "300"
        assert not cookie["domain"], "__Host- is void with a Domain attribute"

    @pytest.mark.asyncio
    async def test_start_ignores_every_query_parameter(self, idp: FakeIdP) -> None:
        """A return path here would be an open redirect on the one unauthenticated route."""
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as client:
            response = await client.get(
                "/api/auth/sso/start", params={"next": "https://attacker.example.net/", "redirect_uri": "https://attacker.example.net/"}
            )
        assert response.status_code == 302
        assert "attacker" not in response.headers["location"]
        assert parse_qs(urlsplit(response.headers["location"]).query)["redirect_uri"] == [REDIRECT_URI]

    @pytest.mark.asyncio
    async def test_config_reports_start_url_without_idp_facts_or_caching(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as client:
            response = await client.get("/api/auth/config")
        assert response.status_code == 200
        body = response.json()
        assert body["provider"] == "oidc"
        assert body["sso_start_url"] == f"{PUBLIC_BASE}/api/auth/sso/start"
        assert set(body) == {"provider", "registration_mode", "sso_start_url"}
        # The confidential client owns the exchange; the browser only learns
        # where to begin login, never the IdP configuration or endpoints.
        for forbidden_key in (
            "oidc_issuer",
            "oidc_client_id",
            "authorization_endpoint",
            "token_endpoint",
            "oidc_authorization_allowed_origins",
            "oidc_audience_claim",
        ):
            assert forbidden_key not in body
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Pragma"] == "no-cache"


class TestTheWalk:
    @pytest.mark.asyncio
    async def test_start_callback_complete_yields_a_session_token_and_a_joined_trail(self, idp: FakeIdP) -> None:
        """THE POSITIVE CONTROL for the route layer. Every refusal below is vacuous without it."""
        recorder = _RecordingRecorder()
        substrate = _Substrate(_engine())
        runtime = _runtime(idp, substrate)
        async with _client(_app(sso=runtime, recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada", preferred_username="ada.l")

            callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            assert callback.status_code == 302, callback.text
            assert callback.headers["cache-control"] == "no-store"
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            cleared = _set_cookie(callback)[COOKIE_NAME]
            assert cleared.value == "" and cleared["max-age"] == "0", "cleared on every callback outcome"
            callback_request_id = callback.headers["x-request-id"]

            complete = await client.post("/api/auth/sso/complete", json={"code": handoff})

        assert complete.status_code == 200, complete.text
        body = complete.json()
        assert set(body) == {"access_token", "token_type"} and body["token_type"] == "bearer"
        assert complete.headers["cache-control"] == "no-store"
        claims = runtime.issuer.decode(body["access_token"])
        assert (claims.identity_id, claims.username, claims.provider) == ("id-ada", "ada.l", "oidc")

        # The trail: one login row at the callback, one token_issued row at
        # complete, joined by the callback's request id.
        assert recorder.of("login_success") == [{"provider": "oidc", "user_id": "id-ada", "username": "ada.l", "identity_id": "id-ada"}]
        (issued,) = recorder.of("token_issued")
        assert issued["issuance_path"] == "sso_complete"
        assert issued["login_request_id"] == callback_request_id
        assert issued["access_token"] == body["access_token"]
        assert recorder.of("auth_failure") == []
        assert handoff not in complete.text, "the handoff is not echoed"

    @pytest.mark.asyncio
    async def test_a_replayed_handoff_is_refused_with_its_category(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            first = await client.post("/api/auth/sso/complete", json={"code": handoff})
            second = await client.post("/api/auth/sso/complete", json={"code": handoff})

        assert first.status_code == 200
        assert second.status_code == 401
        assert recorder.of("auth_failure") == [
            {
                "provider": "oidc",
                "failure_category": "sso_handoff_invalid",
                "failure_stage": "sso_complete",
                "user_id": None,
                "username": None,
                "exception_class": "SsoHandoffInvalid",
            }
        ]
        assert len(recorder.of("token_issued")) == 1

    @pytest.mark.asyncio
    async def test_complete_never_runs_its_database_work_on_the_event_loop(self, idp: FakeIdP) -> None:
        """``complete_login`` is a plain ``def`` that consumes, reads and audits.

        Three synchronous database round trips — the conditional UPDATE that
        claims the handoff, the identity read, the ``token_issued`` write —
        called from an ``async def`` route. Inline they hold the loop for the
        whole of all three, so one lock wait on ``sso_handoffs`` stalls every
        unrelated request on that worker.

        The thread ident is the instrument, on both the substrate seams and
        the audit write: nothing about the response distinguishes work that
        ran on the loop from work that did not.
        """
        loop_thread = threading.get_ident()
        substrate = _Substrate(_engine())
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, substrate), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            complete = await client.post("/api/auth/sso/complete", json={"code": handoff})

        assert complete.status_code == 200, complete.text
        assert [name for name, _ in substrate.threads] == ["upsert", "read"]
        assert [name for name, _ in recorder.threads] == ["token_issued"]
        off_the_loop = substrate.threads + recorder.threads
        assert all(thread != loop_thread for _, thread in off_the_loop), (
            "a database seam ran on the event loop's thread: the offload is not in the path"
        )

    @pytest.mark.asyncio
    async def test_a_saturated_worker_pool_at_complete_is_an_audited_503(self, idp: FakeIdP) -> None:
        """Offloading introduces a refusal this route did not previously have.

        ``run_sync_in_worker`` refuses admission when the process-wide pool is
        saturated, and ``AsyncWorkerAdmissionTimeoutError`` is not an
        ``SsoLoginError`` — so the handler that audits every other outcome of
        this route would let it past as an UNAUDITED 500. It is answered the
        way this router already answers "the backend cannot serve you right
        now" at ``/me``: a ``provider_unavailable`` audit row and a 503, whose
        remedy is to wait rather than to start the login again.

        The handoff is spent regardless — ``complete_login`` claims it before
        anything else — but the pool refusal lands BEFORE that call, so this
        one is not: the code is still redeemable once the pool drains.

        Costs about one second: ``ADMISSION_WAIT_SECONDS`` is the shipped bound
        and shortening it would test something other than what ships.
        """
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            async with saturated_worker_pool():
                refused = await client.post("/api/auth/sso/complete", json={"code": handoff})
            # The pool has drained; the code was never claimed, so it still works.
            retried = await client.post("/api/auth/sso/complete", json={"code": handoff})

        assert refused.status_code == 503, refused.text
        assert retried.status_code == 200, retried.text
        (row,) = recorder.of("auth_failure")
        assert (row["failure_category"], row["failure_stage"], row["exception_class"]) == (
            "provider_unavailable",
            "sso_complete",
            "AsyncWorkerAdmissionTimeoutError",
        )
        assert len(recorder.of("token_issued")) == 1, "the refused attempt issued nothing"

    @pytest.mark.asyncio
    async def test_a_pending_identity_gets_a_login_row_and_a_handoff_but_no_token(self, idp: FakeIdP) -> None:
        """R6: the refusal is complete's, and the callback still records the login."""
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine(), access_state="pending")), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            complete = await client.post("/api/auth/sso/complete", json={"code": handoff})

        assert complete.status_code == 401
        assert len(recorder.of("login_success")) == 1
        assert recorder.of("token_issued") == []
        assert [row["failure_category"] for row in recorder.of("auth_failure")] == ["sso_access_pending"]


class TestCallbackRefusals:
    """Every refusal is a redirect with the category in the fragment, the cookie cleared, and an audit row."""

    @staticmethod
    async def _refused(client: AsyncClient, *, params: dict[str, str]) -> Response:
        response = await client.get("/api/auth/sso/callback", params=params)
        assert response.status_code == 302
        cleared = _set_cookie(response)[COOKIE_NAME]
        assert cleared.value == "" and cleared["max-age"] == "0"
        return response

    @pytest.mark.asyncio
    async def test_a_forged_state_costs_no_token_call_and_is_named_in_the_fragment(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            response = await self._refused(client, params={"code": "c", "state": "forged"})

        assert _fragment_params(response.headers["location"]) == {"error": ["sso_state_mismatch"]}
        assert idp.token_requests == []
        assert [row["failure_category"] for row in recorder.of("auth_failure")] == ["sso_state_mismatch"]
        assert recorder.of("auth_failure")[0]["failure_stage"] == "sso_callback"

    @pytest.mark.asyncio
    async def test_a_missing_cookie_is_its_own_category(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            client.cookies.clear()
            response = await self._refused(client, params={"code": "c", "state": "s"})
        assert _fragment_params(response.headers["location"]) == {"error": ["sso_cookie_missing"]}

    @pytest.mark.asyncio
    async def test_a_duplicated_state_parameter_is_treated_as_absent(self, idp: FakeIdP) -> None:
        """Two states is not a value with a tie-break; it is not the request the IdP sends.

        The REAL state is last on purpose: a "last one wins" reading would
        pass the state check and fail later at the token exchange with a
        different category, so only treat-as-absent yields the mismatch.
        """
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            response = await client.get(f"/api/auth/sso/callback?code=c&state=forged&state={started.state}")
        assert response.status_code == 302
        assert _fragment_params(response.headers["location"]) == {"error": ["sso_state_mismatch"]}

    @pytest.mark.asyncio
    async def test_an_idp_refusal_is_mapped_not_echoed(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            response = await self._refused(
                client,
                params={"state": started.state, "error": "access_denied", "error_description": "<script>alert(1)</script>"},
            )
        assert _fragment_params(response.headers["location"]) == {"error": ["sso_idp_error"]}
        assert "script" not in response.headers["location"]
        assert "script" not in repr(recorder.rows)

    @pytest.mark.asyncio
    async def test_a_jwks_outage_redirects_with_provider_unavailable(self, idp: FakeIdP) -> None:
        """Mid-navigation there is no 503 to show; the category says 'wait', and the audit row says why."""

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == idp.jwks_uri:
                return httpx.Response(503)
            return idp.respond(request)

        recorder = _RecordingRecorder()
        async with _client(
            _app(sso=_runtime(idp, _Substrate(_engine()), jwks_transport=httpx.MockTransport(handler)), recorder=recorder)
        ) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            response = await self._refused(client, params={"code": code, "state": started.state})

        assert _fragment_params(response.headers["location"]) == {"error": ["provider_unavailable"]}
        (row,) = recorder.of("auth_failure")
        assert (row["failure_category"], row["exception_class"]) == ("provider_unavailable", "AuthProviderUnavailable")

    @pytest.mark.asyncio
    async def test_a_saturated_worker_pool_redirects_with_provider_unavailable(self, idp: FakeIdP) -> None:
        """The callback's offload must not become an unaudited 500.

        ``login_callback`` runs the upsert, the ``login`` write and the handoff
        insert on the worker pool, and a saturated pool refuses admission. The
        service translates that into ``AuthProviderUnavailable``, so it arrives
        at this handler as a category it already knows how to redirect and
        audit — nothing about the route had to learn a new exception.

        Nothing is written: the refusal lands at the upsert, before the
        ``login`` row and long before the handoff, so the invariant that no
        handoff exists for an unrecorded login holds under saturation too.

        Costs about one second, the shipped ``ADMISSION_WAIT_SECONDS``.
        """
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            async with saturated_worker_pool():
                response = await self._refused(client, params={"code": code, "state": started.state})

        assert _fragment_params(response.headers["location"]) == {"error": ["provider_unavailable"]}
        (row,) = recorder.of("auth_failure")
        assert (row["failure_category"], row["failure_stage"], row["exception_class"]) == (
            "provider_unavailable",
            "sso_callback",
            "AuthProviderUnavailable",
        )
        assert recorder.of("login_success") == [], "no login row for a walk that never reached the upsert"


async def _handed_off(client: AsyncClient, idp: FakeIdP, *, subject: str) -> str:
    """Walk one browser from start through the callback; return the handoff code its page receives."""
    started = await _start(client)
    _present_cookie(client, started.cookie_value)
    code = idp.authorize(nonce=started.nonce, subject=subject)
    callback = await client.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
    assert callback.status_code == 302, callback.text
    (handoff,) = _fragment_params(callback.headers["location"])["code"]
    return handoff


def _handoff_refusal_rows(recorder: _RecordingRecorder) -> list[tuple[str, str, str]]:
    return [(row["failure_category"], row["failure_stage"], row["exception_class"]) for row in recorder.of("auth_failure")]


_ONE_REFUSAL = ("sso_handoff_invalid", "sso_complete", "SsoHandoffInvalid")


class TestASignInCompletesInTheBrowserThatStartedIt:
    """Each ``AsyncClient`` is one browser: its own cookie jar over the same deployment."""

    @pytest.mark.asyncio
    async def test_the_starting_browser_completes_and_no_other_does(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        app = _app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)
        async with _client(app) as browser, _client(app) as other_browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            elsewhere = await other_browser.post("/api/auth/sso/complete", json={"code": handoff})
            unknown = await other_browser.post("/api/auth/sso/complete", json={"code": "x" * 43})
            own = await browser.post("/api/auth/sso/complete", json={"code": handoff})

        assert elsewhere.status_code == 401, elsewhere.text
        assert elsewhere.json() == unknown.json(), "one answer for every handoff that does not complete"
        assert own.status_code == 200, "a refusal elsewhere does not spend the sign-in"
        assert _handoff_refusal_rows(recorder) == [_ONE_REFUSAL, _ONE_REFUSAL]
        assert len(recorder.of("token_issued")) == 1

    @pytest.mark.asyncio
    async def test_a_browser_with_a_sign_in_of_its_own_completes_only_that_one(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        runtime = _runtime(idp, _Substrate(_engine()))
        app = _app(sso=runtime, recorder=recorder)
        async with _client(app) as browser, _client(app) as other_browser:
            ada = await _handed_off(browser, idp, subject="ada")
            bob = await _handed_off(other_browser, idp, subject="bob")
            crossed = await other_browser.post("/api/auth/sso/complete", json={"code": ada})
            own = await other_browser.post("/api/auth/sso/complete", json={"code": bob})

        assert crossed.status_code == 401, crossed.text
        assert own.status_code == 200, own.text
        assert runtime.issuer.decode(own.json()["access_token"]).identity_id == "id-bob"
        assert [row["user_id"] for row in recorder.of("token_issued")] == ["id-bob"]

    @pytest.mark.asyncio
    async def test_a_browser_that_keeps_no_cookie_is_refused(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            browser.cookies.clear()
            response = await browser.post("/api/auth/sso/complete", json={"code": handoff})
        assert response.status_code == 401, response.text
        assert _handoff_refusal_rows(recorder) == [_ONE_REFUSAL]
        assert recorder.of("token_issued") == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["first-tab-first", "second-tab-first"])
    async def test_two_tabs_of_one_browser_each_complete_their_own_sign_in(self, idp: FakeIdP, order: tuple[int, int]) -> None:
        runtime = _runtime(idp, _Substrate(_engine()))
        async with _client(_app(sso=runtime)) as browser:
            handoffs = [await _handed_off(browser, idp, subject=subject) for subject in ("ada", "bob")]
            for tab in order:
                complete = await browser.post("/api/auth/sso/complete", json={"code": handoffs[tab]})
                assert complete.status_code == 200, complete.text
                assert runtime.issuer.decode(complete.json()["access_token"]).identity_id == ("id-ada", "id-bob")[tab]

    @pytest.mark.asyncio
    async def test_the_callback_and_the_completion_may_reach_different_instances(self, idp: FakeIdP) -> None:
        """Nothing about the binding lives in one process: two runtimes share only the store."""
        engine = _engine()
        first, second = _Substrate(engine), _Substrate(engine)
        second.identities = first.identities
        recorder = _RecordingRecorder()
        first_app = _app(sso=_runtime(idp, first), recorder=recorder)
        second_app = _app(sso=_runtime(idp, second), recorder=recorder)
        async with _client(first_app) as browser, _client(second_app) as same_browser, _client(second_app) as other_browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            same_browser.cookies = browser.cookies
            elsewhere = await other_browser.post("/api/auth/sso/complete", json={"code": handoff})
            complete = await same_browser.post("/api/auth/sso/complete", json={"code": handoff})
        assert elsewhere.status_code == 401, elsewhere.text
        assert complete.status_code == 200, complete.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value",
        [
            "",
            "x",
            "1700000000." + "y" * 43,
            "1700000000." + "y" * 42,
            "1700000000." + "y" * 44,
            "1700000000." + "y" * 42 + "!",
            "1700000000." + "y" * 43 + "\u00e9",
            "170000000." + "y" * 43,
            "y" * 43,
            "1700000000." + "y" * 4000,
        ],
        ids=[
            "empty",
            "short",
            "well-formed-but-not-this-one",
            "one-short",
            "one-long",
            "outside-the-alphabet",
            "something-after-it",
            "short-time",
            "no-time",
            "oversized",
        ],
    )
    async def test_a_binding_other_than_the_one_set_is_refused(self, idp: FakeIdP, value: str) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            headers = [(b"cookie", f"{handoff_cookie_name(handoff)}={value}".encode("latin-1"))]
            browser.cookies.clear()
            response = await browser.post("/api/auth/sso/complete", json={"code": handoff}, headers=headers)
        assert response.status_code == 401, response.text
        assert _handoff_refusal_rows(recorder) == [_ONE_REFUSAL]
        assert recorder.of("token_issued") == []

    @pytest.mark.asyncio
    async def test_the_binding_of_one_sign_in_does_not_complete_another(self, idp: FakeIdP) -> None:
        """A genuine binding, under the right name, from this same browser: still not this sign-in's."""
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            first = await _handed_off(browser, idp, subject="ada")
            second = await _handed_off(browser, idp, subject="bob")
            swapped = {"cookie": f"{handoff_cookie_name(first)}={browser.cookies[handoff_cookie_name(second)]}"}
            matching = {"cookie": f"{handoff_cookie_name(first)}={browser.cookies[handoff_cookie_name(first)]}"}
            browser.cookies.clear()
            refused = await browser.post("/api/auth/sso/complete", json={"code": first}, headers=swapped)
            complete = await browser.post("/api/auth/sso/complete", json={"code": first}, headers=matching)
        assert refused.status_code == 401, refused.text
        assert complete.status_code == 200, complete.text

    @pytest.mark.asyncio
    async def test_a_code_outside_ascii_gets_the_same_refusal(self, idp: FakeIdP) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as browser:
            headers = {"cookie": f"{handoff_cookie_name('é')}={'y' * 43}"}
            response = await browser.post("/api/auth/sso/complete", json={"code": "é"}, headers=headers)
        assert response.status_code == 401, response.text
        assert _handoff_refusal_rows(recorder) == [_ONE_REFUSAL]

    @pytest.mark.asyncio
    async def test_every_handoff_that_does_not_complete_gets_one_answer(self, idp: FakeIdP) -> None:
        """Status, body and cookies: the answer does not say which part of the pair was wrong."""

        def answer(response: Response, code: str) -> tuple[int, object, list[str]]:
            return (
                response.status_code,
                response.json(),
                [h.replace(handoff_cookie_name(code), "<its cookie>") for h in _cookies_set(response)],
            )

        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            code = await _handed_off(browser, idp, subject="ada")
            own = {"cookie": f"{handoff_cookie_name(code)}={browser.cookies[handoff_cookie_name(code)]}"}
            browser.cookies.clear()
            other = await _handed_off(browser, idp, subject="ada")
            wrong = {"cookie": f"{handoff_cookie_name(code)}={browser.cookies[handoff_cookie_name(other)]}"}
            browser.cookies.clear()

            async def complete(sent: str, headers: dict[str, str]) -> Response:
                return await browser.post("/api/auth/sso/complete", json={"code": sent}, headers=headers)

            answers = [
                answer(await complete(code, {}), code),
                answer(await complete(code, {"cookie": f"{handoff_cookie_name(code)}=short"}), code),
                answer(await complete(code, wrong), code),
                answer(await complete("x" * 43, {}), "x" * 43),
            ]
            assert (await complete(code, own)).status_code == 200
            answers.append(answer(await complete(code, own), code))

        assert all(given == answers[0] for given in answers), answers
        status, _body, cookies = answers[0]
        assert status == 401
        (removal,) = cookies
        assert removal.startswith('<its cookie>="";') and "Max-Age=0" in removal

    @pytest.mark.asyncio
    async def test_the_binding_is_drawn_for_each_sign_in(self, idp: FakeIdP, monkeypatch: pytest.MonkeyPatch) -> None:
        """Whoever knows a code knows nothing about the cookie that goes with it."""
        monkeypatch.setattr("elspeth.web.auth.sso.new_handoff_code", lambda: "c" * 43)
        now = time.time()
        monkeypatch.setattr("elspeth.web.auth.sso.time.time", lambda: now)
        bindings = []
        for _ in range(2):
            async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
                handoff = await _handed_off(browser, idp, subject="ada")
                bindings.append(browser.cookies[handoff_cookie_name(handoff)])
        assert bindings[0] != bindings[1]

    def test_the_cookie_name_shows_no_part_of_the_code(self) -> None:
        codes = ["a" * 42 + "b", "a" * 42 + "c", "b" + "a" * 42]
        names = [handoff_cookie_name(code) for code in codes]
        assert len(set(names)) == 3
        assert all(re.fullmatch("__Host-elspeth_sso_handoff_[0-9a-f]{32}", name) for name in names)
        assert not any("aaaa" in name for name in names)


# To a browser each of these in front of a name makes it a different name.
_PADDING = pytest.mark.parametrize(
    "padding", [b"\xa0", b"\x85", b"\x1c", b"\x0b", b"\x0c", b"\t", b" "], ids=["a0", "85", "1c", "0b", "0c", "tab", "second-space"]
)


class TestACookieCountsOnlyUnderItsExactName:
    @staticmethod
    def _header(name: str, value: str, *, padding: bytes = b"", after: bytes = b"theme=dark; ") -> list[tuple[bytes, bytes]]:
        return [(b"cookie", after + padding + f"{name}={value}".encode())]

    @pytest.mark.asyncio
    @_PADDING
    async def test_at_completion(self, idp: FakeIdP, padding: bytes) -> None:
        recorder = _RecordingRecorder()
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)) as browser:
            code = await _handed_off(browser, idp, subject="ada")
            name = handoff_cookie_name(code)
            value = browser.cookies[name]
            browser.cookies.clear()
            near = await browser.post("/api/auth/sso/complete", json={"code": code}, headers=self._header(name, value, padding=padding))
            exact = await browser.post("/api/auth/sso/complete", json={"code": code}, headers=self._header(name, value))
        assert near.status_code == 401, near.text
        assert _handoff_refusal_rows(recorder) == [_ONE_REFUSAL]
        assert exact.status_code == 200, exact.text

    @pytest.mark.asyncio
    @_PADDING
    async def test_at_the_callback(self, idp: FakeIdP, padding: bytes) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            started = await _start(browser)
            browser.cookies.clear()

            async def callback(headers: list[tuple[bytes, bytes]]) -> dict[str, list[str]]:
                code = idp.authorize(nonce=started.nonce, subject="ada")
                response = await browser.get("/api/auth/sso/callback", params={"code": code, "state": started.state}, headers=headers)
                return _fragment_params(response.headers["location"])

            assert await callback(self._header(COOKIE_NAME, started.cookie_value, padding=padding)) == {"error": ["sso_cookie_missing"]}
            # A browser returns the value as it was set, in quotes when it holds "=".
            for value in (started.cookie_value, f'"{started.cookie_value}"'):
                assert list(await callback(self._header(COOKIE_NAME, value))) == ["code"]
            split = [(b"cookie", b"theme=dark"), *self._header(COOKIE_NAME, started.cookie_value, after=b"")]
            assert list(await callback(split)) == ["code"]

    @pytest.mark.asyncio
    async def test_a_name_sent_twice_does_not_count_and_split_headers_do(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            code = await _handed_off(browser, idp, subject="ada")
            name = handoff_cookie_name(code)
            value = browser.cookies[name]
            browser.cookies.clear()
            for first, second in ((value, "y"), ("y", value), (value, value)):
                headers = {"cookie": f"{name}={first}; {name}={second}"}
                assert (await browser.post("/api/auth/sso/complete", json={"code": code}, headers=headers)).status_code == 401
            split = [(b"cookie", b"theme=dark"), (b"cookie", b"flag"), *self._header(name, value, after=b"")]
            assert (await browser.post("/api/auth/sso/complete", json={"code": code}, headers=split)).status_code == 200


class TestUnfinishedSignInsAreBounded:
    """The callback removes the oldest unfinished sign-ins the browser still holds."""

    @staticmethod
    async def _removed(idp: FakeIdP, held: dict[str, str]) -> tuple[list[str], list[str]]:
        """One sign-in in a browser that holds ``held``; what the callback removes, and all it sets."""
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            started = await _start(browser)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            sent = "; ".join(f"{name}={value}" for name, value in {**held, COOKIE_NAME: started.cookie_value}.items())
            browser.cookies.clear()
            response = await browser.get("/api/auth/sso/callback", params={"code": code, "state": started.state}, headers={"cookie": sent})
            (handoff,) = _fragment_params(response.headers["location"])["code"]
        set_now = _cookies_set(response)
        removed = [header.partition("=")[0] for header in set_now if "Max-Age=0" in header and not header.startswith(COOKIE_NAME)]
        assert handoff_cookie_name(handoff) not in removed
        return removed, set_now

    @staticmethod
    def _name(index: int) -> str:
        return f"__Host-elspeth_sso_handoff_{index:032x}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ages", "removed"),
        [
            ([], []),
            ([890, 700, 500, 300], []),
            ([300, 890, 500, 700, 600, 400], [1, 3]),
            ([5, 10, 15, 20, 25, 30, 35, 40], []),
            ([5, 10, 15, 20, 25, 300, 200], [5, 6]),
            ([5, 10, 15, 20, 50, 70], [5]),
        ],
        ids=["none", "four", "six-in-any-order", "eight-that-can-be-under-way", "both", "either-side-of-a-minute"],
    )
    async def test_the_oldest_go_and_a_young_one_stays(self, idp: FakeIdP, ages: list[int], removed: list[int]) -> None:
        now = int(time.time())
        held = {self._name(index): f"{now - age}.{'k' * 43}" for index, age in enumerate(ages)}
        gone, _ = await self._removed(idp, held)
        assert sorted(gone) == [self._name(index) for index in removed]

    @pytest.mark.asyncio
    async def test_a_refused_callback_removes_none(self, idp: FakeIdP) -> None:
        """Only a sign-in that takes a place makes room for itself."""
        now = int(time.time())
        held = {self._name(index): f"{now - 100 - index}.{'k' * 43}" for index in range(6)}
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            started = await _start(browser)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            sent = "; ".join(f"{name}={value}" for name, value in {**held, COOKIE_NAME: started.cookie_value}.items())
            browser.cookies.clear()
            response = await browser.get(
                "/api/auth/sso/callback", params={"code": code, "state": "not-" + started.state}, headers={"cookie": sent}
            )
        assert list(_fragment_params(response.headers["location"])) == ["error"]
        assert [header.partition("=")[0] for header in _cookies_set(response)] == [COOKIE_NAME]

    @pytest.mark.asyncio
    async def test_a_value_not_minted_here_goes_first_and_another_cookie_never(self, idp: FakeIdP) -> None:
        now = int(time.time())
        held = {self._name(index): f"{now - 100}.{'k' * 43}" for index in range(4)}
        held[self._name(9)] = "anything"
        others = {"theme": "dark", "__Host-elspeth_sso_handoff_x": "1", "__Host-elspeth_sso_handoff_" + "A" * 32: "1"}
        gone, set_now = await self._removed(idp, {**others, **held})
        assert gone == [self._name(9)]
        (removal,) = [header for header in set_now if header.startswith(self._name(9))]
        for attribute in ("Path=/", "Secure", "HttpOnly", "SameSite=lax"):
            assert attribute in removal, "a removal repeats what the cookie was set with"

    @pytest.mark.asyncio
    async def test_a_browser_that_never_finishes_holds_a_few(self, idp: FakeIdP) -> None:
        base, walks = int(time.time()), 12
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            first = await _handed_off(browser, idp, subject="ada")
            value = browser.cookies[handoff_cookie_name(first)]
            minted, _, secret = value.partition(".")
            assert abs(int(minted) - base) < 60 and len(secret) == 43
            for _ in range(walks):
                # Each earlier sign-in has been waiting for a while by the next one.
                for name in [name for name in browser.cookies if name.startswith("__Host-elspeth_sso_handoff_")]:
                    waited, _, secret = browser.cookies[name].partition(".")
                    browser.cookies.set(name, f"{int(waited) - 61}.{secret}", domain="test.local", path="/")
                last = await _handed_off(browser, idp, subject="ada")
            held = [name for name in browser.cookies if name.startswith("__Host-elspeth_sso_handoff_")]
            assert len(held) == 5
            assert handoff_cookie_name(first) not in held
            assert (await browser.post("/api/auth/sso/complete", json={"code": last})).status_code == 200


class TestTheBindingCookie:
    @staticmethod
    def _assert_attributes(cookie: SimpleCookie, name: str, *, max_age: int) -> None:
        morsel = cookie[name]
        assert name.startswith("__Host-")
        assert morsel["secure"] and morsel["httponly"]
        assert morsel["samesite"].lower() == "lax"
        assert morsel["path"] == "/" and not morsel["domain"], "what the __Host- prefix requires"
        assert morsel["max-age"] == str(max_age)

    @pytest.mark.asyncio
    async def test_it_is_set_at_the_callback_and_removed_at_completion(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            started = await _start(browser)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            callback = await browser.get("/api/auth/sso/callback", params={"code": code, "state": started.state})
            (handoff,) = _fragment_params(callback.headers["location"])["code"]
            name = handoff_cookie_name(handoff)
            complete = await browser.post("/api/auth/sso/complete", json={"code": handoff})
            assert name not in browser.cookies, "a browser that applies the answer no longer holds it"

        assert complete.status_code == 200, complete.text
        binding = _set_cookie(callback)[name].value
        assert len(binding.partition(".")[2]) == 43, "sized as a credential, like the code"
        self._assert_attributes(_set_cookie(callback), name, max_age=HANDOFF_TTL_SECONDS)
        assert _set_cookie(complete)[name].value == ""
        self._assert_attributes(_set_cookie(complete), name, max_age=0)
        assert handoff not in name and binding not in callback.headers["location"]

    @pytest.mark.asyncio
    async def test_a_refused_callback_sets_none(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as browser:
            await _start(browser)
            refused = await browser.get("/api/auth/sso/callback", params={"code": "c", "state": "other"})
        assert list(_set_cookie(refused)) == [COOKIE_NAME]

    @pytest.mark.asyncio
    async def test_a_refused_completion_removes_it(self, idp: FakeIdP) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine(), access_state="pending")))) as browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            refused = await browser.post("/api/auth/sso/complete", json={"code": handoff})
        assert refused.status_code == 401
        self._assert_attributes(_set_cookie(refused), handoff_cookie_name(handoff), max_age=0)

    @pytest.mark.asyncio
    async def test_neither_half_of_a_sign_in_reaches_the_trail_an_answer_or_the_log(
        self, idp: FakeIdP, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
    ) -> None:
        caplog.set_level("DEBUG")
        recorder = _RecordingRecorder()
        app = _app(sso=_runtime(idp, _Substrate(_engine())), recorder=recorder)
        async with _client(app) as browser, _client(app) as other_browser:
            handoff = await _handed_off(browser, idp, subject="ada")
            binding = browser.cookies[handoff_cookie_name(handoff)]
            elsewhere = await other_browser.post("/api/auth/sso/complete", json={"code": handoff})
            complete = await browser.post("/api/auth/sso/complete", json={"code": handoff})
        assert (elsewhere.status_code, complete.status_code) == (401, 200)
        printed = capsys.readouterr()
        for secret in (handoff, binding):
            assert secret not in repr(recorder.rows)
            assert secret not in elsewhere.text + complete.text
            assert secret not in caplog.text + printed.out + printed.err


class TestCompleteShape:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [{}, {"code": ""}, {"code": "x" * 129}, {"code": 1}, {"code": "x", "extra": 1}],
        ids=["missing", "empty", "too-long", "int", "extra-field"],
    )
    async def test_a_malformed_body_is_refused_at_the_boundary(self, idp: FakeIdP, body: dict[str, Any]) -> None:
        async with _client(_app(sso=_runtime(idp, _Substrate(_engine())))) as client:
            response = await client.post("/api/auth/sso/complete", json=body)
        assert response.status_code == 422


# ==========================================================================
# The callback when its refusal audit cannot be admitted.
# ==========================================================================


def _production_admission_handlers(tmp_path: Path) -> dict[type[Exception], Any]:
    """The application's own handlers for the admission refusal and ``OSError``.

    This file's harness mounts the auth router alone, so the app-level
    handlers that decide the wire status of an exception the route lets
    propagate are absent. They are taken from a real ``create_app`` rather
    than restated, so the status asserted below is the one production gives.
    """
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        composer_boot_probe_enabled=False,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )
    with ExitStack() as cleanup:
        app = create_app(settings, process_watchdog_factory=OwnedTestProcessWatchdog)
        cleanup.callback(app.state._auth_audit_finalizer)
        cleanup.callback(app.state._session_engine_finalizer)
        cleanup.callback(app.state.readiness_probe_runner.close)
        # Whatever the application registers for these two classes, and
        # nothing it does not: without the exact-class handler the refusal
        # falls through to ``OSError``'s, as it did before that handler existed.
        return {cls: handler for cls, handler in app.exception_handlers.items() if cls in (AsyncWorkerAdmissionTimeoutError, OSError)}


def _audit_outstanding() -> int:
    with async_workers._AUTH_AUDIT_WORKERS.lock:
        return async_workers._AUTH_AUDIT_WORKERS.outstanding


@asynccontextmanager
async def _saturated_auth_audit_pool() -> AsyncIterator[None]:
    """Hold every admission slot of the reserved auth-audit pool for the block.

    The same shape as ``saturated_worker_pool``: real submissions blocked on
    an event, so the next audit goes through the real admission wait and is
    refused for real. The release is unconditional; the pool is process-wide.
    """
    released = threading.Event()
    fillers = [
        asyncio.create_task(async_workers.run_auth_audit_in_worker(released.wait))
        for _ in range(async_workers.AUTH_AUDIT_ADMISSION_CAPACITY)
    ]
    try:
        async with asyncio.timeout(60):
            while _audit_outstanding() < async_workers.AUTH_AUDIT_ADMISSION_CAPACITY:
                await asyncio.sleep(0.01)
        yield
    finally:
        released.set()
        await asyncio.gather(*fillers)


def _handoff_rows(engine: Engine) -> int:
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(sso_handoffs_table)).scalar_one()


class TestCallbackRefusalAuditNotAdmitted:
    """The callback's refusal audit is refused, so the route answers 503 and claims nothing.

    ``sso_callback`` audits a failed walk through the reserved auth-audit
    pool and lets a refusal of that write propagate rather than claim an
    audited refusal it could not record. The application answers that
    propagated refusal with 503 ``database_unavailable``. A retryable status
    is only honest if nothing on this side was spent before the refusal: the
    walk lives in the transaction cookie, which the refused response leaves
    in place, and no identity, login row, handoff or token exists.

    Each refused call costs the shipped ``ADMISSION_WAIT_SECONDS`` per pool.
    """

    _REQUEST_ID = "sso-callback-refusal-1"

    def _expected_body(self) -> dict[str, str]:
        return {
            "detail": "Database is currently unavailable. Please retry in a moment.",
            "error_type": "database_unavailable",
            "request_id": self._REQUEST_ID,
        }

    def _app(self, tmp_path: Path, idp: FakeIdP, substrate: _Substrate, recorder: _RecordingRecorder) -> FastAPI:
        app = _app(sso=_runtime(idp, substrate), recorder=recorder)
        for cls, handler in _production_admission_handlers(tmp_path).items():
            app.add_exception_handler(cls, handler)
        return app

    @pytest.mark.asyncio
    async def test_an_idp_error_with_its_audit_refused_is_503_and_a_retry_is_audited(self, tmp_path: Path, idp: FakeIdP) -> None:
        """Before the code: the IdP's own error, with the auth-audit pool full."""
        substrate = _Substrate(_engine())
        recorder = _RecordingRecorder()
        async with _client(self._app(tmp_path, idp, substrate, recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            params = {"error": "access_denied", "state": started.state}
            async with _saturated_auth_audit_pool():
                refused = await client.get("/api/auth/sso/callback", params=params, headers={"X-Request-ID": self._REQUEST_ID})
            rows_after_refusal = list(recorder.rows)
            handoffs_after_refusal = _handoff_rows(substrate.engine)
            # The pool has drained; the same browser retries the same callback.
            retried = await client.get("/api/auth/sso/callback", params=params)

        assert refused.status_code == 503, refused.text
        assert refused.json() == self._expected_body()
        assert "set-cookie" not in refused.headers, "the refused response must leave the walk's cookie in place"
        assert rows_after_refusal == [], "nothing was audited, so nothing may be claimed"
        assert handoffs_after_refusal == 0
        assert substrate.identities == {}

        assert retried.status_code == 302
        (row,) = recorder.of("auth_failure")
        assert (row["failure_stage"], row["exception_class"]) == ("sso_callback", "SsoIdpError")
        assert _fragment_params(retried.headers["location"]) == {"error": [row["failure_category"]]}
        assert _handoff_rows(substrate.engine) == 0

    @pytest.mark.asyncio
    async def test_a_redeemed_code_with_both_pools_full_is_503_and_its_retry_fails_cleanly(self, tmp_path: Path, idp: FakeIdP) -> None:
        """After the code: the token exchange succeeds, then both pools refuse.

        The shared pool refuses ``finish_login`` before the upsert, which the
        service turns into ``AuthProviderUnavailable``; the auth-audit pool
        then refuses that refusal's audit. The IdP has spent the code, so a
        retry of the same callback is refused by the IdP and audited, and
        still mints nothing.
        """
        substrate = _Substrate(_engine())
        recorder = _RecordingRecorder()
        async with _client(self._app(tmp_path, idp, substrate, recorder)) as client:
            started = await _start(client)
            _present_cookie(client, started.cookie_value)
            code = idp.authorize(nonce=started.nonce, subject="ada")
            params = {"code": code, "state": started.state}
            async with saturated_worker_pool(), _saturated_auth_audit_pool():
                refused = await client.get("/api/auth/sso/callback", params=params, headers={"X-Request-ID": self._REQUEST_ID})
            code_redeemed_by_the_refused_call = idp.codes[code].redeemed
            rows_after_refusal = list(recorder.rows)
            handoffs_after_refusal = _handoff_rows(substrate.engine)
            identities_after_refusal = dict(substrate.identities)
            retried = await client.get("/api/auth/sso/callback", params=params)

        assert code_redeemed_by_the_refused_call, "the refusal must land after the token exchange for this case"
        assert refused.status_code == 503, refused.text
        assert refused.json() == self._expected_body()
        assert "set-cookie" not in refused.headers, "the refused response must leave the walk's cookie in place"
        assert rows_after_refusal == [], "nothing was audited, so nothing may be claimed"
        assert handoffs_after_refusal == 0
        assert identities_after_refusal == {}

        assert retried.status_code == 302
        (row,) = recorder.of("auth_failure")
        assert (row["failure_stage"], row["exception_class"]) == ("sso_callback", "SsoTokenExchangeFailed")
        assert _fragment_params(retried.headers["location"]) == {"error": [row["failure_category"]]}
        # Across both attempts: no identity, no login row, no handoff, no token.
        assert substrate.identities == {}
        assert recorder.of("login_success") == []
        assert recorder.of("token_issued") == []
        assert _handoff_rows(substrate.engine) == 0
