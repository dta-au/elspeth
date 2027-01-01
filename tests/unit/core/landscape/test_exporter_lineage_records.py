"""WS1b Phase B flip: export records carry lineage_path, not the retired
tri-fields, and the two new unified-lineage record types round-trip."""


def test_token_export_record_carries_lineage_path_not_tri_fields() -> None:
    from elspeth.contracts.export_records import TokenExportRecord

    keys = set(TokenExportRecord.__annotations__)
    assert "lineage_path" in keys
    assert {"branch_name", "fork_group_id", "expand_group_id"} & keys == set()
    assert "join_group_id" in keys  # merge event — kept


def test_token_outcome_export_record_drops_retired_columns() -> None:
    from elspeth.contracts.export_records import TokenOutcomeExportRecord

    keys = set(TokenOutcomeExportRecord.__annotations__)
    assert {"fork_group_id", "join_group_id", "expand_group_id", "expected_branches_json"} & keys == set()


def test_group_loss_export_record_mirrors_the_ledger_ddl() -> None:
    from elspeth.contracts.export_records import GroupLossExportRecord

    assert set(GroupLossExportRecord.__annotations__) == {
        "record_type",
        "loss_id",
        "run_id",
        "closer_name",
        "group_id",
        "member_key",
        "token_id",
        "reason",
        "recorded_by",
        "recorded_at",
        "adopted_epoch",
    }


def test_fork_coalesce_export_round_trips_lineage_path_and_group_records() -> None:
    """Run a real fork->coalesce pipeline through the exporter and assert every
    fork-child token record carries a lineage_path matching its persisted
    token_lineage_frames rows, and each group_record row round-trips."""
    from elspeth.contracts.audit import TokenRef
    from elspeth.contracts.enums import NodeType
    from elspeth.contracts.schema_contract import SchemaContract
    from elspeth.core.landscape.exporter import LandscapeExporter
    from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run, register_test_node

    setup = make_recorder_with_run(run_id="run-export-1", source_node_id="source-0", source_plugin_name="csv")
    db, factory = setup.db, setup.factory
    register_test_node(factory.data_flow, setup.run_id, "fork-0", node_type=NodeType.GATE, plugin_name="gate")

    authority = leader_coordination_token(factory, setup.run_id)
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=authority,
        source_node_id="source-0",
        row_index=0,
        data={"col": "val"},
        source_row_index=0,
        ingest_sequence=0,
    )
    work_item = factory.scheduler.enqueue_ready_claimed(
        member_token=authority.membership,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id="fork-0",
        step_index=1,
        ingest_sequence=0,
        row_payload_json='{"col":"val"}',
        lease_owner=authority.worker_id,
        lease_seconds=300,
    )
    children, fork_group_id = factory.data_flow.fork_token(
        member_token=authority.membership,
        work_item=work_item,
        parent_ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        row_id=row.row_id,
        branches=["a", "b"],
    )
    minimal_contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    factory.data_flow.coalesce_tokens(
        coalesce_node_id="merge",
        step_in_pipeline=2,
        coordination_token=authority,
        parent_refs=[TokenRef(token_id=c.token_id, run_id=setup.run_id) for c in children],
        row_id=row.row_id,
        merged_payload={"merged": True},
        merged_contract=minimal_contract,
    )

    exporter = LandscapeExporter(db, compartment_id="test-compartment")
    records = list(exporter._iter_records(setup.run_id))

    token_records = {r["token_id"]: r for r in records if r["record_type"] == "token"}
    for child in children:
        record = token_records[child.token_id]
        expected_path = [[frame.kind.value, frame.group_id, frame.member_key] for frame in child.lineage_path]
        assert record["lineage_path"] == expected_path
        assert record["lineage_path"][-1][0] == "fork"
        assert record["lineage_path"][-1][1] == fork_group_id

    group_records = [r for r in records if r["record_type"] == "group_record"]
    assert any(g["group_id"] == fork_group_id and g["kind"] == "fork" and g["member_count"] == 2 for g in group_records)
    # META-38: a real fork opener carries no release fact.
    assert [g["closes_group_id"] for g in group_records if g["group_id"] == fork_group_id] == [None]


def test_collect_release_export_carries_the_written_release_fact() -> None:
    """META-38: the exported group_record for a collector RELEASE group
    names the group it closed (closes_group_id); the closed expand group's
    own record carries None."""
    from elspeth.contracts.audit import TokenRef
    from elspeth.contracts.schema_contract import SchemaContract
    from elspeth.core.landscape.exporter import LandscapeExporter
    from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run

    setup = make_recorder_with_run(run_id="run-export-2", source_node_id="source-0", source_plugin_name="csv")
    db, factory = setup.db, setup.factory
    authority = leader_coordination_token(factory, setup.run_id)
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=authority, source_node_id="source-0", row_index=0, data={"col": "val"}, source_row_index=0, ingest_sequence=0
    )
    contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
    members, expand_group_id = factory.data_flow.expand_token(
        member_token=authority.membership,
        parent_ref=TokenRef(token_id=token.token_id, run_id=setup.run_id),
        row_id=row.row_id,
        child_payloads=[{"i": 0}, {"i": 1}],
        output_contract=contract,
    )
    committed = factory.data_flow.collect_tokens(
        coordination_token=authority,
        member_refs=[TokenRef(token_id=m.token_id, run_id=setup.run_id) for m in members],
        group_id=expand_group_id,
        collector_node_id="collector-0",
        output_payloads=[{"assembled": True}],
        output_contracts=[contract],
    )

    records = list(LandscapeExporter(db, compartment_id="test-compartment")._iter_records(setup.run_id))
    by_group = {g["group_id"]: g for g in records if g["record_type"] == "group_record"}
    assert by_group[committed.release_group_id]["closes_group_id"] == expand_group_id
    assert by_group[expand_group_id]["closes_group_id"] is None
