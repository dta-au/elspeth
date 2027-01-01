"""Provider-free controls for physical dispatch accounting in the live battery."""

from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from scripts.composer_acceptance.budget import ProviderBudget, ProviderBudgetExceeded, observe_provider_requests

from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPResponseBodyRefused


def test_sync_async_dispatches_share_budget_and_preserve_bytes(tmp_path: Path) -> None:
    observed = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed.append(request.content)
        return httpx.Response(200, json={"id": "request-1", "model": "test-model", "provider": "test-route", "usage": {"cost": 0.25}})

    budget = ProviderBudget(tmp_path / "ledger.jsonl", max_calls=2, max_cost=10)
    payload = b'{"model":"test-model","messages":[]}'
    with observe_provider_requests(budget):
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            client.post("https://openrouter.ai/api/v1/chat/completions", content=payload)

        async def second() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                await client.post("https://openrouter.ai/api/v1/chat/completions", content=payload)

        asyncio.run(second())
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(ProviderBudgetExceeded):
                client.post("https://openrouter.ai/api/v1/chat/completions", content=payload)
            client.get("https://openrouter.ai/api/v1/models")
    assert observed == [payload, payload, b""]
    events = [json.loads(line) for line in budget.path.read_text().splitlines()]
    assert [(row["ordinal"], row["transport"]) for row in events if row["event"] == "dispatch"] == [(1, "sync"), (2, "async")]
    assert budget.calls == 2
    assert budget.cost == 0.5
    assert budget.unpriced == 0
    restored = ProviderBudget(tmp_path / "ledger.jsonl", max_calls=2, max_cost=10)
    assert (restored.calls, restored.cost, restored.unpriced) == (2, 0.5, 0)


def test_cost_stop_is_after_response_and_records_overshoot(tmp_path: Path) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl", max_calls=10, max_cost=1)
    first = budget.reserve()
    budget.finish(first, payload={"usage": {"cost": 1.2}}, status=200, error=None)
    with pytest.raises(ProviderBudgetExceeded):
        budget.reserve()
    last = json.loads(budget.path.read_text().splitlines()[-1])
    assert last["cost_overshoot"] == pytest.approx(0.2)
    assert budget.calls == 1


def test_unpriced_failures_still_consume_physical_calls(tmp_path: Path) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl", max_calls=1)
    first = budget.reserve()
    budget.finish(first, payload=None, status=503, error="HTTPStatusError")
    assert budget.unpriced == 1
    with pytest.raises(ProviderBudgetExceeded):
        budget.reserve()
    restored = ProviderBudget(budget.path, max_calls=1)
    assert restored.unpriced == 1


class _SingleUseBody(httpx.SyncByteStream):
    def __init__(self, chunks: Iterator[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        return self.chunks


def _runtime_response(budget: ProviderBudget, chunks: Iterator[bytes], *, limit: int, encoding: str = "identity") -> httpx.Response:
    def respond(request: httpx.Request) -> httpx.Response:
        assert (budget.calls, budget.unpriced) == (1, 1)
        return httpx.Response(200, headers={"content-encoding": encoding}, stream=_SingleUseBody(chunks), request=request)

    audited = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        execution=Mock(spec=CallRecorder),
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda _event: None,
        max_response_body_bytes=limit,
    )
    with closing(audited), httpx.Client(transport=httpx.MockTransport(respond)) as client, observe_provider_requests(budget):
        return audited._request_with_optional_body_cap(client, "POST", "https://openrouter.ai/api/v1/chat/completions", headers={}, json={})


def _assert_single_result(budget: ProviderBudget, cost: float | None) -> None:
    dispatch, result = [json.loads(line) for line in budget.path.read_text().splitlines()]
    assert (dispatch["event"], result["event"]) == ("dispatch", "result")
    assert dispatch["ordinal"] == result["ordinal"] == budget.calls == 1
    assert result["cost"] == cost
    assert budget.cost == (cost if cost is not None else 0.0)
    assert result["unpriced_calls"] == budget.unpriced == int(cost is None)


@pytest.mark.parametrize("cost", [0.25, None], ids=["priced", "missing-cost"])
def test_meter_preserves_single_use_runtime_response(tmp_path: Path, cost: float | None) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl")
    body = json.dumps({"id": "runtime-1", "usage": {} if cost is None else {"cost": cost}}).encode()
    encoded = gzip.compress(body, mtime=0)
    response = _runtime_response(budget, iter([encoded[:12], encoded[12:]]), limit=len(body), encoding="gzip")
    assert response.content == body
    _assert_single_result(budget, cost)


def test_meter_leaves_early_body_refusal_to_runtime(tmp_path: Path) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl")

    def chunks() -> Iterator[bytes]:
        yield b'{"usage":{"cost":0.25}}'
        pytest.fail("Read past the runtime body limit")

    with pytest.raises(HTTPResponseBodyRefused) as refused:
        _runtime_response(budget, chunks(), limit=8)
    assert refused.value.reason is ResponseRefusedReason.SIZE_LIMIT
    _assert_single_result(budget, None)


def test_meter_records_interrupted_runtime_body_once(tmp_path: Path) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl")

    def chunks() -> Iterator[bytes]:
        yield b'{"usage":{"cost":0.25}}'
        raise httpx.ReadError("interrupted runtime response")

    with pytest.raises(httpx.ReadError, match="interrupted runtime response"):
        _runtime_response(budget, chunks(), limit=128)
    _assert_single_result(budget, None)


@pytest.mark.parametrize("consume", [True, False], ids=["reread", "abandoned"])
def test_stream_price_waits_for_httpx_consumer(tmp_path: Path, consume: bool) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl")
    body = b'{"usage":{"cost":0.25}}'

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SingleUseBody(iter([body])), request=request)

    with (
        observe_provider_requests(budget),
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        client.stream("POST", "https://openrouter.ai/api/v1/chat/completions") as response,
    ):
        assert not response.is_stream_consumed
        assert budget.unpriced == 1
        if consume:
            assert response.read() == body
            assert response.read() == body
            assert budget.cost == 0.25
    _assert_single_result(budget, 0.25 if consume else None)


def test_async_stream_price_waits_for_httpx_consumer(tmp_path: Path) -> None:
    budget = ProviderBudget(tmp_path / "ledger.jsonl")
    body = b'{"usage":{"cost":0.25}}'

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(body), request=request)

    async def consume() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
            client.stream("POST", "https://openrouter.ai/api/v1/chat/completions") as response,
        ):
            assert not response.is_stream_consumed
            assert budget.unpriced == 1
            assert await response.aread() == body
            assert await response.aread() == body
            assert budget.cost == 0.25

    with observe_provider_requests(budget):
        asyncio.run(consume())
    _assert_single_result(budget, 0.25)
