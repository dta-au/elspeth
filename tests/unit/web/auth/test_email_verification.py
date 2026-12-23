"""An emailed link verifies an address. Signing in is the password's job."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import update

from elspeth.web.auth import local as auth_local
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import identities_table

from .conftest import build_local_auth_provider
from .test_routes import _client_for, _create_test_app, _enable_auth_audit, _read_auth_event_rows

pytestmark = pytest.mark.asyncio

ALICE = {"username": "alice", "password": "pw-alice-placeholder", "display_name": "Alice", "email": "alice@example.com"}


def _deployment(tmp_path: Path, *, admitted_at_first_sign_in: bool = False) -> FastAPI:
    """Registration by e-mail as shipped: a new account waits for an administrator."""
    provider = build_local_auth_provider(tmp_path / "auth.db", registration_open=admitted_at_first_sign_in)
    app = _create_test_app(
        provider, registration_mode="email_verified", data_dir=tmp_path, landscape_url=f"sqlite:///{tmp_path / 'audit.db'}"
    )
    _enable_auth_audit(app)
    return app


async def _emailed_token(client: AsyncClient, tmp_path: Path) -> str:
    assert (await client.post("/api/auth/register", json=ALICE)).status_code == 202
    lines = (tmp_path / "email-verifications.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["token"]


async def _open_link(client: AsyncClient, token: str) -> Response:
    return await client.post("/api/auth/verify-email", json={"token": token})


async def _sign_in(client: AsyncClient, *, username: str = "alice", password: str = ALICE["password"]) -> Response:
    return await client.post("/api/auth/login", json={"username": username, "password": password})


def _events(tmp_path: Path) -> list[tuple[str, str | None]]:
    return [(row.event_type, row.failure_category) for row in _read_auth_event_rows(f"sqlite:///{tmp_path / 'audit.db'}")]


async def test_the_answer_states_the_fact_and_carries_no_sign_in(tmp_path: Path) -> None:
    app = _deployment(tmp_path, admitted_at_first_sign_in=True)
    async with _client_for(app) as client:
        response = await _open_link(client, await _emailed_token(client, tmp_path))

        assert response.status_code == 200
        assert response.json() == {"status": "verified"}
        assert "set-cookie" not in response.headers
        assert "token_issued" not in [event for event, _ in _events(tmp_path)]

        # The person signs in with their password, from any browser.
        assert (await _sign_in(client)).status_code == 200


async def test_an_account_that_waits_for_approval_is_verified_and_stays_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_000_000]
    monkeypatch.setattr(auth_local.time, "time", lambda: now[0])
    app = _deployment(tmp_path)
    async with _client_for(app) as client:
        response = await _open_link(client, await _emailed_token(client, tmp_path))
        assert (response.status_code, response.json()) == (200, {"status": "verified"})
        assert _events(tmp_path) == []

        # Later work on the store, and a restart, leave the address verified.
        now[0] += auth_local._TOKEN_AUDIT_INTENT_GRACE_SECONDS + 1
        app.state.auth_provider = build_local_auth_provider(tmp_path / "auth.db", registration_open=False)
        account = app.state.auth_provider.read_user("alice")
        assert account is not None
        assert account.email_verified is True

        refused = await _sign_in(client)
        assert refused.status_code == 401
        assert _events(tmp_path) == [("login", "access_pending")]

        engine = create_session_engine(f"sqlite:///{tmp_path / 'identity-substrate.db'}")
        try:
            with engine.begin() as conn:
                conn.execute(update(identities_table).values(access_state="active"))
        finally:
            engine.dispose()
        assert (await _sign_in(client)).status_code == 200


async def test_a_link_works_once_and_a_second_use_changes_nothing(tmp_path: Path) -> None:
    app = _deployment(tmp_path, admitted_at_first_sign_in=True)
    async with _client_for(app) as client:
        token = await _emailed_token(client, tmp_path)
        assert (await _open_link(client, token)).status_code == 200

        again = await _open_link(client, token)
        assert again.status_code == 401
        assert "access_token" not in again.text
        assert (await _sign_in(client)).status_code == 200
    assert _events(tmp_path)[0] == ("auth_failure", "invalid_token")


async def test_an_expired_link_verifies_nothing_and_registering_again_sends_a_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000_000]
    monkeypatch.setattr(auth_local.time, "time", lambda: now[0])
    app = _deployment(tmp_path, admitted_at_first_sign_in=True)
    async with _client_for(app) as client:
        token = await _emailed_token(client, tmp_path)
        now[0] += auth_local._EMAIL_VERIFICATION_TOKEN_TTL_SECONDS + 1
        assert (await _open_link(client, token)).status_code == 401
        assert (await _sign_in(client)).status_code == 401

        renewed = await _emailed_token(client, tmp_path)
        assert renewed != token
        assert (await _open_link(client, renewed)).status_code == 200
        assert (await _sign_in(client)).status_code == 200


async def test_a_refused_sign_in_gets_one_answer_and_the_audit_row_says_why(tmp_path: Path) -> None:
    app = _deployment(tmp_path)
    async with _client_for(app) as client:
        token = await _emailed_token(client, tmp_path)
        unverified = await _sign_in(client)
        assert (await _open_link(client, token)).status_code == 200
        pending = await _sign_in(client)

        engine = create_session_engine(f"sqlite:///{tmp_path / 'identity-substrate.db'}")
        try:
            with engine.begin() as conn:
                conn.execute(update(identities_table).values(access_state="disabled"))
        finally:
            engine.dispose()
        disabled = await _sign_in(client)

        wrong_password = await _sign_in(client, password="pw-wrong-placeholder")
        nobody = await _sign_in(client, username="nobody")
    for refused in (unverified, pending, disabled, wrong_password, nobody):
        assert (refused.status_code, refused.json()) == (401, {"detail": "Invalid credentials"})
        assert set(refused.headers) == set(nobody.headers)
    assert _events(tmp_path) == [
        ("login", "email_unverified"),
        ("login", "access_pending"),
        ("login", "identity_disabled"),
        ("login", "invalid_credentials"),
        ("login", "invalid_credentials"),
    ]
