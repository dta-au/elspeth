"""A refused flow operation stops before dispatch and preserves any earlier calls."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import select

from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import calls_table, runs_table, sink_effect_attempts_table
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.core.rate_limit.limiter import RateLimiter
from elspeth.plugins.sources.power_automate import PowerAutomateSource
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionStoreWaitEnded
from tests.fixtures.power_automate import READ_URL, WRITE_URL, DurablePowerAutomateFlow, pipeline_settings
from tests.integration.plugins.test_power_automate_pipeline import invoke


@pytest.mark.parametrize("reason", ["budget", "cancelled", "store", "lease"])
@pytest.mark.parametrize(
    "sent,action",
    [((), None), (("read",), "reconcile"), (("read", "status"), "commit")],
    ids=["read", "status", "write"],
)
def test_limiter_refusal_preserves_operation_and_member_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: tuple[str, ...], action: str | None, reason: str
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "power-automate-integration-key")
    monkeypatch.setenv("POWER_AUTOMATE_READ_TRIGGER_URL", READ_URL)
    monkeypatch.setenv("POWER_AUTOMATE_WRITE_TRIGGER_URL", WRITE_URL)
    flow = DurablePowerAutomateFlow(tmp_path / "target.db", pages=[[{"record_id": "A", "result": "ok"}]])
    settings = pipeline_settings(tmp_path)
    cap = 1.5
    settings["rate_limit"] = {"enabled": True, "services": {"power_automate": {"limiter_wait_seconds": cap}}}
    if reason in ("store", "lease"):
        loss = SessionStoreWaitEnded() if reason == "store" else SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
        init = RateLimitRegistry.__init__
        granted = iter([RunCallDecision(True, None)] * len(sent))

        def count_call(service: str, limit: int) -> RunCallDecision:
            for decision in granted:
                return decision
            raise loss

        acquire = Mock(wraps=count_call)
        monkeypatch.setattr(RateLimitRegistry, "__init__", lambda registry, config: init(registry, config, counter=acquire))
        with flow.transport():
            result = invoke(tmp_path, settings)
        expected = HTTPCallError.interrupted_before_send().to_dict()
        expected["message"] = type(loss).__name__
    else:
        refusal = InterruptedError("interrupted in queue") if reason == "cancelled" else LimiterWaitExceeded("power_automate", cap)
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
        evidence = json.loads(call["error_json"])
        assert evidence == expected
        assert evidence["request_sent"] is False
        assert call["latency_ms"] is None and call["limiter_wait_ms"] >= 0.0
        assert call["response_ref"] is None and call["response_hash"] is None
    if action is None:
        assert not attempts
    else:
        (refused,) = [attempt for attempt in attempts if attempt["state"] != "returned"]
        assert (refused["action"], refused["state"], refused["latency_ms"]) == (action, "error", None)
        assert json.loads(refused["evidence_json"]) == expected


def test_shared_cap_refuses_only_the_transform_row_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "power-automate-integration-key")
    monkeypatch.setenv("POWER_AUTOMATE_READ_TRIGGER_URL", READ_URL)
    monkeypatch.setenv("POWER_AUTOMATE_WRITE_TRIGGER_URL", WRITE_URL)
    flow = DurablePowerAutomateFlow(tmp_path / "target.db", pages=[[{"record_id": "A", "result": "ok"}]])
    settings = pipeline_settings(tmp_path)
    settings["rate_limit"] = {"enabled": True, "services": {"power_automate": {"limiter_wait_seconds": 0.05}}}
    full = True
    grants = []
    observed = []
    row_limiter = None

    def count(service, rate):
        nonlocal full
        assert service == "power_automate"
        if full:
            full = False
            return RunCallDecision(False, 0.1)
        full = True
        grants.append(service)
        return RunCallDecision(True, None)

    init = RateLimitRegistry.__init__
    start_source, load = PowerAutomateSource.on_start, PowerAutomateSource.load
    start_transform, process = PassThrough.on_start, PassThrough.process

    def source_start(self, ctx):
        start_source(self, ctx)
        ctx.rate_limit_registry.get_limiter("power_automate").acquire()
        observed.append("source start")

    def transform_start(self, ctx):
        nonlocal row_limiter
        start_transform(self, ctx)
        row_limiter = ctx.rate_limit_registry.get_limiter("power_automate")
        row_limiter.acquire()
        observed.append("transform start")

    def eager_load(self, ctx):
        self._rate_limit_registry.get_limiter("power_automate").acquire()
        observed.append("eager load")
        return load(self, ctx)

    def transform(self, row, ctx):
        nonlocal full
        assert row_limiter is not None
        with pytest.raises(LimiterWaitExceeded):
            row_limiter.acquire()
        observed.append("row refused")
        full = True
        return process(self, row, ctx)

    monkeypatch.setattr(RateLimitRegistry, "__init__", lambda registry, config: init(registry, config, counter=count))
    monkeypatch.setattr(PowerAutomateSource, "on_start", source_start)
    monkeypatch.setattr(PowerAutomateSource, "load", eager_load)
    monkeypatch.setattr(PassThrough, "on_start", transform_start)
    monkeypatch.setattr(PassThrough, "process", transform)
    with flow.transport():
        result = invoke(tmp_path, settings)
    assert result.exit_code == 0, result.output
    assert observed == ["source start", "transform start", "eager load", "row refused"]
    assert len(grants) == 6
    assert [request["operation"] for request in flow.requests()] == ["read", "status", "write"]
    assert [action["data"]["record_id"] for action in flow.actions()] == ["A"]
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'landscape.db'}", create_tables=False) as db, db.engine.connect() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == "completed"
