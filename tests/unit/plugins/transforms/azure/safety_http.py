"""Scripted POST responses for the two Azure safety transforms."""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock, patch

import httpx
from httpx import Client


class _RecordingHTTPXClient:
    """Record each POST and expose a fresh HTTPX stream on every attempt."""

    def __init__(self) -> None:
        self.post = Mock(spec=Client.post)
        self.closed = False

    @contextmanager
    def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[httpx.Response]:
        assert method == "POST"
        reply = self.post(url, **kwargs)
        response = httpx.Response(
            reply.status_code,
            headers=reply.headers,
            stream=httpx.ByteStream(reply.content),
            request=httpx.Request(method, url),
            extensions=reply.extensions,
        )
        try:
            yield response
        finally:
            response.close()

    def close(self) -> None:
        self.closed = True


def _patch_httpx_client() -> Generator[_RecordingHTTPXClient]:
    client = _RecordingHTTPXClient()
    with patch("elspeth.plugins.infrastructure.clients.http.deadline_bound_client", autospec=True, return_value=client):
        yield client


def _create_mock_http_response(response_data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, text=json.dumps(response_data), headers={"content-type": "application/json"})
