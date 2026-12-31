"""Azure Search skips must survive the RAG result and the persisted row verdict."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest
import respx
from sqlalchemy import select

from elspeth.contracts import CallStatus, CallType, RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, node_states_table, transform_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator
from elspeth.plugins.transforms.azure.ai_search import AzureAISearchTransform
from tests.integration.pipeline.test_row_type_violation_routing import _build_pipeline, _retrieval_options
from tests.integration.pipeline.test_terminal_call_metadata import _offline_target

_BASE = "https://93.184.216.34:443/indexes/invariant-probe/docs/"
_GOOD: dict[str, object] = {"id": "doc", "content": "usable", "@search.score": 5}


@pytest.mark.parametrize(
    ("case", "outcome"),
    (
        ("valid", "partial"),
        ("valid", "continue"),
        ("valid", "quarantine"),
        ("valid", "discard"),
        ("integer", "partial"),
        ("key", "continue"),
        ("integer", "quarantine"),
        ("key", "discard"),
        ("long", "partial"),
        ("wide", "continue"),
        ("long", "quarantine"),
        ("full", "continue"),
        ("full", "quarantine"),
    ),
)
def test_azure_skips_preserve_row_verdict_and_reasons(
    landscape_db: LandscapeDB, payload_store: FilesystemPayloadStore, case: str, outcome: str
) -> None:
    items: list[dict[str, object]] = [{"id": "doc-7"}]
    if case == "integer":
        items = [{"id": 2**53}]
    elif case == "key":
        items = [{"content": "unused", "@search.score": 5, "\ud800": 1}]
    elif case == "long":
        items = [{"id": "Ω" * 131073}]
    elif case == "wide":
        items = [{"content": "unused", "@search.score": 5, **{f"untrusted_{i}": i for i in range(513)}}]
    elif case == "full":
        items = [{"id": f"{i:03}" + "x" * 251, "@search.score": 5, "content": 1.2} for i in range(100)]
    expected = len(items)
    if outcome == "partial":
        items.append(_GOOD)
    body = json.dumps({"value": items}, separators=(",", ":")).encode()
    error = outcome in ("quarantine", "discard")
    transform = AzureAISearchTransform(_retrieval_options(top_k=100, on_no_results="quarantine" if error else "continue"))
    sinks, graph, settings, config = _build_pipeline(
        transform, {"question": "test"}, on_error="discard" if outcome == "discard" else "quarantine"
    )
    with (
        patch("elspeth.plugins.infrastructure.clients.retrieval.azure_search.validate_url_for_ssrf", side_effect=_offline_target),
        respx.mock(assert_all_called=False) as router,
    ):
        router.get(_BASE + "$count?api-version=2024-07-01").respond(200, text="1000")
        search = router.post(_BASE + "search?api-version=2024-07-01").mock(
            return_value=httpx.Response(200, content=body, headers={"Content-Type": "application/json"})
        )
        run = Orchestrator(landscape_db).run(config, graph=graph, settings=settings, payload_store=payload_store)
    assert search.call_count == 1 and json.loads(search.calls[0].request.content)["top"] == 100
    expected_status = {"discard": RunStatus.COMPLETED_WITH_FAILURES, "quarantine": RunStatus.FAILED}
    assert run.status is expected_status.get(outcome, RunStatus.COMPLETED)
    assert run.rows_failed == int(error) and run.rows_processed == 1
    assert len(sinks["quarantine"].results) == int(outcome == "quarantine")
    if not error:
        (row,) = sinks["output"].results
        assert row["kb__rag_count"] == int(outcome == "partial")
    with landscape_db.engine.connect() as conn:
        (call,) = conn.execute(select(calls_table).where(calls_table.c.state_id.is_not(None))).all()
        assert (call.call_type, call.status) == (CallType.HTTP.value, CallStatus.SUCCESS.value)
        if error:
            text = conn.execute(select(transform_errors_table.c.error_details_json)).scalar_one()
            metadata = json.loads(text)
            assert metadata["reason"] == "no_results"
        else:
            text = conn.execute(
                select(node_states_table.c.success_reason_json).where(node_states_table.c.state_id == call.state_id)
            ).scalar_one()
            metadata = json.loads(text)["metadata"]
    assert metadata["skipped_count"] == expected
    reasons = metadata["skipped_reasons"]
    if case == "full":
        assert reasons == [{"reason": "invalid_content_type", "type": "float", "id": item["id"]} for item in items]
    else:
        assert reasons == [
            {
                "valid": {"reason": "missing_score", "id": "doc-7"},
                "integer": {"reason": "missing_score", "id_status": "invalid"},
                "long": {"reason": "missing_score", "id_status": "oversize"},
                "wide": {"reason": "missing_id", "key_count": 515},
                "key": {"reason": "missing_id", "key_count": 3},
            }[case]
        ]
    assert len(text.encode()) < 32 * 1024
