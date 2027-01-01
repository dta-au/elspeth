"""Real app over HTTP; only the provider seams (composer and advisor verdict) are scripted."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

import elspeth.web.app as web_app
from elspeth.web.composer.service import ComposerAvailability
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.test_secret_reference_scope_routes import (
    _PROFILE_SECRET,
    _settings,
    _skip_catalog_prime,
)
from tests.unit.web.sessions.routes.composer.test_automatic_decisions_in_a_turn import (
    _install_advisor,
)


class PlannerProvider:
    def __init__(s):
        s.q = []
        s.seen = []

    def load(s, *r):
        s.q = list(r)

    async def __call__(s, *, messages, tools=None, **kw):
        s.seen.append((messages, tools))
        if not s.q:
            raise AssertionError("unexpected primary call")
        r = s.q.pop(0)
        return r(messages) if callable(r) else r


def _mr(content, tcs):
    import litellm

    m = {"role": "assistant", "content": content}
    if tcs:
        m["tool_calls"] = tcs
    return litellm.ModelResponse(
        id=f"r-{uuid4()}",
        model="test/planner",
        choices=[{"message": m, "finish_reason": "tool_calls" if tcs else "stop"}],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0001},
    )


def calls(*cs, content=None):
    return _mr(
        content,
        [
            {
                "id": f"c-{uuid4()}",
                "type": "function",
                "function": {"name": n, "arguments": a if isinstance(a, str) else json.dumps(a)},
            }
            for n, a in cs
        ],
    )


def text(t):
    return _mr(t, None)


class PlannerSession:
    def __init__(s, app, client, headers, prov, wd):
        s.app, s.c, s.h, s.prov, s.wd = app, client, headers, prov, wd
        s.sid = None
        s.page = None
        s.told = []

    async def new(s, title="Journey"):
        r = await s.c.post("/api/sessions", headers=s.h, json={"title": title})
        assert r.status_code == 201, r.text
        s.sid = r.json()["id"]
        s.page = None
        return s

    async def r(s, m, p, **k):
        p = f"/api/sessions/{s.sid}{p}"
        x = await s.c.request(m, p, headers=s.h, **k)
        return x.status_code, x.json()

    async def upload(s, name, data, mime="text/csv"):
        st, b = await s.r("POST", "/blobs", files={"file": (name, data, mime)})
        assert st == 201, b
        return b

    async def head(s):
        status, state = await s.r("GET", "/state")
        assert status == 200
        return state

    async def send(s, msg, *script, state="page"):
        s.prov.load(*script)
        s.prov.seen = []
        op = str(uuid4())
        st, b = await s.r(
            "POST",
            "/messages",
            json={
                "content": msg,
                "operation_id": op,
                "state_id": (s.page["id"] if s.page else None) if state == "page" else state,
            },
        )
        if st != 202:
            return SimpleNamespace(st=st, body=b, op=op)
        return await s.settle(op)

    async def settle(s, op):
        for _ in range(6000):
            st, b = await s.r("GET", f"/operations/{op}")
            assert st == 200, b
            if b["status"] in ("completed", "failed", "cancelled"):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("operation never reached a terminal state")
        # The result can be visible while its worker is still releasing the lease.
        await drain(s.app, op)

        if b["status"] == "completed" and b["result"]["state"] is not None:
            s.page = b["result"]["state"]
        return SimpleNamespace(st=b["status"], body=b, op=op)


async def drain(app, op=None):
    worker = app.state.composer_async_worker
    jobs = [job for (_, oid), job in worker._jobs.items() if op is None or oid == op]
    if jobs:
        # Registered after _job_finished, so its bookkeeping is visible on return.
        _, pending = await asyncio.wait(jobs, timeout=90)
        assert not pending, "worker did not release its job after publication"
        for job in jobs:
            job.result()
    for key, work in worker._required_coordinators.items():
        if op is None or key[1] == op:
            work.assert_completed()
    assert not worker._unsettled_owners, list(worker._unsettled_owners)


@asynccontextmanager
async def managed_app(app):
    # Let ASGI perform normal shutdown even when a judge is red. Preserve both errors.
    failures = []
    try:
        async with LifespanManager(app, startup_timeout=60, shutdown_timeout=60):
            try:
                yield
            except BaseException as exc:
                failures.append(exc)
            try:
                await drain(app)
            except BaseException as exc:
                failures.append(exc)
    except BaseException as exc:
        failures.append(exc)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("Test and application failures", failures)


@asynccontextmanager
async def world(tmp_path, monkeypatch, mode=None, *, settings=None):
    wd = tmp_path / "work"
    monkeypatch.setattr(web_app, "_boot_prime_openrouter_catalog", _skip_catalog_prime)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "journey-fingerprint")
    monkeypatch.setenv(_PROFILE_SECRET, "fixture-provider-material")
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **k: ComposerAvailability(available=True, provider="test", model=k["model"]),
    )
    prov = PlannerProvider()
    monkeypatch.setattr("litellm.acompletion", prov)
    st = _settings(wd).model_copy(
        update={
            "composer_prompt_guard_mode": "debug-when-unconfigured",
            "composer_rate_limit_per_minute": 1000,
            "llm_profiles": type(_settings(wd))
            .model_validate(
                {
                    **_settings(wd).model_dump(),
                    "llm_profiles": {
                        "task-role": {
                            "provider": "bedrock",
                            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                            "temperature": 0.0,
                        }
                    },
                    "default_llm_profile": "task-role",
                }
            )
            .llm_profiles,
            "default_llm_profile": "task-role",
            **(settings or {}),
        }
    )
    app = web_app.create_app(settings=st)
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    async with (
        managed_app(app),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        assert login.status_code == 200, login.text
        s = PlannerSession(app, client, {"Authorization": f"Bearer {login.json()['access_token']}"}, prov, wd)

        _install_advisor(SimpleNamespace(service=app.state.session_service, composer=app.state.composer_service, app=app), monkeypatch)
        await s.new()
        if mode:
            st_, b = await s.r("PATCH", "/composer/preferences", json={"trust_mode": mode, "density_default": "medium"})
            assert st_ == 200, b
        yield s


CSV = b"id,text,amount\n1,good thing,600\n2,bad thing,100\n3,so so,700\n"


def pipeline(blob, sid):
    return {
        "source": {
            "plugin": "csv",
            "on_success": "rows",
            "blob_id": blob,
            "options": {"schema": {"mode": "fixed", "fields": ["id: int", "text: str", "amount: int"]}},
            "on_validation_failure": "discard",
        },
        "nodes": [
            {
                "id": "rate",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "rated",
                "on_error": "discard",
                "options": {
                    "profile": "task-role",
                    "system_prompt": "Answer with one word.",
                    "prompt_template": "Rate the mood of: {{ row.text }}",
                    "response_field": "mood",
                    "required_input_fields": ["text"],
                    "schema": {"mode": "observed"},
                },
            },
            {
                "id": "split",
                "node_type": "gate",
                "input": "rated",
                "on_error": "discard",
                "condition": "row['amount'] > 500",
                "routes": {"true": "high", "false": "low"},
            },
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": n,
                "plugin": "json",
                "options": {
                    "path": f"outputs/{sid}/{n}.jsonl",
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
            for n in ("high", "low")
        ],
        "metadata": {"name": "Moods", "description": "Rate and split."},
    }


MODES = ["auto_commit", "explicit_approve"]
WISH = "Rate the mood of each row and split by amount at 500"


def emit(draft):
    return calls(("emit_pipeline_proposal", {"pipeline": draft}))


def request(messages):
    return json.loads(messages[2]["content"])


async def listing(s):
    status, rows = await s.r("GET", "/proposals")
    assert status == 200
    return rows


async def waiting(s):
    """The actionable list can be smaller than the set of undecided audit rows."""
    status, rows = await s.r("GET", "/proposals", params={"status": "pending"})
    assert status == 200
    return rows


async def begin(s, extra=0, *, base=None):
    blob = (await s.upload("rows.csv", CSV))["id"]
    draft = pipeline(blob, s.sid)
    draft["metadata"]["description"] += "x" * extra
    r = await s.send(WISH, emit(draft))
    assert r.st == "completed" and len(s.prov.seen) == 1
    [old] = await listing(s)
    assert [p["id"] for p in await waiting(s)] == [old["id"]]
    assert old["status"] == "pending" and await s.head() == base
    assert old["base_state_id"] == (base["id"] if base is not None else None)
    return old, blob


async def accept(s, row):
    return await s.r("POST", f"/proposals/{row['id']}/accept", json={"draft_hash": row["pipeline_metadata"]["draft_hash"]})
