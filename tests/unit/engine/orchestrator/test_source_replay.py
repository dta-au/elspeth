"""Source replay admission preserves audited inputs before plugin startup."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from elspeth.contracts import PluginSchema, SourceRow
from elspeth.contracts.audit import Edge, NodeStateFailed, RoutingEvent, ValidationErrorRecord
from elspeth.contracts.contract_records import ValidationErrorWithContract
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import NodeStateStatus, NodeType, RoutingMode, RunMode, TerminalPath
from elspeth.contracts.errors import (
    AuditIntegrityError,
    ContractViolation,
    ExtraFieldViolation,
    MissingFieldViolation,
    TypeMismatchViolation,
    VerificationMismatchError,
    source_quarantine_reason,
)
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.row_data import RowDataResult, RowDataState
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.contracts.source_end import SourceReading
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.landscape.data_flow.serialization import canonical_or_recorded_hash, canonical_or_recorded_json
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
from elspeth.engine.orchestrator.source_replay import (
    _verified_reading,
    prepare_audited_sources,
    prepare_verified_sources,
    replay_source_rows,
)
from tests.fixtures.landscape import recorded_error_ordinals, recorded_read_ordinal
from tests.fixtures.stores import MockPayloadStore


class _ReplaySchema(PluginSchema):
    value: int


def _bound_source_load(_ctx: PluginContext) -> object:
    """The one-argument signature seen on a bound SourceProtocol.load."""
    raise AssertionError("signature-only source load")


def _source_audit(
    *, payload: dict[str, object] | None = None, quarantine_run: str | None = None
) -> tuple[MagicMock, SimpleNamespace, SimpleNamespace]:
    payload = {"value": 7} if payload is None else payload
    factory = MagicMock(spec=RecorderFactory)
    source = SimpleNamespace(
        name="rows",
        config={"path": "input.csv"},
        plugin_version="1",
        source_file_hash=None,
        output_schema=_ReplaySchema,
        load=MagicMock(spec=_bound_source_load, side_effect=AssertionError("source.load must not run during admission")),
    )
    factory.run_lifecycle.get_run_source_lifecycle_records.return_value = {
        "source-old": SimpleNamespace(
            source_name="primary",
            source_node_id="source-old",
            lifecycle_state="exhausted",
            source_schema_json=json.dumps(_ReplaySchema.model_json_schema()),
            normalization_version=None,
        )
    }
    factory.run_lifecycle.get_source_field_resolutions.return_value = {}
    factory.data_flow.get_nodes.return_value = [
        SimpleNamespace(
            node_id="source-old",
            node_type=NodeType.SOURCE,
            plugin_name="rows",
            config_hash=stable_hash({**source.config, "source_name": "primary"}),
            config_json=json.dumps({**source.config, "source_name": "primary"}),
            plugin_version="1",
            source_file_hash=None,
            sequence_in_pipeline=0,
        )
    ]
    contract = SchemaContract(mode="OBSERVED", fields=(), locked=False)
    factory.data_flow.get_node_contracts.return_value = (None, contract)
    row = SimpleNamespace(
        row_id="row-1",
        source_node_id="source-old",
        source_row_index=5,
        source_data_ref=None,
        source_read_ordinal=recorded_read_ordinal(),
        source_data_hash=stable_hash(payload),
        source_contract_json=checkpoint_dumps(contract.to_checkpoint_format()),
    )
    factory.query.iter_rows_for_run.return_value = [[row]]
    factory.query.get_row_data.return_value = RowDataResult(state=RowDataState.AVAILABLE, data=payload)
    factory.query.get_tokens.return_value = []
    factory.data_flow.get_token_outcomes_for_row.return_value = []
    factory.data_flow.get_validation_errors_for_run.return_value = []
    if quarantine_run is not None:
        store = MockPayloadStore()
        ref = store.store(canonical_json(source_quarantine_reason("bad value", ())).encode("utf-8"))
        # Track the required read independently of calls to the rest of the store.
        factory.payload_store.retrieve = MagicMock(name="retrieve", spec=store.retrieve, wraps=store.retrieve)
        now = datetime.now(UTC)
        edge = Edge("edge-q", quarantine_run, "source-old", "sink-q", "__quarantine__", RoutingMode.DIVERT, now)
        event = RoutingEvent("event-1", "state-1", edge.edge_id, "group-1", 0, RoutingMode.DIVERT, now, reason_hash=ref, reason_ref=ref)
        factory.query.get_routing_events.side_effect = {event.state_id: [event]}.__getitem__
        factory.data_flow.get_edge.side_effect = {edge.edge_id: edge}.__getitem__
    return factory, source, row


def test_replay_reconstructs_ordered_row_without_loading_source() -> None:
    factory, source, _row = _source_audit()

    plan = prepare_audited_sources(factory, "previous-run", {"primary": source})

    assert len(plan["primary"].rows) == 1
    assert isinstance(plan["primary"].rows[0], SourceRow)
    assert plan["primary"].rows[0].row == {"value": 7}
    assert plan["primary"].rows[0].source_row_index == 5
    source.load.assert_not_called()


def test_replay_accepts_canonical_double_in_audited_source_config() -> None:
    factory, source, _row = _source_audit()
    source.config["threshold"] = float(2**60)
    audited = {**source.config, "source_name": "primary"}
    node = factory.data_flow.get_nodes.return_value[0]
    node.config_json = canonical_json(audited)
    node.config_hash = stable_hash(audited)

    plan = prepare_audited_sources(factory, "previous-run", {"primary": source})

    assert plan["primary"].rows[0].row == {"value": 7}
    source.load.assert_not_called()


def test_audited_source_detaches_field_resolution_mapping() -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    resolution = {"input": "normalized"}

    frozen = replace(audited, field_resolution=resolution)
    resolution["input"] = "changed"

    assert frozen.field_resolution == {"input": "normalized"}


@pytest.mark.parametrize("state", [RowDataState.MISSING, RowDataState.NEVER_STORED])
def test_replay_refuses_missing_payload_before_loading_source(state: RowDataState) -> None:
    factory, source, row = _source_audit()
    row.source_data_ref = row.source_data_hash if state is RowDataState.MISSING else None
    factory.query.get_row_data.return_value = RowDataResult(state=state, data=None)

    with pytest.raises(AuditIntegrityError, match=f"payload is {state.value}"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})

    source.load.assert_not_called()


@pytest.mark.parametrize(
    "corruption,reason",
    [
        ({"row_data_json": None}, "payload or linkage is invalid"),
        ({"row_data_json": "not-json"}, "cannot be reconstructed"),
        ({"row_hash": "f" * 64}, "payload hash mismatch"),
        ({"node_id": "foreign"}, "undeclared source node"),
        ({"row_id": "row-1"}, "payload or linkage is invalid"),
        ({"violation_type": "type_mismatch"}, "structured violation cannot be reconstructed"),
    ],
    ids=["missing", "invalid-json", "hash", "node", "linkage", "structured"],
)
def test_replay_refuses_unreconstructable_source_discards(corruption: dict[str, object], reason: str) -> None:
    factory, source, _row = _source_audit()
    error = ValidationErrorRecord(
        source_error_ordinal=recorded_error_ordinals()[0],
        error_id="error-1",
        run_id="previous-run",
        node_id="source-old",
        row_hash=stable_hash({"value": "bad"}),
        row_data_json='{"value":"bad"}',
        error="invalid",
        schema_mode="fixed",
        destination="discard",
        created_at=datetime.now(UTC),
    )
    factory.data_flow.get_validation_errors_for_run.return_value = [replace(error, **corruption)]

    with pytest.raises(AuditIntegrityError, match=reason):
        prepare_audited_sources(factory, "previous-run", {"primary": source})

    source.load.assert_not_called()


def test_replay_refuses_noncanonical_source_discard_envelope() -> None:
    factory, source, _row = _source_audit()
    rejected = {"value": float("nan")}
    factory.data_flow.get_validation_errors_for_run.return_value = [
        ValidationErrorRecord(
            source_error_ordinal=recorded_error_ordinals()[0],
            error_id="error-1",
            run_id="previous-run",
            node_id="source-old",
            row_hash=canonical_or_recorded_hash(rejected),
            row_data_json=canonical_or_recorded_json(rejected),
            error="nonfinite",
            schema_mode="fixed",
            destination="discard",
            created_at=datetime.now(UTC),
        )
    ]

    with pytest.raises(AuditIntegrityError, match="noncanonical evidence"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})

    source.load.assert_not_called()


def _failed_source_state() -> NodeStateFailed:
    now = datetime.now(UTC)
    return NodeStateFailed(
        state_id="state-1",
        token_id="source-token",
        node_id="source-old",
        step_index=0,
        attempt=0,
        claim_first_attempt=0,
        status=NodeStateStatus.FAILED,
        input_hash="a" * 64,
        started_at=now,
        completed_at=now,
        duration_ms=0,
        error_json='{"exception":"bad value"}',
    )


def _validation_record(original: object, *, destination: str = "quarantine", error_id: str = "error-old") -> ValidationErrorRecord:
    return ValidationErrorRecord(
        source_error_ordinal=recorded_error_ordinals()[0],
        error_id=error_id,
        run_id="previous-run",
        node_id="source-old",
        row_id="row-1" if destination != "discard" else None,
        row_hash=stable_hash(original),
        row_data_json=json.dumps(original, separators=(",", ":")),
        error="bad value",
        schema_mode="observed",
        destination=destination,
        created_at=datetime.now(UTC),
    )


def test_replay_reconstructs_quarantined_row() -> None:
    factory, source, row = _source_audit(payload={"_raw": "bad"}, quarantine_run="previous-run")
    row.source_data_hash = stable_hash({"_raw": "bad"})
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="source-token", sink_name="quarantine")
    ]
    factory.data_flow.get_validation_errors_for_run.return_value = [_validation_record("bad")]

    plan = prepare_audited_sources(factory, "previous-run", {"primary": source})

    item = plan["primary"].rows[0]
    assert item.is_quarantined
    assert item.row == "bad"
    assert item.quarantine_error == "bad value"
    assert item.quarantine_destination == "quarantine"
    source.load.assert_not_called()


@pytest.mark.parametrize("original", [None, ["bad"], [{"key": ["nested"]}], {"_raw": ["bad"]}])
def test_replay_reconstructs_original_json_quarantine_shape(original: object) -> None:
    stored = original if type(original) is dict else {"_raw": original}
    factory, source, _row = _source_audit(payload=stored, quarantine_run="previous-run")
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="source-token", sink_name="quarantine")
    ]
    factory.data_flow.get_validation_errors_for_run.return_value = [_validation_record(original)]

    item = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"].rows[0]

    assert item.row == original
    assert type(item.row) is type(original)
    assert item.source_row_index == 5
    assert item.is_quarantined
    source.load.assert_not_called()


@pytest.mark.parametrize("original", [None, ["bad"], {"_raw": ["bad"]}])
def test_replay_restores_complete_validation_ledger_with_new_error_ids(original: object) -> None:
    stored = original if type(original) is dict else {"_raw": original}
    factory, source, _row = _source_audit(payload=stored, quarantine_run="previous-run")
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="source-token", sink_name="quarantine")
    ]
    errors = [
        _validation_record({"value": "discard"}, destination="discard", error_id="discard-old"),
        replace(_validation_record(original), source_error_ordinal=recorded_error_ordinals()[1]),
    ]
    factory.data_flow.get_validation_errors_for_run.return_value = errors
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    token = CoordinationToken(run_id="replay-run", worker_id="worker:replay-run:test", leader_epoch=1)
    ctx = PluginContext(run_id="replay-run", config={}, node_id="source-new", landscape=factory.data_flow, coordination_token=token)
    factory.data_flow.record_validation_error.side_effect = ["discard-new", "quarantine-new"]

    restored = tuple(replay_source_rows(audited, ctx))

    assert len(restored) == 1
    assert restored[0].row == original
    assert type(restored[0].row) is type(original)
    assert restored[0].validation_error_id == "quarantine-new"
    assert restored[0].source_row_index == 5
    calls = factory.data_flow.record_validation_error.call_args_list
    assert len(calls) == 2
    assert [call.kwargs["source_error_ordinal"] for call in calls] == [0, 1]
    assert [call.kwargs["destination"] for call in calls] == ["discard", "quarantine"]
    assert [call.kwargs["row_data"] for call in calls] == [{"value": "discard"}, original]
    assert all(call.kwargs["node_id"] == "source-new" for call in calls)
    assert ctx.pop_pending_quarantine_validation_error_id(original) is None


@pytest.mark.parametrize(
    "corruption,reason",
    [
        ({"run_id": "foreign"}, "foreign run"),
        ({"row_id": None}, "payload or linkage"),
        ({"row_id": "missing-row"}, "ambiguous _raw"),
        ({"destination": "other-sink"}, "decision disagrees"),
        ({"error": "different error"}, "decision disagrees"),
        ({"row_hash": "f" * 64}, "payload hash mismatch"),
    ],
)
def test_replay_refuses_corrupt_quarantine_validation_ledger(corruption: dict[str, object], reason: str) -> None:
    factory, source, _row = _source_audit(payload={"_raw": None}, quarantine_run="previous-run")
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="source-token", sink_name="quarantine")
    ]
    factory.data_flow.get_validation_errors_for_run.return_value = [replace(_validation_record(None), **corruption)]

    with pytest.raises(AuditIntegrityError, match=reason):
        prepare_audited_sources(factory, "previous-run", {"primary": source})

    source.load.assert_not_called()


def test_replay_refuses_duplicate_validation_error_identity() -> None:
    factory, source, _row = _source_audit()
    error = _validation_record(None, destination="discard")
    factory.data_flow.get_validation_errors_for_run.return_value = [error, error]

    with pytest.raises(AuditIntegrityError, match="duplicate"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})


def test_replay_refuses_orphan_quarantine_validation_error() -> None:
    factory, source, _row = _source_audit()
    factory.data_flow.get_validation_errors_for_run.return_value = [replace(_validation_record(None), row_id="missing-row")]

    with pytest.raises(AuditIntegrityError, match="missing rows"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})


def test_replay_preserves_distinct_links_for_identical_quarantine_payloads() -> None:
    factory, source, first = _source_audit(payload={"_raw": ["bad"]})
    second = SimpleNamespace(**{**vars(first), "row_id": "row-2", "source_row_index": 6})
    factory.query.iter_rows_for_run.return_value = [[first, second]]
    errors = [
        _validation_record(["bad"]),
        replace(_validation_record(["bad"]), error_id="second-old", row_id="row-2", source_error_ordinal=recorded_error_ordinals()[1]),
    ]
    factory.data_flow.get_validation_errors_for_run.return_value = errors
    with patch("elspeth.engine.orchestrator.source_replay._quarantine_details", return_value=("bad value", "quarantine")):
        audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    token = CoordinationToken(run_id="replay-run", worker_id="worker:replay-run:test", leader_epoch=1)
    ctx = PluginContext(run_id="replay-run", config={}, node_id="source-new", landscape=factory.data_flow, coordination_token=token)
    factory.data_flow.record_validation_error.side_effect = ["first-new", "second-new"]

    restored = tuple(replay_source_rows(audited, ctx))

    assert [row.validation_error_id for row in restored] == ["first-new", "second-new"]
    assert [row.source_row_index for row in restored] == [5, 6]
    assert ctx.pop_pending_quarantine_validation_error_id(["bad"]) is None


@pytest.mark.parametrize(
    "violation,original",
    [
        (MissingFieldViolation(normalized_name="value", original_name="Value"), {}),
        (ExtraFieldViolation(normalized_name="value", original_name="Value"), {"value": "bad"}),
        (
            TypeMismatchViolation(normalized_name="value", original_name="Value", expected_type=int, actual_type=str, actual_value="bad"),
            {"value": "bad"},
        ),
        (
            TypeMismatchViolation(
                normalized_name="value", original_name="Value", expected_type=int, actual_type=list, actual_value=["bad"]
            ),
            {"value": ["bad"]},
        ),
    ],
)
def test_replay_preserves_owned_structured_quarantine_decisions(violation: ContractViolation, original: dict[str, object]) -> None:
    details = ValidationErrorWithContract.from_violation(violation)
    factory, source, _row = _source_audit(payload=original)
    error = replace(_validation_record(original), **asdict(details))
    factory.data_flow.get_validation_errors_for_run.return_value = [error]
    with patch("elspeth.engine.orchestrator.source_replay._quarantine_details", return_value=("bad value", "quarantine")):
        audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    token = CoordinationToken(run_id="replay-run", worker_id="worker:replay-run:test", leader_epoch=1)
    ctx = PluginContext(run_id="replay-run", config={}, node_id="source-new", landscape=factory.data_flow, coordination_token=token)
    factory.data_flow.record_validation_error.return_value = "quarantine-new"

    restored = tuple(replay_source_rows(audited, ctx))

    recorded = factory.data_flow.record_validation_error.call_args.kwargs["contract_violation"]
    assert type(recorded) is type(violation)
    assert ValidationErrorWithContract.from_violation(recorded) == details
    assert restored[0].validation_error_id == "quarantine-new"
    assert restored[0].row == original


def test_replay_refuses_failed_source_state_without_quarantine_outcome() -> None:
    factory, source, _row = _source_audit()
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [SimpleNamespace(path=TerminalPath.DEFAULT_FLOW)]

    with pytest.raises(AuditIntegrityError, match="no quarantine outcome"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})


def test_replay_keeps_valid_source_row_discarded_by_transform() -> None:
    factory, source, _row = _source_audit()
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="source-token", sink_name=None)
    ]

    plan = prepare_audited_sources(factory, "previous-run", {"primary": source})

    assert len(plan["primary"].rows) == 1
    assert not plan["primary"].rows[0].is_quarantined


def test_replay_refuses_source_quarantine_outcome_for_another_token() -> None:
    factory, source, _row = _source_audit()
    factory.query.get_tokens.return_value = [SimpleNamespace(token_id="source-token")]
    factory.query.get_node_states_for_token.return_value = [_failed_source_state()]
    factory.data_flow.get_token_outcomes_for_row.return_value = [
        SimpleNamespace(path=TerminalPath.QUARANTINED_AT_SOURCE, token_id="other-token", sink_name="quarantine")
    ]

    with pytest.raises(AuditIntegrityError, match="no quarantine outcome"):
        prepare_audited_sources(factory, "previous-run", {"primary": source})


def test_verify_detects_source_row_drift_before_returning_snapshot() -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    assert audited.schema_contract is not None
    stream_closed = False

    def live_rows() -> Iterator[SourceRow]:
        nonlocal stream_closed
        assert audited.schema_contract is not None
        try:
            yield SourceRow.valid({"value": 9}, contract=audited.schema_contract, source_row_index=5)
        finally:
            stream_closed = True

    source.load = MagicMock(spec=_bound_source_load, return_value=live_rows())
    ctx = PluginContext(run_id="verify-run", config={})

    with pytest.raises(VerificationMismatchError, match="differs from audited run"):
        _verified_reading(source, ctx, audited)

    source.load.assert_called_once_with(ctx)
    assert stream_closed


def test_verify_accepts_empty_and_quarantined_streams() -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    ctx = PluginContext(run_id="verify-run", config={})
    source.load = MagicMock(spec=_bound_source_load, return_value=iter(()))

    assert _verified_reading(source, ctx, replace(audited, rows=())) == SourceReading((), None)

    quarantined = SourceRow.quarantined({"value": "bad"}, "invalid", "quarantine", source_row_index=3)
    source.load = MagicMock(spec=_bound_source_load, return_value=iter([quarantined]))
    assert _verified_reading(source, ctx, replace(audited, rows=(quarantined,))) == SourceReading((quarantined,), None)


def test_verify_snapshots_mutable_rows_before_source_reuses_buffer() -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    assert audited.schema_contract is not None
    buffer = {"value": 7}

    def load_with_reused_buffer(_ctx: PluginContext) -> object:
        yield SourceRow.valid(buffer, contract=audited.schema_contract, source_row_index=5)
        buffer["value"] = 999

    source.load = MagicMock(spec=_bound_source_load, side_effect=load_with_reused_buffer)
    ctx = PluginContext(run_id="verify-run", config={})

    verified = _verified_reading(source, ctx, audited)

    assert verified.rows[0].row == {"value": 7}
    assert buffer == {"value": 999}


def test_verify_late_source_drift_refuses_complete_preload() -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    assert audited.schema_contract is not None
    first = SimpleNamespace(name="first", node_id="source-1", config={})
    second = SimpleNamespace(name="second", node_id="source-2", config={})
    first.load = MagicMock(spec=_bound_source_load, return_value=iter(audited.rows))
    second.load = MagicMock(
        spec=_bound_source_load, return_value=iter([SourceRow.valid({"value": 999}, contract=audited.schema_contract, source_row_index=5)])
    )

    @contextmanager
    def audited_operation(**kwargs: object) -> object:
        yield SimpleNamespace(operation=SimpleNamespace(operation_id=f"operation-{kwargs['node_id']}"))

    ctx = PluginContext(
        run_id="verify-run",
        config={},
        run_mode=RunMode.VERIFY,
        replay_from="previous-run",
        call_mode_session=SimpleNamespace(mode=RunMode.VERIFY),
    )
    token = CoordinationToken(run_id="verify-run", worker_id="worker:verify-run:test", leader_epoch=1)
    with (
        patch("elspeth.engine.orchestrator.source_replay.track_operation", side_effect=audited_operation),
        pytest.raises(VerificationMismatchError, match="differs from audited run"),
    ):
        prepare_verified_sources(
            factory,
            "verify-run",
            {"first": replace(audited, name="first"), "second": replace(audited, name="second")},
            {"first": first, "second": second},
            ctx,
            token,
        )

    first.load.assert_called_once_with(ctx)
    second.load.assert_called_once_with(ctx)


def test_verify_materializes_all_sources_once_with_source_operation_identity() -> None:
    factory, first, _row = _source_audit()
    audited_first = prepare_audited_sources(factory, "previous-run", {"primary": first})["primary"]
    second = SimpleNamespace(node_id="source-2", name="rows-2", config={})
    first.node_id = "source-1"
    observed_operations: list[str] = []

    def load_with_audit(ctx: PluginContext) -> object:
        assert ctx.operation_id is not None
        observed_operations.append(ctx.operation_id)
        return iter(audited_first.rows)

    first.load = MagicMock(spec=_bound_source_load, side_effect=load_with_audit)
    second.load = MagicMock(spec=_bound_source_load, side_effect=load_with_audit)

    @contextmanager
    def audited_operation(**kwargs: object) -> object:
        operation_id = f"operation-{kwargs['node_id']}"
        yield SimpleNamespace(operation=SimpleNamespace(operation_id=operation_id))

    ctx = PluginContext(
        run_id="verify-run",
        config={},
        run_mode=RunMode.VERIFY,
        replay_from="previous-run",
        call_mode_session=SimpleNamespace(mode=RunMode.VERIFY),
    )
    token = CoordinationToken(run_id="verify-run", worker_id="worker:verify-run:test", leader_epoch=1)
    with patch("elspeth.engine.orchestrator.source_replay.track_operation", side_effect=audited_operation) as tracked:
        verified = prepare_verified_sources(
            factory,
            "verify-run",
            {"primary": audited_first, "secondary": replace(audited_first, name="secondary")},
            {"primary": first, "secondary": second},
            ctx,
            token,
        )

    assert list(verified) == ["primary", "secondary"]
    assert verified["primary"] == SourceReading(audited_first.rows, None)
    assert verified["secondary"] == SourceReading(audited_first.rows, None)
    assert observed_operations == ["operation-source-1", "operation-source-2"]
    assert tracked.call_count == 2
    first.load.assert_called_once_with(ctx)
    second.load.assert_called_once_with(ctx)
    assert ctx.operation_id is None


@pytest.mark.parametrize("destination", ["discard", "quarantine"])
@pytest.mark.parametrize("move_discard", [False, True], ids=["unchanged", "moved-to-other-source"])
def test_verify_binds_identical_validation_decisions_to_their_source(move_discard: bool, destination: str) -> None:
    factory, source, _row = _source_audit()
    audited = prepare_audited_sources(factory, "previous-run", {"primary": source})["primary"]
    discard = ValidationErrorRecord(
        source_error_ordinal=recorded_error_ordinals()[0],
        error_id="error-1",
        run_id="previous-run",
        node_id="source-old",
        row_hash=stable_hash({"value": "bad"}),
        row_data_json='{"value":"bad"}',
        error="invalid",
        schema_mode="fixed",
        destination=destination,
        created_at=datetime.now(UTC),
    )
    first = SimpleNamespace(
        name="first", node_id="source-1", config={}, load=MagicMock(spec=_bound_source_load, return_value=iter(audited.rows))
    )
    second = SimpleNamespace(
        name="second", node_id="source-2", config={}, load=MagicMock(spec=_bound_source_load, return_value=iter(audited.rows))
    )
    factory.data_flow.get_validation_errors_for_run.return_value = [
        replace(discard, run_id="verify-run", node_id="source-1"),
        replace(discard, run_id="verify-run", node_id="source-1" if move_discard else "source-2"),
    ]
    ctx = PluginContext(
        run_id="verify-run",
        config={},
        run_mode=RunMode.VERIFY,
        replay_from="previous-run",
        call_mode_session=SimpleNamespace(mode=RunMode.VERIFY),
    )
    token = CoordinationToken(run_id="verify-run", worker_id="worker:verify-run:test", leader_epoch=1)
    expected = pytest.raises(VerificationMismatchError, match="validation decisions differ") if move_discard else nullcontext()
    with (
        patch(
            "elspeth.engine.orchestrator.source_replay.track_operation",
            return_value=nullcontext(
                SimpleNamespace(operation=SimpleNamespace(operation_id="source-load")),
            ),
        ),
        expected,
    ):
        prepare_verified_sources(
            factory,
            "verify-run",
            {
                "first": replace(audited, name="first", validation_errors=(discard,)),
                "second": replace(audited, name="second", validation_errors=(discard,)),
            },
            {"first": first, "second": second},
            ctx,
            token,
        )


def test_idle_timeout_context_preserves_verify_call_mode() -> None:
    session = SimpleNamespace(mode=RunMode.VERIFY)
    audited_sources: dict[str, object] = {}
    verified_sources: dict[str, SourceReading] = {}
    source_ctx = PluginContext(
        run_id="verify-run",
        config={},
        run_mode=RunMode.VERIFY,
        replay_from="previous-run",
        call_mode_session=session,
        audited_sources=audited_sources,
        verified_sources=verified_sources,
    )

    idle_ctx = SourceIterationDriver._idle_timeout_context(SourceIterationDriver.__new__(SourceIterationDriver), source_ctx)

    assert idle_ctx.run_mode is RunMode.VERIFY
    assert idle_ctx.replay_from == "previous-run"
    assert idle_ctx.call_mode_session is session
    assert idle_ctx.audited_sources is audited_sources
    assert idle_ctx.verified_sources is verified_sources
