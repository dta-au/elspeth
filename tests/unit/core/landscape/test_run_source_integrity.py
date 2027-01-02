"""Source-scoped recovery evidence must retain its contract and identity."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import Table, select, update
from sqlalchemy.exc import IntegrityError

from elspeth.contracts import NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.landscape.schema import nodes_table, run_sources_table, runs_table, validation_errors_table
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import RecorderSetup, SourceErrors, make_recorder_with_run, register_test_node


@pytest.fixture
def recorder_setup() -> Iterator[RecorderSetup]:
    setup = make_recorder_with_run(run_id="run-1", source_node_id="source-0", source_plugin_name="csv")
    try:
        yield setup
    finally:
        setup.db.close()


def _source_setup(setup: RecorderSetup, *, contract: bool = True) -> tuple[RecorderSetup, SchemaContract]:
    schema = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    setup.run_lifecycle.record_run_source(
        source_node_id=setup.source_node_id,
        source_name="orders",
        plugin_name="csv",
        config_hash=fake_sha256("csv"),
        lifecycle_state="exhausted",
        source_schema_json='{"type":"object"}',
        schema_contract=schema if contract else None,
        coordination_token=setup.coordination_token,
    )
    return setup, schema


def _sources(setup: RecorderSetup) -> tuple[tuple[object, ...], ...]:
    with setup.db.read_only_connection() as conn:
        return tuple(tuple(row) for row in conn.execute(select(run_sources_table)).all())


@pytest.mark.parametrize(
    "defect, message",
    [
        ("missing-json", "no schema contract"),
        ("missing-hash", "no contract hash"),
        ("wrong-hash", "contract hash mismatch"),
        ("missing-schema", "no source schema"),
    ],
)
def test_resume_refuses_incomplete_or_divergent_source_evidence(recorder_setup: RecorderSetup, defect: str, message: str) -> None:
    setup, contract = _source_setup(recorder_setup)
    valid = setup.run_lifecycle.get_run_source_resume_records(setup.run_id)
    assert valid[setup.source_node_id].schema_contract == contract
    with setup.db.write_connection() as conn:
        if defect == "missing-json":
            conn.execute(update(run_sources_table).values(schema_contract_json=None))
        elif defect == "missing-hash":
            conn.execute(update(run_sources_table).values(schema_contract_hash=None))
        elif defect == "wrong-hash":
            conn.execute(update(run_sources_table).values(schema_contract_hash="f" * 32))
        else:
            conn.execute(update(run_sources_table).values(schema_json=None))
    before = _sources(setup)
    with pytest.raises(AuditIntegrityError, match=message):
        setup.run_lifecycle.get_run_source_resume_records(setup.run_id)
    assert _sources(setup) == before


@pytest.mark.parametrize(
    "defect, message",
    [
        ("missing-row", "row does not exist"),
        ("missing-hash", "no hash"),
        ("wrong-hash", "hash mismatch"),
        ("different-contract", "Cannot overwrite"),
    ],
)
def test_backfill_refuses_missing_or_corrupt_existing_contract(recorder_setup: RecorderSetup, defect: str, message: str) -> None:
    setup, contract = _source_setup(recorder_setup)
    node_id = setup.source_node_id
    if defect == "missing-row":
        node_id = "absent-source"
    elif defect == "different-contract":
        contract = SchemaContract(mode="OBSERVED", fields=(FieldContract("id", "id", int, True, "inferred"),), locked=True)
    else:
        with setup.db.write_connection() as conn:
            if defect == "missing-hash":
                conn.execute(update(run_sources_table).values(schema_contract_hash=None))
            else:
                conn.execute(update(run_sources_table).values(schema_contract_hash="f" * 32))
    before = _sources(setup)
    with pytest.raises(AuditIntegrityError, match=message):
        setup.run_lifecycle.update_run_source_contract(
            source_node_id=node_id, schema_contract=contract, coordination_token=setup.coordination_token
        )
    assert _sources(setup) == before


def test_first_row_contract_backfill_is_idempotent_and_resume_preserves_it(recorder_setup: RecorderSetup) -> None:
    setup, contract = _source_setup(recorder_setup, contract=False)
    setup.run_lifecycle.update_run_source_contract(
        source_node_id=setup.source_node_id, schema_contract=contract, coordination_token=setup.coordination_token
    )
    after = _sources(setup)
    setup.run_lifecycle.update_run_source_contract(
        source_node_id=setup.source_node_id, schema_contract=contract, coordination_token=setup.coordination_token
    )
    assert _sources(setup) == after
    assert setup.data_flow.get_node_contracts(setup.run_id, setup.source_node_id) == (None, contract)
    assert setup.run_lifecycle.get_run_source_resume_records(setup.run_id)[setup.source_node_id].schema_contract == contract


def _publication(setup: RecorderSetup) -> tuple[object, ...]:
    with setup.db.read_only_connection() as conn:
        return tuple(conn.execute(select(table).order_by(*table.primary_key.columns)).all() for table in (run_sources_table, nodes_table))


@pytest.mark.parametrize(
    "table,column",
    [
        (run_sources_table, "schema_contract_json"),
        (run_sources_table, "schema_contract_hash"),
        (nodes_table, "output_contract_json"),
        (nodes_table, "output_contract_hash"),
    ],
)
@pytest.mark.parametrize("damage", ["absent", "invalid"])
def test_first_contract_refuses_damaged_pair(recorder_setup: RecorderSetup, table: Table, column: str, damage: str) -> None:
    setup, contract = _source_setup(recorder_setup)
    setup.data_flow.update_node_output_contract(setup.source_node_id, contract, member_token=setup.coordination_token.membership)
    with setup.db.write_connection() as conn:
        value = None if damage == "absent" else ("[]" if column in {"schema_contract_json", "output_contract_json"} else "f" * 32)
        assert conn.execute(table.update().values({column: value})).rowcount == 1
    before = _publication(setup)
    with pytest.raises(AuditIntegrityError):
        setup.run_lifecycle.update_run_source_contract(
            source_node_id=setup.source_node_id, schema_contract=contract, coordination_token=setup.coordination_token
        )
    assert _publication(setup) == before


@pytest.mark.parametrize("change", ["omit", "retype", "extend"])
def test_first_source_contract_preserves_node_fields(recorder_setup: RecorderSetup, change: str) -> None:
    setup, _ = _source_setup(recorder_setup, contract=False)
    node = setup.source_node_id
    prior = FieldContract("id", "id", int, True, "inferred")
    recorded = SchemaContract(mode="OBSERVED", fields=(prior,), locked=True)
    setup.data_flow.update_node_output_contract(node, recorded, member_token=setup.coordination_token.membership)
    fields = [FieldContract("name", "name", str, True, "inferred")]
    if change != "omit":
        fields.insert(0, prior if change == "extend" else FieldContract("id", "id", str, True, "inferred"))
    candidate = SchemaContract(mode="OBSERVED", fields=tuple(fields), locked=True)

    def publish() -> None:
        setup.run_lifecycle.update_run_source_contract(
            source_node_id=node, schema_contract=candidate, coordination_token=setup.coordination_token
        )

    if change == "extend":
        publish()
        assert setup.data_flow.get_node_contracts(setup.run_id, node) == (None, candidate)
        assert setup.run_lifecycle.get_run_source_resume_records(setup.run_id)[node].schema_contract == candidate
    else:
        before = _publication(setup)
        with pytest.raises(AuditIntegrityError):
            publish()
        assert _publication(setup) == before


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("fault", ["node", "leader", "no-candidate"])
def test_refused_publication_preserves_context_and_prior_pair(recorder_setup: RecorderSetup, replay: bool, fault: str) -> None:
    from unittest.mock import Mock

    from elspeth.contracts.errors import RunLeadershipLostError
    from elspeth.contracts.plugin_protocols import SourceProtocol
    from elspeth.contracts.types import NodeID
    from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
    from elspeth.engine.orchestrator.source_replay import AuditedSource
    from tests.fixtures.factories import make_context

    setup, prior = _source_setup(recorder_setup, contract=False)
    ctx = make_context(run_id=setup.run_id, landscape=setup.factory.plugin_audit_writer(), coordination_token=setup.coordination_token)
    ctx.contract = prior
    active = Mock(spec=SourceProtocol)
    contract = (
        None
        if fault == "no-candidate"
        else SchemaContract(mode="OBSERVED", fields=(FieldContract("id", "id", int, True, "inferred"),), locked=True)
    )
    active.get_schema_contract.return_value = contract
    audited = AuditedSource("orders", setup.source_node_id, (), contract, "{}", None, None) if replay else None
    if fault == "leader":
        setup.factory.run_coordination.release_seat(token=setup.coordination_token)
    elif fault == "node":
        with setup.db.write_connection() as conn:
            conn.exec_driver_sql("CREATE TRIGGER refuse_node BEFORE UPDATE ON nodes BEGIN SELECT RAISE(IGNORE); END")

    def publish() -> bool:
        return SourceIterationDriver._record_source_contract(
            setup.factory, NodeID(setup.source_node_id), ctx, active, audited, setup.coordination_token
        )

    before = _publication(setup)
    if fault == "no-candidate":
        assert not publish()
    else:
        with pytest.raises(RunLeadershipLostError if fault == "leader" else AuditIntegrityError):
            publish()
    assert _publication(setup) == before
    assert ctx.contract is prior
    assert active.get_schema_contract.call_count == (0 if replay else 1)


def test_fixed_registration_and_later_source_growth_remain_distinct(recorder_setup: RecorderSetup) -> None:
    from elspeth.contracts.schema import SchemaConfig

    setup = recorder_setup
    owner = setup.coordination_token
    field = FieldContract("id", "id", int, True, "declared")
    fixed = SchemaContract(mode="FIXED", fields=(field,), locked=True)
    setup.data_flow.register_node(
        "csv",
        NodeType.SOURCE,
        "1",
        {},
        node_id="fixed",
        output_contract=fixed,
        schema_config=SchemaConfig.from_dict({"mode": "fixed", "fields": ["id: int"]}),
        coordination_token=owner,
    )
    setup.run_lifecycle.record_run_source(
        source_node_id="fixed",
        source_name="fixed",
        plugin_name="csv",
        config_hash=fake_sha256("csv"),
        lifecycle_state="ready",
        schema_contract=fixed,
        coordination_token=owner,
    )
    before = _publication(setup)
    setup.run_lifecycle.update_run_source_contract(source_node_id="fixed", schema_contract=fixed, coordination_token=owner)
    assert _publication(setup) == before
    initial = SchemaContract(mode="OBSERVED", fields=(field,), locked=True)
    grown = SchemaContract(mode="OBSERVED", fields=(field, FieldContract("later", "later", str, False, "inferred")), locked=True)
    for state, contract in (("loading", initial), ("exhausted", grown)):
        setup.run_lifecycle.record_run_source(
            source_node_id=setup.source_node_id,
            source_name="orders",
            plugin_name="csv",
            config_hash=fake_sha256("csv"),
            lifecycle_state=state,
            schema_contract=contract,
            coordination_token=owner,
        )
        if state == "loading":
            setup.run_lifecycle.update_run_source_contract(
                source_node_id=setup.source_node_id, schema_contract=initial, coordination_token=owner
            )
    assert setup.data_flow.get_node_contracts(setup.run_id, setup.source_node_id) == (None, initial)
    with setup.db.read_only_connection() as conn:
        assert (
            conn.scalar(select(run_sources_table.c.schema_contract_hash).where(run_sources_table.c.source_node_id == setup.source_node_id))
            == grown.version_hash()
        )


@pytest.mark.parametrize("recorded, scoped", [(False, False), (True, False), (True, True)])
def test_single_source_resume_uses_scoped_mapping_or_legacy_resolution(recorder_setup: RecorderSetup, recorded: bool, scoped: bool) -> None:
    setup, _contract = _source_setup(recorder_setup)
    legacy = {"Order ID": "id"}
    mapping = {"Customer ID": "customer_id"}
    if recorded:
        setup.run_lifecycle.record_source_field_resolution(legacy, "v1", coordination_token=setup.coordination_token)
    if scoped:
        setup.run_lifecycle.record_run_source(
            source_node_id=setup.source_node_id,
            source_name="orders",
            plugin_name="csv",
            config_hash=fake_sha256("csv"),
            lifecycle_state="exhausted",
            field_resolution_mapping=mapping,
            coordination_token=setup.coordination_token,
        )
    expected = mapping if scoped else legacy if recorded else None
    assert setup.run_lifecycle.get_resume_field_resolution(setup.run_id) == expected


@pytest.mark.parametrize("node_id", ["missing", "transform-1"])
def test_source_metadata_cannot_bind_missing_or_non_source_node(recorder_setup: RecorderSetup, node_id: str) -> None:
    setup, _contract = _source_setup(recorder_setup)
    register_test_node(setup.data_flow, setup.run_id, "transform-1", node_type=NodeType.TRANSFORM)
    before = _sources(setup)
    with pytest.raises(AuditIntegrityError, match=r"does not exist|expected 'source'"):
        setup.run_lifecycle.record_run_source(
            source_node_id=node_id,
            source_name="invalid",
            plugin_name="csv",
            config_hash=fake_sha256("csv"),
            lifecycle_state="exhausted",
            coordination_token=setup.coordination_token,
        )
    assert _sources(setup) == before


def _refusal(setup: RecorderSetup, error: str) -> str:
    return SourceErrors(setup.data_flow).record(
        coordination_token=setup.coordination_token,
        node_id=setup.source_node_id,
        row_data={"error": error},
        error=error,
        schema_mode="parse",
        destination="discard",
    )


def _record_end(setup: RecorderSetup, lifecycle_state: str, cut_short_error_id: str | None) -> None:
    setup.run_lifecycle.record_run_source(
        source_node_id=setup.source_node_id,
        source_name="orders",
        plugin_name="csv",
        config_hash=fake_sha256("csv"),
        lifecycle_state=lifecycle_state,
        cut_short_error_id=cut_short_error_id,
        coordination_token=setup.coordination_token,
    )


def test_the_reason_is_the_refusal_that_the_source_named(recorder_setup: RecorderSetup) -> None:
    """The clock stepped back between two refusals, so the newest is not the last."""
    first, last = _refusal(recorder_setup, "one bad record"), _refusal(recorder_setup, "a quote is open")
    with recorder_setup.db.write_connection() as conn:
        earlier = select(validation_errors_table.c.created_at).where(validation_errors_table.c.error_id == first)
        moved = conn.execute(earlier).scalar_one() - timedelta(hours=1)
        conn.execute(update(validation_errors_table).where(validation_errors_table.c.error_id == last).values(created_at=moved))

    _record_end(recorder_setup, "cut_short", last)

    errors = recorder_setup.data_flow.get_validation_errors_for_run(recorder_setup.run_id)
    assert [(e.error_id, e.source_error_ordinal) for e in errors] == [(first, 0), (last, 1)]
    projection = recorder_setup.factory.run_status_projection
    assert projection.sources_cut_short(recorder_setup.run_id) == (SourceCutShort(source_name="orders", reason="a quote is open"),)


@pytest.mark.parametrize("state", ["ready", "loading", "exhausted"])
def test_only_a_source_that_was_cut_short_names_a_refusal(recorder_setup: RecorderSetup, state: str) -> None:
    refusal = _refusal(recorder_setup, "a quote is open")
    with pytest.raises(AuditIntegrityError, match="only a source that was cut short"):
        _record_end(recorder_setup, state, refusal)
    with pytest.raises(AuditIntegrityError, match="only a source that was cut short"):
        _record_end(recorder_setup, "cut_short", None)
    assert _sources(recorder_setup) == ()


def test_a_refusal_of_another_source_is_no_reason(recorder_setup: RecorderSetup) -> None:
    register_test_node(recorder_setup.data_flow, recorder_setup.run_id, "source-1", node_type=NodeType.SOURCE)
    foreign = SourceErrors(recorder_setup.data_flow).record(
        coordination_token=recorder_setup.coordination_token,
        node_id="source-1",
        row_data={"line": 3},
        error="a quote is open",
        schema_mode="parse",
        destination="discard",
    )
    for error_id in (foreign, "verr_missing"):
        with pytest.raises(AuditIntegrityError, match="is no validation error of source"):
            _record_end(recorder_setup, "cut_short", error_id)
    assert _sources(recorder_setup) == ()


@pytest.mark.parametrize("damage", [{"cut_short_error_id": None}, {"lifecycle_state": "exhausted"}, {"cut_short_error_id": "verr_missing"}])
def test_the_store_refuses_a_state_and_a_refusal_that_do_not_fit(recorder_setup: RecorderSetup, damage: dict[str, str | None]) -> None:
    _record_end(recorder_setup, "cut_short", _refusal(recorder_setup, "a quote is open"))
    with pytest.raises(IntegrityError), recorder_setup.db.write_connection() as conn:
        conn.execute(update(run_sources_table).values(**damage))


def test_a_refusal_that_moved_to_another_source_is_a_damaged_store(recorder_setup: RecorderSetup) -> None:
    refusal = _refusal(recorder_setup, "a quote is open")
    _record_end(recorder_setup, "cut_short", refusal)
    with pytest.raises(IntegrityError), recorder_setup.db.write_connection() as conn:
        conn.execute(update(validation_errors_table).values(node_id=None))
    register_test_node(recorder_setup.data_flow, recorder_setup.run_id, "source-1", node_type=NodeType.SOURCE)
    with recorder_setup.db.write_connection() as conn:
        conn.execute(update(validation_errors_table).values(node_id="source-1"))

    with pytest.raises(AuditIntegrityError, match="cut short without a recorded reason"):
        recorder_setup.factory.run_status_projection.sources_cut_short(recorder_setup.run_id)


@pytest.mark.parametrize(
    "defect, message", [("missing-run", "not found"), ("missing-manifest", "no runtime VAL"), ("binary-manifest", "expected str")]
)
def test_runtime_manifest_requires_complete_typed_audit_evidence(recorder_setup: RecorderSetup, defect: str, message: str) -> None:
    setup, _contract = _source_setup(recorder_setup)
    run_id = setup.run_id
    if defect == "missing-run":
        run_id = "missing"
    else:
        with setup.db.write_connection() as conn:
            conn.execute(update(runs_table).values(runtime_val_manifest_json=None if defect == "missing-manifest" else b"{}"))
    with setup.db.read_only_connection() as conn:
        before = tuple(conn.execute(select(runs_table)).one())
    with pytest.raises(AuditIntegrityError, match=message):
        setup.run_lifecycle.get_runtime_val_manifest(run_id)
    with setup.db.read_only_connection() as conn:
        assert tuple(conn.execute(select(runs_table)).one()) == before


def test_missing_run_cannot_return_empty_source_resolution_roster(recorder_setup: RecorderSetup) -> None:
    setup, _contract = _source_setup(recorder_setup)
    with pytest.raises(AuditIntegrityError, match="not found"):
        setup.run_lifecycle.get_source_field_resolutions("missing")
