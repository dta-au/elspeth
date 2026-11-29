"""Shared Prompt Shields simulation, fenced owners and audit reads for prompt guard reuse tests.

The ``guard_sessions`` fixture in ``tests/unit/web/composer/conftest.py`` builds
its owners with :func:`guard_session_scope`; test modules import the doubles
from here, so no test module is loaded as a plugin of another.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import select

from elspeth.contracts.prompt_guard import PromptGuardContentPart
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.prompt_guard import PromptGuardMount, enforce_prompt_guard
from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
from elspeth.web.composer.provider_quota import ProviderCallCustody, ProviderInvocationFamily, ProviderInvocationOwner
from elspeth.web.prompt_guard_config import PromptGuardSettings
from elspeth.web.required_work import (
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkBinding,
    RequiredWorkCoordinator,
    RequiredWorkRole,
)
from elspeth.web.sessions.models import chat_messages_table
from tests.unit.web.sessions.test_token_usage_adapters import _quota_service

_MARKER = re.compile(r"EVT-\d{3}")


class _Shield:
    """HTTP-only Prompt Shields simulation recording every physical call."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.blocked_markers: set[str] = set()
        self.failure: str | None = None
        self.entered = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.payloads.append(payload)
        if self.failure == "service_error":
            return httpx.Response(500)
        if self.failure == "invalid_response":
            return httpx.Response(200, json={"unexpected": True})
        if self.failure == "timeout":
            raise httpx.ReadTimeout("simulated", request=request)
        if self.failure == "slow":
            await asyncio.sleep(0.3)
        if self.failure == "hang" or self.failure == ("hang_documents" if payload["documents"] else "hang_prompt"):
            self.entered.set()
            await asyncio.Event().wait()
        documents = payload["documents"]
        return httpx.Response(
            200,
            json={
                "userPromptAnalysis": {"attackDetected": any(marker in payload["userPrompt"] for marker in self.blocked_markers)},
                "documentsAnalysis": [
                    {"attackDetected": any(marker in document for marker in self.blocked_markers)} for document in documents
                ],
            },
        )

    def client(self, endpoint: str = "https://guard.example.test", *, timeout_seconds: float = 10.0) -> AzurePromptGuardClient:
        settings = PromptGuardSettings(endpoint=endpoint, subscription_key="fixture-guard-key", timeout_seconds=timeout_seconds)
        return AzurePromptGuardClient(settings, http_transport=httpx.MockTransport(self))

    def since(self, mark: int) -> list[dict[str, Any]]:
        return self.payloads[mark:]


def guard_session_scope(tmp_path: Any) -> Iterator[tuple[Any, Any]]:
    """Yield the engine and an owner factory; release every acquired session context afterwards."""
    engine, authority, service = _quota_service(tmp_path)
    contexts = []

    def open_owner() -> ProviderInvocationOwner:
        session = authority.create_session_with_initial_fence(
            user_id="alice", title="Guard reuse", auth_provider_type="local", owner_instance_id="owner", lease_seconds=60
        )
        context = authority.acquire(
            session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="owner", lease_seconds=60
        )
        contexts.append(context)
        coordinator = RequiredWorkCoordinator(
            RequiredWorkAuthority(RequiredAuthorityKind.SYNCHRONOUS_COMPOSE, context, invocation_id=str(uuid4()))
        )
        return ProviderInvocationOwner(service=service, required_work=RequiredWorkBinding(coordinator, 0, 0, RequiredWorkRole.TURN))

    yield engine, open_owner
    for context in contexts:
        authority.release(context)
    engine.dispose()


def _event(index: int, suffix: str = "") -> str:
    return f"EVT-{index:03d} observed field value {index}{suffix}\n"


async def _check(
    mount: PromptGuardMount,
    owner: ProviderInvocationOwner,
    *,
    texts: Iterable[str],
    user: str = "Rename the finding field.",
    role: Any = "advisor",
    mode: Any = "required",
    custody_out: list[ProviderCallCustody] | None = None,
) -> ProviderCallCustody:
    parts = tuple(PromptGuardContentPart(text) for text in texts)
    custody = owner.mint(ProviderInvocationFamily.ADVISOR)
    if custody_out is not None:
        custody_out.append(custody)
    await enforce_prompt_guard(
        mount=mount,
        mode=mode,
        role=role,
        provider_custody=custody,
        messages=[{"role": "system", "content": "TRUSTED-RUBRIC"}, {"role": "user", "content": "".join(part.text for part in parts)}],
        user_prompt=user,
        trusted_message_indexes=frozenset({0}),
        content_parts=(None, parts),
    )
    return custody


def _markers(payloads: list[dict[str, Any]]) -> list[str]:
    return sorted({marker for payload in payloads for document in payload["documents"] for marker in _MARKER.findall(document)})


def _last_check(engine: Any, custody: ProviderCallCustody) -> dict[str, Any]:
    with engine.connect() as connection:
        rows = connection.execute(
            select(chat_messages_table)
            .where(chat_messages_table.c.session_id == custody.context.fence.session_id)
            .order_by(chat_messages_table.c.sequence_no)
        ).all()
    checks = [row.tool_calls[0]["check"] for row in rows if row.tool_calls and row.tool_calls[0]["_kind"] == "prompt_guard_audit"]
    return checks[-1]
