"""State and operation calls remain visible while their outcome is unknown."""

import csv
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.call_data import LLMCallError, RawCallPayload
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.enums import CallEffect, RunMode, RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.token_usage import TokenUsage
from elspeth.core.audit_export_verifier import MappingAuditExportVerificationKeyResolver, verify_audit_export
from elspeth.core.landscape.export_read_model import open_export_read_transaction
from elspeth.core.landscape.exporter import LandscapeExporter, RecorderFactoryExportReadModel
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.lineage import explain
from elspeth.core.landscape.lineage_text import LineageTextFormatter
from elspeth.core.landscape.schema import calls_table
from elspeth.core.landscape.verification_reads import iter_verification_decisions_for_run
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.mcp.analyzers.diagnostics import diagnose, get_failure_context, get_recent_activity
from elspeth.mcp.analyzers.queries import explain_token, get_calls, get_operation_calls
from elspeth.mcp.analyzers.reports import get_llm_usage_report
from elspeth.web.composer.tutorial_service import _count_calls_for_run
from elspeth.web.execution.diagnostics import load_run_diagnostics_from_db
from elspeth.web.execution.service import _run_token_usage_entries
from elspeth.web.sessions.audit_story_service import AuditStoryService
from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run
from tests.unit.core.landscape.test_call_mode_persistence import _record, _two_runs
from tests.unit.core.landscape.test_call_recording import _claim_state, _setup_with_operation
from tests.unit.plugins.sinks.test_audit_export_bundle_effects import COMPLETED_AT, _prepare, _snapshot, _stage


@pytest.fixture
def mixed_calls() -> Iterator[tuple[RecorderFactory, str, str]]:
    db, factory, state_id, operation_id = _setup_with_operation()
    with closing(db):
        leader = leader_coordination_token(factory, "run-1")
        work = _claim_state(factory, state_id, member_token=leader.membership)
        for index, status in enumerate((CallStatus.SUCCESS, CallStatus.ERROR)):
            latency = (2.0, 4.0)[index]
            response = RawCallPayload({"content": "done"}) if status is CallStatus.SUCCESS else None
            error = LLMCallError("TimeoutError", "timeout", True, category="network") if status is CallStatus.ERROR else None
            factory.execution.record_call(
                state_id,
                index,
                CallType.LLM,
                status,
                RawCallPayload({}),
                response_data=response,
                error=error,
                latency_ms=latency,
                member_token=leader.membership,
                work_item=work,
            )
            factory.execution.record_operation_call(
                operation_id,
                CallType.LLM,
                status,
                RawCallPayload({}),
                response_data=response,
                error=error,
                latency_ms=latency,
                coordination_token=leader,
            )
        factory.execution.begin_call(
            state_id=state_id,
            member_token=leader.membership,
            work_item=work,
            call_index=2,
            call_type=CallType.LLM,
            effect_class=CallEffect.PAID,
            request_data=RawCallPayload({}),
        )
        factory.execution.begin_call(
            operation_id=operation_id,
            coordination_token=leader,
            call_index=2,
            call_type=CallType.LLM,
            effect_class=CallEffect.PAID,
            request_data=RawCallPayload({}),
        )
        yield factory, state_id, operation_id


def test_token_ledger_skips_sent_for_run_and_single_lookup(mixed_calls) -> None:
    factory, state_id, operation_id = mixed_calls
    db = factory._db
    entries = _run_token_usage_entries(db, landscape_run_id="run-1")
    assert len(entries) == 4
    for calls in (factory.query.get_calls(state_id), factory.execution.get_operation_calls(operation_id)):
        assert _run_token_usage_entries(db, landscape_run_id="run-1", call_id=calls[2].call_id) == ()
        for call in calls[:2]:
            (entry,) = _run_token_usage_entries(db, landscape_run_id="run-1", call_id=call.call_id)
            assert entry.recorded_at == call.settled_at.replace(tzinfo=UTC)
            assert entry in entries


def test_token_ledger_attributes_usage_once_on_outcome_day(mixed_calls) -> None:
    factory, _, operation_id = mixed_calls
    admitted = datetime(2026, 12, 1, 23, 59, tzinfo=UTC)
    finished = admitted + timedelta(minutes=2)
    pending = factory.execution.begin_call(
        operation_id=operation_id,
        coordination_token=leader_coordination_token(factory, "run-1"),
        call_index=3,
        call_type=CallType.LLM,
        effect_class=CallEffect.PAID,
        request_data=RawCallPayload({}),
        created_at=admitted,
    )
    assert len(_run_token_usage_entries(factory._db, landscape_run_id="run-1")) == 4
    call = pending.settle(
        status=CallStatus.SUCCESS, response_data=RawCallPayload({}), token_usage=TokenUsage.known(10, 4), settled_at=finished
    )
    entries = _run_token_usage_entries(factory._db, landscape_run_id="run-1")
    (entry,) = [item for item in entries if item.call_id == call.call_id]
    assert (entry.prompt_tokens, entry.completion_tokens, entry.recorded_at) == (10, 4, finished)
    assert _run_token_usage_entries(factory._db, landscape_run_id="run-1", call_id=call.call_id) == (entry,)


