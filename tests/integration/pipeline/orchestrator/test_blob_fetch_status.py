"""A blob fetch supplies a complete file or fails just its row."""

import hashlib
import json
import socket
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import RunStatus
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.payload_store import PayloadStore
from elspeth.core.config import RateLimitSettings, TransformSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import transform_errors_table
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.orchestrator import Orchestrator
from tests.fixtures.generation import generation_pipeline, generation_settings


@pytest.mark.parametrize("partial", [None, "plain", "gzip"], ids=["complete", "partial-first-file", "unreadable-partial"])
def test_blob_fetch_requires_complete_content(
    tmp_path: Path, landscape_db: LandscapeDB, payload_store: PayloadStore, partial: str | None
) -> None:
    settings = generation_settings(tmp_path)
    source = settings.sources["primary"]
    Path(source.options["path"]).write_text("text,url\n" + "".join(f"a{i},https://example.com/f{i}\n" for i in (1, 2, 3)))
    source.options["schema"]["fields"] = ["text: str", "url: str"]
    step = TransformSettings(
        name="step",
        plugin="blob_fetch",
        input="rows",
        on_success="output",
        on_error="discard",
        options={
            "schema": {"mode": "observed"},
            "url_field": "url",
            "allowed_content_types": ["text/csv"],
            "http": {"abuse_contact": "ops@example.com", "fetch_reason": "Fetch CSV files"},
        },
    )
    settings = settings.model_copy(update={"transforms": [step]})
    limits = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings(enabled=False)))
    full = b"a,b\n1,2\n3,4\n5,6\n"
    half = full[:8]

    def answer(request: httpx.Request) -> httpx.Response:
        assert "range" not in request.headers
        if partial and request.url.path == "/f1":
            headers = {"content-type": "text/csv", "content-range": "bytes 0-7/16"}
            if partial == "gzip":
                headers["content-encoding"] = "gzip"
                return httpx.Response(206, content=iter([half]), headers=headers)
            return httpx.Response(206, content=half, headers=headers)
        return httpx.Response(200, content=full, headers={"content-type": "text/csv"})

    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    with respx.mock() as router, patch("socket.getaddrinfo", return_value=addresses):
        route = router.get().mock(side_effect=answer)
        graph, config = generation_pipeline(settings)
        result = Orchestrator(landscape_db, rate_limit_registry=limits).run(
            config, graph=graph, payload_store=payload_store, settings=settings
        )
        assert sorted(call.request.url.path for call in route.calls) == ["/f1", "/f2", "/f3"]

    with landscape_db.engine.connect() as connection:
        errors = connection.scalars(
            select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == result.run_id)
        ).all()
    if partial:
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert (result.rows_succeeded, result.rows_failed) == (2, 1)
        [error] = errors
        reason = json.loads(error)
        assert reason["reason"] == "api_error"
        assert reason["error"] == "HTTP 206 cannot supply a blob"
        assert not payload_store.exists(hashlib.sha256(half).hexdigest())
    else:
        assert result.status is RunStatus.COMPLETED
        assert (result.rows_succeeded, result.rows_failed) == (3, 0)
        assert not errors
    rows = json.loads((tmp_path / "output.json").read_text())
    assert sorted(row["text"] for row in rows) == (["a2", "a3"] if partial else ["a1", "a2", "a3"])
    for row in rows:
        assert (row["fetch_status"], row["blob_size_bytes"]) == (200, 16)
        assert payload_store.retrieve(row["blob_ref"]) == full
