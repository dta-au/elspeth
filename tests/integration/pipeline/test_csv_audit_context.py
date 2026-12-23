"""Physical CSV retention context uses real effects without changing raw rows."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import delete, update

from elspeth.contracts import NodeType, PendingOutcome, RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.enums import RunMode
from elspeth.contracts.errors import OrchestrationInvariantError, SinkEffectCapabilityError, VerificationMismatchError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import (
    SinkEffectErrorReason,
    SinkEffectExecutionPurpose,
    SinkEffectGateRouteReason,
    SinkEffectMemberCandidate,
    SinkEffectRole,
    SinkEffectRoutingContext,
)
from elspeth.core.canonical import canonical_json as pipeline_canonical_json
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_identity import resolve_sink_effect_members
from elspeth.core.landscape.schema import token_outcomes_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.executors.replay_sink_effect import verify_virtual_sink_members
from elspeth.engine.executors.sink import SinkExecutor
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.config_base import PluginConfigError
from elspeth.plugins.sinks.csv_sink import CSVSink
from tests.fixtures.base_classes import inject_write_failure
from tests.fixtures.landscape import RecorderSetup, leader_token_for, make_factory, register_test_node
from tests.fixtures.run_payload_admission import active_run_payload
from tests.integration.pipeline.test_csv_required_row_retention import _context, _executor, _sink, _tokens


def _source_dependencies(source_id: str) -> PayloadDependencyPlan:
    graph = ExecutionGraph()
    graph.add_node(source_id, node_type=NodeType.SOURCE, plugin_name="source")
    return PayloadDependencyPlan.from_graph(graph)


def _new_run(db: LandscapeDB, root: Path, worker: str) -> RecorderSetup:
    run_id, source_id = uuid4().hex, uuid4().hex
    store = active_run_payload(db, root, run_id, leader_worker_id=worker, dependencies=_source_dependencies(source_id))
    factory = make_factory(db, payload_store=store)
    register_test_node(factory.data_flow, run_id, source_id, node_type=NodeType.SOURCE, plugin_name="source")
    return RecorderSetup(db, factory, run_id, source_id, leader_token_for(db, run_id))


def _reopen(setup: RecorderSetup, root: Path) -> RecorderSetup:
    store = RunPayloadStore.resume(
        setup.db,
        binding=require_ready_payload_root(setup.db, root),
        token=setup.coordination_token,
        dependencies=_source_dependencies(setup.source_node_id),
    )
    return replace(setup, factory=make_factory(setup.db, payload_store=store))


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[RecorderSetup]:
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        yield _new_run(db, tmp_path / "payloads", "worker-a")


def _retention_sink(configured: RecorderSetup, target: Path) -> CSVSink:
    sink = inject_write_failure(
        CSVSink(
            {
                "path": str(target),
                "schema": {"mode": "observed"},
                "collision_policy": "auto_increment",
                "require_all_rows": True,
                "include_audit_context": True,
            }
        ),
        "discard",
    )
    sink.node_id = register_test_node(configured.data_flow, configured.run_id, "archive", node_type=NodeType.SINK, plugin_name="csv")
    return sink


@pytest.mark.parametrize(
    "pending",
    [
        PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.ON_ERROR_ROUTED, error_hash="a" * 16),
        PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.QUARANTINED_AT_SOURCE, error_hash="b" * 16),
        PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.GATE_ROUTED),
    ],
    ids=["transform-error", "source-quarantine", "business-gate"],
)
def test_csv_audit_context_retains_heterogeneous_rows_and_exact_provenance(setup: RecorderSetup, tmp_path: Path, pending: PendingOutcome):
    rows = [
        {"business_id": "same", "run_id": "untrusted-value", "path": "business-path", "value": {"nested": [1, True, None, 1.5]}},
        {"business_id": "same", "different": 'quotes,"\n\u00e9', "business_reason": "A declared business check failed."},
    ]
    tokens = _tokens(setup, rows)
    target = tmp_path / "archive.csv"
    sink = _retention_sink(setup, target)
    _, counts = _executor(setup).write(
        sink,
        tokens,
        _context(setup, sink),
        1,
        sink_name="archive",
        pending_outcome=pending,
        effect_mode="write",
        join_group_id_by_token={token.token_id: None for token in tokens},
        error_hash_by_token={token.token_id: pending.error_hash for token in tokens},
    )

    assert counts.total == 0
    with target.open(newline="") as stream:
        records = list(csv.DictReader(stream))
    assert len(records) == 2
    effects = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert len(effects) == 1
    members = setup.execution.sink_effects.get_members(effects[0].effect_id)
    for index, (record, token, row, member) in enumerate(zip(records, tokens, rows, members, strict=True)):
        assert list(record) == [
            "run_id",
            "row_id",
            "token_id",
            "ingest_sequence",
            "outcome",
            "path",
            "error_hash",
            "primary_effect_id",
            "row_json",
        ]
        assert record["run_id"] == setup.run_id
        assert record["row_id"] == token.row_id
        assert record["token_id"] == token.token_id
        assert record["ingest_sequence"] == str(index)
        assert json.loads(record["row_json"]) == row
        assert record["primary_effect_id"] == ""
        outcome = setup.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None and outcome.completed
        assert record["outcome"] == outcome.outcome.value == pending.outcome.value
        assert record["path"] == outcome.path.value == pending.path.value
        assert record["error_hash"] == (outcome.error_hash or "") == (pending.error_hash or "")
        assert member.payload_hash == sha256(pipeline_canonical_json(row).encode()).hexdigest()
        assert all(state.input_hash == member.payload_hash for state in setup.query.get_node_states_for_token(token.token_id))
    assert len({record["row_id"] for record in records}) == 2


@pytest.mark.parametrize("resume", [False, True], ids=["write", "resume-append"])
@pytest.mark.parametrize("corruption", [None, "missing", "changed_reference"], ids=["restored", "missing-context", "altered-context"])
def test_cumulative_csv_context_is_recovered_and_bound_after_factory_restart(
    setup: RecorderSetup, tmp_path: Path, corruption: str | None, resume: bool
):
    rows = [{"business_id": "same", "value": 1}, {"business_id": "same", "value": 2}]
    tokens = _tokens(setup, rows)
    target = tmp_path / "archive.csv"
    sink = _retention_sink(setup, target)
    _executor(setup).write(
        sink,
        tokens[:1],
        _context(setup, sink),
        1,
        sink_name="archive",
        pending_outcome=PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.ON_ERROR_ROUTED, error_hash="a" * 16),
        effect_mode="write",
        join_group_id_by_token={tokens[0].token_id: None},
        error_hash_by_token={tokens[0].token_id: "a" * 16},
    )
    original_bytes = target.read_bytes()
    if corruption is not None:
        with setup.db.engine.begin() as connection:
            predicate = (token_outcomes_table.c.run_id == setup.run_id) & (token_outcomes_table.c.token_id == tokens[0].token_id)
            if corruption == "missing":
                connection.execute(delete(token_outcomes_table).where(predicate))
            else:
                connection.execute(update(token_outcomes_table).where(predicate).values(error_hash="f" * 16))

    recovered = _reopen(setup, tmp_path / "payloads")
    fresh_sink = inject_write_failure(CSVSink(dict(sink.config)), "discard")
    fresh_sink.node_id = sink.node_id
    effect_mode = "write"
    if resume:
        resolved = CSVSink._resolve_sink_effect_mode(dict(fresh_sink.config), purpose=SinkEffectExecutionPurpose.RESUME)
        assert resolved is not None and resolved.value == "append"
        fresh_sink.configure_for_resume()
        effect_mode = resolved.value
    executor = SinkExecutor(
        recovered.execution,
        recovered.data_flow,
        SpanFactory(),
        recovered.run_id,
        factory=recovered.factory,
        worker_id="worker-b",
        coordination_token=recovered.coordination_token,
    )

    def write_successor():
        return executor.write(
            fresh_sink,
            tokens[1:],
            _context(recovered, fresh_sink),
            1,
            sink_name="archive",
            pending_outcome=PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.QUARANTINED_AT_SOURCE, error_hash="b" * 16),
            effect_mode=effect_mode,
            join_group_id_by_token={tokens[1].token_id: None},
            error_hash_by_token={tokens[1].token_id: "b" * 16},
        )

    if corruption is not None:
        with pytest.raises(LandscapeRecordError, match="routing context"):
            write_successor()
        assert target.read_bytes() == original_bytes
        assert recovered.data_flow.get_token_outcome(tokens[1].token_id) is None
        return

    write_successor()
    with target.open(newline="") as stream:
        records = list(csv.DictReader(stream))
    assert [record["token_id"] for record in records] == [token.token_id for token in tokens]
    assert [record["error_hash"] for record in records] == ["a" * 16, "b" * 16]
    assert [record["path"] for record in records] == ["on_error_routed", "quarantined_at_source"]
    assert [json.loads(record["row_json"]) for record in records] == rows
    effects = recovered.execution.sink_effects.get_effects_for_run(recovered.run_id)
    assert sorted(effect.stream_sequence for effect in effects) == [0, 1]

    if resume:
        # Successor inspection selects the actual predecessor target before
        # append preparation validates it; construction may select a free sibling.
        expected_headers = (
            "run_id",
            "row_id",
            "token_id",
            "ingest_sequence",
            "outcome",
            "path",
            "error_hash",
            "primary_effect_id",
            "row_json",
        )
        validation = fresh_sink.validate_output_target()
        assert validation.valid
        assert validation.target_fields == expected_headers
        published_bytes = target.read_bytes()
        with target.open(newline="") as stream:
            csv_rows = list(csv.reader(stream))
        assert tuple(csv_rows[0]) == expected_headers
        malformed_headers = (
            expected_headers[:-1],
            (expected_headers[1], expected_headers[0], *expected_headers[2:]),
        )
        try:
            for headers in malformed_headers:
                with target.open("w", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(headers)
                    writer.writerows(csv_rows[1:])
                malformed_bytes = target.read_bytes()
                invalid = fresh_sink.validate_output_target()
                assert not invalid.valid
                assert invalid.error_message == "CSV audit-context envelope headers do not match"
                assert invalid.target_fields == headers
                assert invalid.schema_fields == expected_headers
                assert target.read_bytes() == malformed_bytes
        finally:
            target.write_bytes(published_bytes)
        assert target.read_bytes() == published_bytes


def test_linked_csv_context_keeps_real_diversion_and_primary_links_across_batches(setup: RecorderSetup, tmp_path: Path):
    tokens = _tokens(setup, [{"business_id": "same", "label": "\u00e9"}, {"business_id": "same", "label": "\u00f6"}])
    primary = _sink(setup, tmp_path / "primary.csv", name="primary", encoding="ascii", require_all_rows=None, route="archive")
    target = tmp_path / "archive.csv"
    retention = _retention_sink(setup, target)
    edge = setup.data_flow.register_edge(
        primary.node_id, retention.node_id, "__failsink__", RoutingMode.DIVERT, coordination_token=setup.coordination_token
    )
    for token in tokens:
        _executor(setup).write(
            primary,
            [token],
            _context(setup, primary),
            1,
            sink_name="primary",
            pending_outcome=PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW),
            effect_mode="write",
            failsink=retention,
            failsink_name="archive",
            failsink_effect_mode="write",
            failsink_edge_id=edge.edge_id,
            join_group_id_by_token={token.token_id: None},
            error_hash_by_token={token.token_id: None},
        )
    with target.open(newline="") as stream:
        records = list(csv.DictReader(stream))
    assert [record["token_id"] for record in records] == [token.token_id for token in tokens]
    assert len({record["primary_effect_id"] for record in records}) == 2
    effects = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    for record, token in zip(records, tokens, strict=True):
        outcome = setup.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None and outcome.completed
        assert record["outcome"] == outcome.outcome.value == "transient"
        assert record["path"] == outcome.path.value == "sink_fallback_to_failsink"
        assert record["error_hash"] == outcome.error_hash
        primary_effect = next(effect for effect in effects if effect.effect_id == record["primary_effect_id"])
        assert primary_effect.role is SinkEffectRole.PRIMARY
        carried = json.loads(record["row_json"])
        assert carried["__diverted_from"] == "primary"
        assert carried["__diversion_reason"].startswith("effect-diversion:")
        members = setup.execution.sink_effects.get_members(primary_effect.effect_id)
        assert [(member.token_id, member.prepared_disposition) for member in members] == [(token.token_id, "diverted")]


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
@pytest.mark.parametrize("changed", [False, True], ids=["identical-row", "changed-row"])
def test_audit_context_csv_replay_compares_raw_rows_and_never_publishes(
    setup: RecorderSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: RunMode, changed: bool
):
    target = tmp_path / "archive.csv"
    source_sink = _retention_sink(setup, target)
    source_tokens = _tokens(setup, [{"value": 1}])
    pending = PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW)
    _executor(setup).write(
        source_sink,
        source_tokens,
        _context(setup, source_sink),
        1,
        sink_name="archive",
        pending_outcome=pending,
        effect_mode="write",
        join_group_id_by_token={source_tokens[0].token_id: None},
        error_hash_by_token={source_tokens[0].token_id: pending.error_hash},
    )
    original = target.read_bytes()
    replay = _new_run(setup.db, tmp_path / "payloads", "replay-worker")
    sink = _retention_sink(replay, target)
    tokens = _tokens(replay, [{"value": 2 if changed else 1}])
    assert tokens[0].token_id != source_tokens[0].token_id
    assert tokens[0].row_id != source_tokens[0].row_id

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("CSV publication entered during virtual replay")

    for method in ("inspect_effect", "prepare_effect", "commit_effect", "reconcile_effect"):
        monkeypatch.setattr(CSVSink, method, forbidden)
    context = PluginContext(
        run_id=replay.run_id,
        config={},
        landscape=replay.factory.plugin_audit_writer(),
        node_id=sink.node_id,
        run_mode=mode,
        replay_from=setup.run_id,
        call_mode_session=AuditedCallModeSession(
            replay.factory,
            current_run_id=replay.run_id,
            source_run_id=setup.run_id,
            mode=mode,
            coordination_token=replay.coordination_token,
        ),
    )
    artifact, _ = _executor(replay).write(
        sink,
        tokens,
        context,
        1,
        sink_name="archive",
        pending_outcome=pending,
        effect_mode="write",
        join_group_id_by_token={tokens[0].token_id: None},
        error_hash_by_token={tokens[0].token_id: pending.error_hash},
    )
    assert artifact is not None and artifact.publication_performed is False
    assert target.read_bytes() == original
    if changed:
        error = VerificationMismatchError if mode is RunMode.VERIFY else OrchestrationInvariantError
        with pytest.raises(error, match="sink output differs"):
            verify_virtual_sink_members(replay.factory, source_run_id=setup.run_id, current_run_id=replay.run_id, mode=mode)
    else:
        verify_virtual_sink_members(replay.factory, source_run_id=setup.run_id, current_run_id=replay.run_id, mode=mode)


@pytest.mark.parametrize(
    "patch",
    [
        {"require_all_rows": False},
        {"schema": {"mode": "fixed", "fields": ["value: int"]}},
        {"headers": "original"},
        {"headers": {"value": "Value"}},
        {"mode": "append"},
        {"include_audit_context": "true"},
        {"include_audit_context": 1},
    ],
)
def test_csv_audit_context_refuses_ambiguous_or_lossy_configuration(tmp_path: Path, patch: dict[str, object]):
    config = {
        "path": str(tmp_path / "archive.csv"),
        "schema": {"mode": "observed"},
        "require_all_rows": True,
        "include_audit_context": True,
    }
    with pytest.raises(PluginConfigError, match="include_audit_context"):
        CSVSink({**config, **patch})


def test_csv_audit_context_refuses_audit_export_at_the_real_purpose_resolver(tmp_path: Path) -> None:
    target = tmp_path / "archive.csv"
    config = {
        "path": str(target),
        "schema": {"mode": "observed"},
        "collision_policy": "fail_if_exists",
        "require_all_rows": True,
        "include_audit_context": True,
    }
    fresh = CSVSink._resolve_sink_effect_mode(config, purpose=SinkEffectExecutionPurpose.FRESH)
    assert fresh is not None and fresh.value == "write"
    export = CSVSink._resolve_sink_effect_mode({**config, "include_audit_context": False}, purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT)
    assert export is not None and export.value == "write"
    with pytest.raises(SinkEffectCapabilityError, match="audit-context envelopes are for pipeline rows"):
        CSVSink._resolve_sink_effect_mode(config, purpose=SinkEffectExecutionPurpose.AUDIT_EXPORT)
    assert not target.exists()


@pytest.mark.parametrize("mismatch", ["pending-identity", "primary-link"])
def test_real_member_resolution_refuses_a_context_that_changes_the_bound_identity(setup: RecorderSetup, mismatch: str) -> None:
    row = {"value": 1}
    token = _tokens(setup, [row])[0]
    pending_identity = {"error_hash": "a" * 16, "outcome": "failure", "path": "on_error_routed"}
    context = SinkEffectRoutingContext(outcome=TerminalOutcome.FAILURE, path=TerminalPath.ON_ERROR_ROUTED, error_hash="a" * 16)
    valid = SinkEffectMemberCandidate(token_id=token.token_id, row=row, pending_identity=pending_identity, routing_context=context)
    (member,) = resolve_sink_effect_members(setup.factory, (valid,))
    assert member.routing_context is context
    assert member.token_id == token.token_id and member.row_id == token.row_id
    assert member.row == row
    assert member.payload_hash == sha256(pipeline_canonical_json(row).encode()).hexdigest()
    assert member.pending_identity_hash == sha256(pipeline_canonical_json(pending_identity).encode()).hexdigest()

    contradictory = SinkEffectMemberCandidate(
        token_id=token.token_id,
        row=row,
        pending_identity={**pending_identity, "error_hash": "b" * 16} if mismatch == "pending-identity" else pending_identity,
        primary_effect_id="c" * 64 if mismatch == "primary-link" else None,
        routing_context=context,
    )
    message = "exact pending identity hash" if mismatch == "pending-identity" else "member primary linkage"
    with pytest.raises(ValueError, match=message):
        resolve_sink_effect_members(setup.factory, (contradictory,))


@pytest.mark.parametrize(
    "outcome,error_hash,error,message",
    [
        ("failure", "a" * 16, TypeError, "exact terminal enums"),
        (TerminalOutcome.FAILURE, "g" * 16, ValueError, "lowercase hex16"),
        (TerminalOutcome.FAILURE, None, ValueError, "error reference does not match"),
    ],
    ids=["string-enum", "malformed-reference", "missing-failure-reference"],
)
def test_actual_routing_context_refuses_malformed_provenance_before_member_resolution(
    setup: RecorderSetup, outcome, error_hash, error, message: str
) -> None:
    row = {"value": 1}
    token = _tokens(setup, [row])[0]
    with pytest.raises(error, match=message):
        resolve_sink_effect_members(
            setup.factory,
            (
                SinkEffectMemberCandidate(
                    token_id=token.token_id,
                    row=row,
                    pending_identity={"error_hash": "a" * 16, "outcome": "failure", "path": "on_error_routed"},
                    routing_context=SinkEffectRoutingContext(outcome=outcome, path=TerminalPath.ON_ERROR_ROUTED, error_hash=error_hash),
                ),
            ),
        )


@pytest.mark.parametrize(
    "foreign",
    [
        {"outcome": "failure", "path": "on_error_routed", "error_hash": "a" * 16, "primary_effect_id": None},
        object(),
    ],
    ids=["matching-json-object", "foreign-object"],
)
def test_actual_member_candidate_refuses_foreign_routing_context(setup: RecorderSetup, foreign) -> None:
    row = {"value": 1}
    token = _tokens(setup, [row])[0]
    with pytest.raises(TypeError, match="routing_context must be exact SinkEffectRoutingContext"):
        SinkEffectMemberCandidate(
            token_id=token.token_id,
            row=row,
            pending_identity={"error_hash": "a" * 16, "outcome": "failure", "path": "on_error_routed"},
            routing_context=foreign,
        )


@pytest.mark.parametrize("seam", [None, SinkEffectExecutionSeam.AFTER_PLAN_CAS, SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE])
@pytest.mark.parametrize("reason_mode", ["error", "disposition-error", "disposition-gate"])
def test_finalized_readable_reason_refuses_changed_witness_without_mutating_artifact(
    setup: RecorderSetup, tmp_path: Path, monkeypatch, seam: SinkEffectExecutionSeam | None, reason_mode: str
) -> None:
    from elspeth.engine.executors import sink_disposition_reason, sink_error_reason

    token = _tokens(setup, [{"value": 1}])[0]
    target = tmp_path / "archive.csv"
    sink = inject_write_failure(
        CSVSink(
            {
                "path": str(target),
                "schema": {"mode": "observed"},
                "require_all_rows": True,
                "include_audit_context": True,
                "include_error_reason" if reason_mode == "error" else "include_disposition_reason": True,
            }
        ),
        "discard",
    )
    sink.node_id = register_test_node(setup.data_flow, setup.run_id, "archive", node_type=NodeType.SINK, plugin_name="csv")
    witness: SinkEffectErrorReason | SinkEffectGateRouteReason
    if reason_mode == "disposition-gate":
        witness = SinkEffectGateRouteReason(text="Recorded gate route.", witness_id="a" * 64, witness_hash="b" * 64)
        pending = PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.GATE_ROUTED)
    else:
        witness = SinkEffectErrorReason(text="Recorded failure.", witness_id="a" * 64, witness_hash="b" * 64)
        pending = PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.ON_ERROR_ROUTED, error_hash="c" * 16)
    if reason_mode == "error":
        monkeypatch.setattr(sink_error_reason, "resolve_sink_error_reason", lambda *args, **kwargs: witness)
    else:
        # Real gate/source proof has separate integration controls; this seam
        # test isolates propagation and fresh-factory membership verification.
        monkeypatch.setattr(sink_disposition_reason, "resolve_sink_disposition_reason", lambda *args, **kwargs: witness)
    active = setup
    armed = seam is not None
    original_fault = SinkEffectCoordinator._fault

    def interrupt(self, actual):
        nonlocal armed
        if armed and actual is seam:
            armed = False
            raise SinkEffectInjectedFault(actual)
        original_fault(self, actual)

    monkeypatch.setattr(SinkEffectCoordinator, "_fault", interrupt)

    def write():
        _executor(active).write(
            sink,
            [token],
            _context(active, sink),
            1,
            sink_name="archive",
            pending_outcome=pending,
            effect_mode="write",
            join_group_id_by_token={token.token_id: None},
            error_hash_by_token={token.token_id: pending.error_hash},
        )

    if seam is None:
        write()
    else:
        with pytest.raises(SinkEffectInjectedFault):
            write()
    active = _reopen(setup, tmp_path / "payloads")
    write()
    original = target.read_bytes()
    effects = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert len(effects) == 1
    if reason_mode == "disposition-gate":
        witness = SinkEffectGateRouteReason(text="Different recorded route.", witness_id="d" * 64, witness_hash="e" * 64)
    else:
        witness = SinkEffectErrorReason(text="Different recorded failure.", witness_id="d" * 64, witness_hash="e" * 64)
    with pytest.raises(LandscapeRecordError, match=r"membership|identity|routing context"):
        write()
    assert target.read_bytes() == original
    assert setup.execution.sink_effects.get_effects_for_run(setup.run_id) == effects


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("reason_mode", ["include_error_reason", "include_disposition_reason"])
def test_required_readable_failsink_stops_on_unavailable_durable_diversion(
    setup: RecorderSetup, tmp_path: Path, monkeypatch, interrupted: bool, reason_mode: str
) -> None:
    tokens = _tokens(setup, [{"value": "good"}, {"value": "\u00e9"}])
    primary = _sink(setup, tmp_path / "primary.csv", name="primary", encoding="ascii", require_all_rows=None, route="archive")
    legacy = _retention_sink(setup, tmp_path / "archive.csv")
    retention = inject_write_failure(CSVSink({**legacy.config, reason_mode: True}), "discard")
    retention.node_id = legacy.node_id
    edge = setup.data_flow.register_edge(
        primary.node_id, retention.node_id, "__failsink__", RoutingMode.DIVERT, coordination_token=setup.coordination_token
    )
    armed = interrupted
    original_fault = SinkEffectCoordinator._fault

    def interrupt(self, seam):
        nonlocal armed
        if armed and seam is SinkEffectExecutionSeam.AFTER_FINALIZE_BEFORE_RESPONSE:
            armed = False
            raise SinkEffectInjectedFault(seam)
        original_fault(self, seam)

    monkeypatch.setattr(SinkEffectCoordinator, "_fault", interrupt)

    def write():
        _executor(setup).write(
            primary,
            tokens,
            _context(setup, primary),
            1,
            sink_name="primary",
            pending_outcome=PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW),
            effect_mode="write",
            failsink=retention,
            failsink_name="archive",
            failsink_effect_mode="write",
            failsink_edge_id=edge.edge_id,
            join_group_id_by_token={token.token_id: None for token in tokens},
            error_hash_by_token={token.token_id: None for token in tokens},
        )

    if interrupted:
        with pytest.raises(SinkEffectInjectedFault):
            write()
    with pytest.raises(SinkEffectCapabilityError, match="durable linked-diversion cause"):
        write()
    assert not (tmp_path / "archive.csv").exists()
    assert (tmp_path / "primary.csv").read_text() == "value\ngood\n"
    assert setup.data_flow.get_token_outcome(tokens[1].token_id) is None


@pytest.mark.parametrize("reason_mode", ["error", "disposition"])
def test_pending_legacy_csv_refuses_reason_opt_in_and_recovers_original_bytes(
    setup: RecorderSetup, tmp_path: Path, monkeypatch, reason_mode: str
) -> None:
    from elspeth.engine.executors import sink_disposition_reason, sink_error_reason

    token = _tokens(setup, [{"value": 1}])[0]
    target = tmp_path / "archive.csv"
    legacy = _retention_sink(setup, target)
    pending = PendingOutcome(outcome=TerminalOutcome.FAILURE, path=TerminalPath.ON_ERROR_ROUTED, error_hash="a" * 16)
    armed = True
    original_fault = SinkEffectCoordinator._fault

    def interrupt(self, seam):
        nonlocal armed
        if armed and seam is SinkEffectExecutionSeam.AFTER_PLAN_CAS:
            armed = False
            raise SinkEffectInjectedFault(seam)
        original_fault(self, seam)

    monkeypatch.setattr(SinkEffectCoordinator, "_fault", interrupt)

    def write(sink):
        _executor(setup).write(
            sink,
            [token],
            _context(setup, sink),
            1,
            sink_name="archive",
            pending_outcome=pending,
            effect_mode="write",
            join_group_id_by_token={token.token_id: None},
            error_hash_by_token={token.token_id: pending.error_hash},
        )

    with pytest.raises(SinkEffectInjectedFault):
        write(legacy)
    effects = setup.execution.sink_effects.get_effects_for_run(setup.run_id)
    assert len(effects) == 1 and not target.exists()
    selected = inject_write_failure(
        CSVSink({**legacy.config, "include_error_reason" if reason_mode == "error" else "include_disposition_reason": True}), "discard"
    )
    selected.node_id = legacy.node_id
    if reason_mode == "error":
        monkeypatch.setattr(
            sink_error_reason,
            "resolve_sink_error_reason",
            lambda *args, **kwargs: SinkEffectErrorReason(text="Recorded cause.", witness_id="b" * 64, witness_hash="c" * 64),
        )
    else:
        monkeypatch.setattr(
            sink_disposition_reason,
            "resolve_sink_disposition_reason",
            lambda *args, **kwargs: SinkEffectErrorReason(text="Recorded cause.", witness_id="b" * 64, witness_hash="c" * 64),
        )
    with pytest.raises((LandscapeRecordError, ValueError), match=r"config|target|membership|routing context"):
        write(selected)
    assert setup.execution.sink_effects.get_effects_for_run(setup.run_id) == effects
    assert not target.exists()
    write(legacy)
    with target.open(newline="") as stream:
        records = list(csv.DictReader(stream))
    assert len(records) == 1 and "error_reason" not in records[0]
    assert setup.execution.sink_effects.get_effects_for_run(setup.run_id)[0].effect_id == effects[0].effect_id
