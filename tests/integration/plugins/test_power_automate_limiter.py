"""A refused flow operation stops before dispatch and preserves any earlier calls."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, sink_effect_attempts_table
from elspeth.core.rate_limit.limiter import RateLimiter
from tests.fixtures.power_automate import READ_URL, WRITE_URL, DurablePowerAutomateFlow, pipeline_settings
from tests.integration.plugins.test_power_automate_pipeline import invoke


@pytest.mark.parametrize("cancelled", [False, True], ids=["budget", "cancelled"])
@pytest.mark.parametrize(
    "sent,action",
    [((), None), (("read",), "reconcile"), (("read", "status"), "commit")],
    ids=["read", "status", "write"],
)
def test_limiter_refusal_preserves_operation_and_member_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: tuple[str, ...], action: str | None, cancelled: bool
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "power-automate-integration-key")
    monkeypatch.setenv("POWER_AUTOMATE_READ_TRIGGER_URL", READ_URL)
    monkeypatch.setenv("POWER_AUTOMATE_WRITE_TRIGGER_URL", WRITE_URL)
    flow = DurablePowerAutomateFlow(tmp_path / "target.db", pages=[[{"record_id": "A", "result": "ok"}]])
    settings = pipeline_settings(tmp_path)
    cap = 1.5
    settings["rate_limit"] = {"enabled": True, "services": {"power_automate": {"limiter_wait_seconds": cap}}}
    refusal = InterruptedError("interrupted in queue") if cancelled else LimiterWaitExceeded("power_automate", cap)
    expected = HTTPCallError.interrupted_before_send().to_dict() if isinstance(refusal, InterruptedError) else refusal.to_audit_dict()
    with flow.transport(), patch.object(RateLimiter, "acquire", autospec=True, side_effect=[None] * len(sent) + [refusal]) as acquire:
        result = invoke(tmp_path, settings)
    assert result.exit_code != 0
    assert acquire.call_count == len(sent) + 1
    assert tuple(request["operation"] for request in flow.requests()) == sent
    assert not flow.actions()
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.connect() as conn:
        calls = conn.execute(select(calls_table)).mappings().all()
        attempts = conn.execute(select(sink_effect_attempts_table)).mappings().all()
    failures = [call for call in calls if call["status"] == "error"]
    # The source has just the HTTP call. Member dispatches also have a semantic call.
    assert len(failures) == (1 if action is None else 2)
    assert len({call["operation_id"] for call in failures}) == 1
    assert len({call["limiter_wait_ms"] for call in failures}) == 1
    for call in failures:
        assert json.loads(call["error_json"]) == expected
        assert call["latency_ms"] is None and call["limiter_wait_ms"] >= 0.0
        assert call["response_ref"] is None and call["response_hash"] is None
    if action is None:
        assert not attempts
    else:
        (refused,) = [attempt for attempt in attempts if attempt["state"] != "returned"]
        assert (refused["action"], refused["state"], refused["latency_ms"]) == (action, "error", None)
        assert json.loads(refused["evidence_json"]) == expected