def test_terminal_count_and_audit_story_include_only_outcomes(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    run = factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-1"))
    assert run.llm_call_count == 4
    story = AuditStoryService(factory._db).get_run_audit_story("run-1", public_run_id="public", session_id="session")
    assert story.llm_call_count == 4


def test_tutorial_live_count_includes_only_outcomes(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    with factory._db.read_only_connection() as conn:
        assert _count_calls_for_run(conn, "run-1") == 4


def test_mcp_usage_counts_sent_separately(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    report = get_llm_usage_report(factory._db, factory, "run-1")
    assert report["call_types"] == {"llm": 6}
    assert report["llm_summary"]["total_calls"] == 6
    assert report["llm_summary"]["avg_latency_ms"] == 3.0
    assert set(report["by_plugin"]) == {"transform", "csv"}
    for stats in report["by_plugin"].values():
        assert stats["total_calls"] == 3
        assert stats["successful"] == stats["failed"] == 1
        assert stats["sent"] == 1
    assert report["llm_summary"]["sent"] == 2


def test_mcp_queries_and_explain_keep_sent(mixed_calls) -> None:
    factory, state_id, operation_id = mixed_calls
    db = factory._db
    lineage = explain_token(db, factory, "run-1", token_id="tok-1")
    assert lineage is not None
    assert lineage["verification_decisions"] == []
    for calls in (get_calls(db, factory, state_id), get_operation_calls(db, factory, operation_id), lineage["calls"]):
        assert [call["status"] for call in calls] == ["success", "error", "sent"]
        assert [call["settled_at"] is None for call in calls] == [False, False, True]
        assert calls[2]["effect_class"] == "paid"


def test_explain_distinguishes_unknown_outcome(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    result = explain(factory.query, factory.data_flow, "run-1", token_id="tok-1")
    assert "llm: sent, outcome unknown (paid)" in LineageTextFormatter().format(result)


def test_diagnostics_preserve_live_state(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    snapshot = load_run_diagnostics_from_db(factory._db, run_id="public", landscape_run_id="run-1", run_status="running")
    assert snapshot.failure_detail is None
    assert [operation.status for operation in snapshot.operations] == ["open"]
    assert diagnose(factory._db, factory)["problems"] == []
    assert get_recent_activity(factory._db, factory)["status_summary"] == {"running": 1}
    report = get_failure_context(factory._db, factory, "run-1")
    assert report["failed_node_states"] == []


def test_export_preserves_both_parents_and_settlement(mixed_calls) -> None:
    factory, _, _ = mixed_calls
    db = factory._db
    with open_export_read_transaction(db.engine) as model:
        records = LandscapeExporter(db, read_model=model, compartment_id="test-compartment").iter_unsigned_run_records("run-1")
        calls = [record for record in records if record["record_type"] == "call"]
    assert len(calls) == 6
    other = LandscapeExporter(db, read_model=RecorderFactoryExportReadModel(factory), compartment_id="test-compartment")
    assert [record for record in other.iter_unsigned_run_records("run-1") if record["record_type"] == "call"] == calls
    for parent in ("state_id", "operation_id"):
        rows = [call for call in calls if call[parent] is not None]
        assert [row["status"] for row in rows] == ["success", "error", "sent"]
        assert [row["settled_at"] is None for row in rows] == [False, False, True]
        assert rows[2]["effect_class"] == "paid"


def test_delivered_json_preserves_unsettled_call(tmp_path: Path) -> None:
    setup = make_recorder_with_run(run_id="run-1", source_node_id="source")
    factory = setup.factory
    with closing(setup.db) as db:
        leader = leader_coordination_token(factory, "run-1")
        operation = factory.execution.begin_operation("source", "source_load", coordination_token=leader)
        factory.execution.begin_call(
            operation_id=operation.operation_id,
            coordination_token=leader,
            call_index=0,
            call_type=CallType.LLM,
            effect_class=CallEffect.PAID,
            request_data=RawCallPayload({}),
        )
        factory.execution.complete_operation(operation.operation_id, "completed", duration_ms=2.0, coordination_token=leader)
        factory.run_lifecycle.complete_run(RunStatus.EMPTY, coordination_token=leader)
        exporter = LandscapeExporter(db, signing_key=b"audit-test-key", signer_key_id="audit-key-v1", compartment_id="test-compartment")
        bundle = exporter.derive_run_bundle("run-1", sign=True)
        target = tmp_path / "audit.jsonl"
        target.write_bytes(bundle.json_target_bytes)
        assert b'"status":"sent"' in bundle.json_target_bytes
        assert b'"settled_at":null' in bundle.json_target_bytes
        assert b'"effect_class":"paid"' in bundle.json_target_bytes
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    assert verify_audit_export(target, key_resolver=resolver).authenticated


def test_delivered_csv_preserves_unsettled_calls(mixed_calls, tmp_path: Path) -> None:
    factory, _, _ = mixed_calls
    exporter = LandscapeExporter(factory._db, read_model=RecorderFactoryExportReadModel(factory), compartment_id="test-compartment")
    records = [dict(record) for record in exporter.iter_unsigned_run_records("run-1") if record["record_type"] == "call"]
    run = {"record_type": "run", "completed_at": COMPLETED_AT, "run_id": "run-1", "status": "completed"}
    snapshot, _ = _snapshot((run, *records), signed=True)
    target = _stage(_prepare(tmp_path / "audit", snapshot))
    with (target / "call.csv").open(newline="") as file:
        sent = [record for record in csv.DictReader(file) if record["status"] == "sent"]
    assert len(sent) == 2 and all(call["settled_at"] == "" and call["effect_class"] == "paid" for call in sent)
    resolver = MappingAuditExportVerificationKeyResolver({"audit-key-v1": b"audit-test-key"})
    assert verify_audit_export(target, key_resolver=resolver).authenticated


def test_replay_evidence_requires_outcome() -> None:
    with pytest.raises(ValueError, match="settled"):
        ReplayCallEvidence("source", CallStatus.SENT, None, None, None)


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_preflight_requires_outcome_for_selected_call(mixed_calls, mode: RunMode) -> None:
    factory, _, _ = mixed_calls
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="current", run_mode=mode, replay_from_run_id="run-1")
    with pytest.raises(AuditIntegrityError, match="unsettled"):
        AuditedCallModeSession(
            factory,
            current_run_id="current",
            source_run_id="run-1",
            mode=mode,
            coordination_token=leader_coordination_token(factory, "current"),
        )


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("operation_type", ["runtime_preflight", "source_load"])
def test_preflight_only_requires_used_operation_outcomes(mode: RunMode, operation_type: str) -> None:
    setup = make_recorder_with_run(run_id="source", source_node_id="source")
    factory = setup.factory
    with closing(setup.db):
        leader = leader_coordination_token(factory, "source")
        operation = factory.execution.begin_operation("source", operation_type, coordination_token=leader)
        factory.execution.begin_call(
            operation_id=operation.operation_id,
            coordination_token=leader,
            call_index=0,
            call_type=CallType.HTTP,
            effect_class=CallEffect.READS,
            request_data=RawCallPayload({}),
        )
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="current", run_mode=mode, replay_from_run_id="source")

        def start() -> AuditedCallModeSession:
            return AuditedCallModeSession(
                factory,
                current_run_id="current",
                source_run_id="source",
                mode=mode,
                coordination_token=leader_coordination_token(factory, "current"),
            )

        if operation_type == "source_load" and mode is RunMode.REPLAY:
            start().assert_complete()
        else:
            with pytest.raises(AuditIntegrityError, match="unsettled"):
                start()


@pytest.mark.parametrize("side", ["current", "source"])
def test_verification_requires_two_outcomes(side: str) -> None:
    factory, source_operation, current_operation = _two_runs()
    with closing(factory._db):
        source = _record(factory, "source", source_operation)
        current = _record(factory, "current", current_operation)
        factory.execution.record_verification_decision(
            current_run_id="current",
            current_call_id=current.call_id,
            source_run_id="source",
            source_call_id=source.call_id,
            is_match=True,
            differences_json="{}",
            coordination_token=leader_coordination_token(factory, "current"),
        )
        call = current if side == "current" else source
        with factory._db.write_connection() as conn:
            conn.execute(
                calls_table.update()
                .where(calls_table.c.call_id == call.call_id)
                .values(status="sent", settled_at=None, response_ref=None, response_hash=None)
            )
        with pytest.raises(AuditIntegrityError, match="unsettled"):
            factory.execution.get_verification_decision(current.call_id)
        with pytest.raises(AuditIntegrityError, match="unsettled"):
            factory.execution.get_verification_decisions_for_calls("current", {current.call_id})
        with pytest.raises(AuditIntegrityError, match="unsettled"):
            factory.execution.get_verification_decisions_for_run("current")
        with factory._db.read_only_connection() as conn, pytest.raises(AuditIntegrityError, match="unsettled"):
            list(iter_verification_decisions_for_run(conn, "current", batch_size=1))
