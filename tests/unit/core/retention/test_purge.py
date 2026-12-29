"""Retained source, call, result and export evidence in a paired deployment."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from elspeth.contracts import CallStatus, CallType, Determinism, NodeType, RoutingMode, RunStatus
from elspeth.contracts import ReproducibilityGrade as Grade
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.payload_store import PayloadNotFoundError
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.checkpoint.serialization import checkpoint_dumps
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.execution.operation_payloads import prepare_operation_payload
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.core.landscape.schema import (
    aggregation_result_outputs_table,
    operations_table,
    rows_table,
    runs_table,
)
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.row_references import require_direct_on
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_ledger.uses import registered_on
from elspeth.engine.orchestrator.run_finalization import RunFinalization
from tests.fixtures.landscape import register_test_node
from tests.fixtures.public_purge import assert_refused
from tests.fixtures.retention import RetentionLandscape, RetentionRun, enrolled_landscape
from tests.helpers.payload_faults import at_owner_commit
from tests.helpers.payload_writes import owner_uses


@pytest.fixture
def deployment(tmp_path: Path) -> Iterator[RetentionLandscape]:
    with enrolled_landscape(tmp_path) as landscape:
        yield landscape


def _content(run: RetentionRun) -> set[tuple[str, str]]:
    facts = owner_uses(run.store.db, "RUN", run.leader.run_id)
    assert all(f[:4] == (run.store.binding.namespace, "RUN", run.leader.run_id, "CONTENT") for f in facts)
    return {(site, digest) for *_, site, digest in facts}


def _site(run: RetentionRun, table: str, key: str, field: str) -> str:
    return stable_hash((run.leader.run_id, table, key)) + stable_hash(field)


def _source_sites(run: RetentionRun, key: str, data: Mapping[str, object] | None, output: Mapping[str, object]) -> set[tuple[str, str]]:
    uses = {(_site(run, "operations", key, "output_data_ref"), stable_hash(output))}
    if data is not None:
        uses.add((_site(run, "operations", key, "input_data_ref"), stable_hash(data)))
    return uses


def _source(run: RetentionRun, data: Mapping[str, object] | None, output: Mapping[str, object]) -> str:
    repo = run.factory.execution
    operation = repo.begin_operation("source", "source_load", coordination_token=run.leader, input_data=data)
    repo.complete_operation(operation.operation_id, "completed", coordination_token=run.leader, output_data=output, duration_ms=1)
    return operation.operation_id


def _only_open_input(run: RetentionRun, child: str) -> None:
    with run.store.db.read_only_connection() as conn:
        op = conn.execute(select(operations_table)).one()
        assert (op.status, op.output_data_ref) == ("open", None)
    assert _content(run) == {
        ("", child),
        (_site(run, "operations", op.operation_id, "input_data_ref"), stable_hash({"snapshot_for_resume": True})),
    }


class TestSourceAdmission:
    """The writer must reject corrupt inputs before it can register source dependencies."""

    @pytest.mark.parametrize(
        "content",
        [b'{"source_snapshot_ref":', b"\xff", b"[]", b'{"source_snapshot_version":3}', None],
        ids=["malformed-json", "invalid-utf8", "nonmapping", "missing-marker", "padded-metadata"],
    )
    def test_corrupt_metadata_cannot_be_published(self, deployment: RetentionLandscape, content: bytes | None) -> None:
        run = deployment.start("invalid-metadata")
        child = run.store.store(b"sealed source rows")
        op = run.factory.execution.begin_operation(
            "source", "source_load", coordination_token=run.leader, input_data={"snapshot_for_resume": True}
        )
        if content is None:
            content = canonical_json({"source_snapshot_ref": child, "source_snapshot_version": 3}).encode() + b" " * 2048
        with pytest.raises(AuditIntegrityError, match="snapshot metadata"):
            prepare_operation_payload(
                deployment.db,
                run.store,
                run.leader,
                operation_id=op.operation_id,
                node_id="source",
                operation_type="source_load",
                content=content,
                opened=op,
            )
        assert deployment.store.exists(child)
        _only_open_input(run, child)

    @pytest.mark.parametrize(
        "version", [True, 3.0, "3", 2, 4, 3], ids=["bool", "float", "string", "legacy", "unsupported", "large-snapshot"]
    )
    def test_invalid_snapshot_shape_or_version_cannot_publish(self, deployment: RetentionLandscape, version: object) -> None:
        run = deployment.start("invalid-version")
        child = run.store.store(b"sealed source rows")
        output = {"source_snapshot_ref": child, "source_snapshot_version": version}
        if type(version) is int and version == 3:
            output["padding"] = "x" * 2048
        with pytest.raises(AuditIntegrityError, match="snapshot metadata"):
            _source(run, {"snapshot_for_resume": True}, output)
        assert deployment.store.exists(child)
        _only_open_input(run, child)

    @pytest.mark.parametrize(
        "case",
        [
            "removed-marker-small",
            "removed-marker-large",
            "shared-output-snapshot-input",
            "large-shared-output-snapshot-input",
            "large-input",
            "invalid-input-flag",
            "malformed-input",
            "nonmapping-input",
            "mismatched-input-hash",
            "missing-input-ref",
            "missing-input",
        ],
    )
    def test_invalid_classification_cannot_publish_an_ordinary_output(self, deployment: RetentionLandscape, case: str) -> None:
        run = deployment.start("invalid-input")
        data: dict[str, object] = {"source_plugin": "json", "snapshot_for_resume": True}
        small = case in ("removed-marker-small", "shared-output-snapshot-input")
        output = {"other_output": "x" * (1 if small else 2048)}
        shared = case in ("shared-output-snapshot-input", "large-shared-output-snapshot-input")
        if shared:
            _source(run, {"source_plugin": "csv"}, output)
        if case == "large-input":
            data = {"padding": "x" * 2048}
        if case == "invalid-input-flag":
            data["snapshot_for_resume"] = "true"
        repo = run.factory.execution
        if case in ("malformed-input", "nonmapping-input"):
            # Inject the producer fault before hashing so the real store verifies
            # the bad document and the bounded classifier must reject it.
            bad = "{" if case == "malformed-input" else "[]"
            with patch("elspeth.core.landscape.execution.operations.canonical_json", return_value=bad):
                opened = repo.begin_operation("source", "source_load", coordination_token=run.leader, input_data=data)
            key = sha256(bad.encode()).hexdigest()
            assert deployment.store.retrieve(key) == bad.encode()
        else:
            opened = repo.begin_operation("source", "source_load", coordination_token=run.leader, input_data=data)
            key = stable_hash(data)
        assert opened.input_data_ref == key
        if case in ("mismatched-input-hash", "missing-input-ref"):
            with deployment.db.write_connection() as conn:
                target = operations_table.update().where(operations_table.c.operation_id == opened.operation_id)
                if case == "mismatched-input-hash":
                    conn.execute(target.values(input_data_hash=stable_hash({"wrong": "hash"})))
                else:
                    conn.execute(target.values(input_data_ref=None))
        before = _content(run)
        if case == "missing-input":
            deployment.damage_file(key)

        def complete() -> None:
            repo.complete_operation(opened.operation_id, "completed", output_data=output, coordination_token=run.leader, duration_ms=1)

        if case in ("malformed-input", "nonmapping-input"):
            from elspeth.core.payload_ledger import files

            with patch.object(files, "read", wraps=files.read) as read, pytest.raises(AuditIntegrityError, match="snapshot input"):
                complete()
            read.assert_called_once()
            assert read.call_args.args[1] == key and read.call_args.kwargs["max_bytes"] == 1024
        elif case == "missing-input":
            with pytest.raises(MissingPayloadError):
                complete()
        else:
            with pytest.raises(AuditIntegrityError, match=r"snapshot input|open operation"):
                complete()
        with deployment.db.read_only_connection() as conn:
            assert conn.execute(
                select(operations_table.c.status, operations_table.c.output_data_ref).where(
                    operations_table.c.operation_id == opened.operation_id
                )
            ).one() == ("open", None)
        assert _content(run) == before
        if shared:
            assert deployment.store.exists(stable_hash(output))


def test_rollback_leaves_no_registration_or_right_to_read(deployment: RetentionLandscape) -> None:
    run = deployment.start("rollback")
    data = {"uncommitted": True}
    digest = stable_hash(data)

    def interrupt() -> None:
        raise RuntimeError("owner rollback")

    with at_owner_commit(deployment.db, interrupt), pytest.raises(RuntimeError, match="owner rollback"):
        run.row(0, data)
    with deployment.db.read_only_connection() as conn:
        assert conn.execute(select(rows_table)).first() is None
    assert not _content(run)
    assert deployment.store.retrieve(digest) == canonical_json(data).encode()
    with pytest.raises(PayloadNotFoundError):
        run.store.read_registered(digest, declared=False)
    assert not _content(run)
    assert run.row(0, data) == digest


class TestSourceRetention:
    @pytest.mark.parametrize("field", ["input_data_ref", "output_data_ref"])
    def test_sibling_row_cannot_replace_the_published_source_reference(self, deployment: RetentionLandscape, field: str) -> None:
        run = deployment.start("mismatch")
        data, output = {"source_plugin": "json"}, {"other_output": "ordinary"}
        operation = _source(run, data, output)
        sibling = run.row(0, {"different": "payload"})
        run.finish()
        expected = _source_sites(run, operation, data, output)
        assert expected <= _content(run)
        with deployment.db.write_connection() as conn:
            target = operations_table.update().where(operations_table.c.operation_id == operation)
            updated = conn.execute(target.values({field: sibling, field.removesuffix("_ref") + "_hash": sibling}))
            assert updated.rowcount == 1
        reader = DiagnosticPayloadStore(deployment.db, deployment.store.base_path, run_id="mismatch")
        with deployment.db.read_only_connection() as conn:
            changed = conn.execute(select(operations_table)).one()
            with pytest.raises(AuditIntegrityError, match="direct payload site"):
                require_direct_on(conn, reader, stable_hash(("mismatch", "operations", operation)), field, changed._mapping[field])
        assert expected <= _content(run)
        assert deployment.store.exists(sibling)

    def test_literal_metadata_key_is_ordinary_current_json(self, deployment: RetentionLandscape) -> None:
        run = deployment.start("literal")
        output = {"__elspeth_canonical_type__": {"literal": True}}
        op = _source(run, None, output)
        run.finish()
        assert _content(run) == _source_sites(run, op, None, output)
        assert deployment.store.retrieve(stable_hash(output)) == canonical_json(output).encode()

    @pytest.mark.parametrize("data", [None, {"source_plugin": "json"}, {"snapshot_for_resume": False}])
    @pytest.mark.parametrize("size", [1, 2048])
    def test_ordinary_source_output_and_its_optional_input(
        self, deployment: RetentionLandscape, data: dict[str, object] | None, size: int
    ) -> None:
        run = deployment.start("ordinary")
        output = {"other_output": "x" * size}
        op = _source(run, data, output)
        run.finish()
        assert _content(run) == _source_sites(run, op, data, output)
        for _, key in _content(run):
            assert sha256(deployment.store.retrieve(key)).hexdigest() == key

    @pytest.mark.parametrize("size", [1, 2048])
    @pytest.mark.parametrize("other_owner", ["row", "operation"])
    def test_retained_output_protects_its_classification_input(self, deployment: RetentionLandscape, size: int, other_owner: str) -> None:
        first = deployment.start("expired")
        first_input = {"source_plugin": "json"}
        output = {"other_output": "x" * size}
        op = _source(first, first_input, output)
        first.finish()
        second = deployment.start("recent")
        if other_owner == "row":
            assert second.row(0, output) == stable_hash(output)
            with deployment.db.read_only_connection() as conn:
                row = conn.execute(select(rows_table.c.row_id)).scalar_one()
            expected = {(_site(second, "rows", row, "source_data_ref"), stable_hash(output))}
        else:
            second_input = {"source_plugin": "csv"}
            other = _source(second, second_input, output)
            expected = _source_sites(second, other, second_input, output)
        second.finish()
        assert _content(first) == _source_sites(first, op, first_input, output)
        assert _content(second) == expected
        assert deployment.store.retrieve(stable_hash(output)) == canonical_json(output).encode()

    @pytest.mark.parametrize("cycle", [False, True], ids=["chain", "cycle"])
    def test_shared_inputs_and_outputs_retain_all_sites(self, deployment: RetentionLandscape, cycle: bool) -> None:
        values = [{"source_plugin": name} for name in ("left", "middle", "right", "active")]
        for name, pairs in (("first", [(0, 1), (1, 2)] + ([(2, 0)] if cycle else [])), ("current", [(2, 3)])):
            run = deployment.start(name)
            expected = set()
            for left, right in pairs:
                op = _source(run, values[left], values[right])
                expected.update(_source_sites(run, op, values[left], values[right]))
            run.finish()
            assert _content(run) == expected

    @pytest.mark.parametrize("missing", [False, True])
    def test_snapshot_child_has_its_own_site_even_if_metadata_is_lost(self, deployment: RetentionLandscape, missing: bool) -> None:
        run = deployment.start("snapshot")
        expected = set()
        for index in range(2):
            data = {"source": index}
            child = run.store.store(canonical_json(data).encode())
            output = {"source_snapshot_ref": child, "source_snapshot_version": 3}
            op = _source(run, None, output)
            expected.update(_source_sites(run, op, None, output))
            expected.update({("", child), (_site(run, "operations", op, "source_snapshot_ref"), child)})
            if missing:
                deployment.damage_file(stable_hash(output))
            output["source_snapshot_ref"] = stable_hash({"different": "child"})
            assert deployment.store.retrieve(child) == canonical_json(data).encode()
        run.finish()
        assert _content(run) == expected
        shared = deployment.start("other")
        assert shared.row(0, {"source": 1}) == stable_hash({"source": 1})
        shared.finish()
        assert _content(run) == expected


def _source_graph() -> ExecutionGraph:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="loader")
    return graph


class TestPublishedReferences:
    def test_operation_and_state_calls_routing_and_rows_follow_exact_owners(self, deployment: RetentionLandscape) -> None:
        graph = _source_graph()
        graph.add_node("transform", node_type=NodeType.TRANSFORM, plugin_name="transform")
        graph.add_node("gate", node_type=NodeType.GATE, plugin_name="route")
        graph.add_node("sink", node_type=NodeType.SINK, plugin_name="json")
        graph.add_edge("source", "transform", label="continue")
        graph.add_edge("transform", "gate", label="continue")
        graph.add_edge("gate", "sink", label="left", mode=RoutingMode.COPY)
        run = deployment.start("expired", graph=graph)
        flow, execution, leader = run.factory.data_flow, run.factory.execution, run.leader
        flow.register_node(
            "transform",
            NodeType.TRANSFORM,
            "1",
            {},
            node_id="transform",
            determinism=Determinism.NON_DETERMINISTIC,
            coordination_token=leader,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        )
        for name, kind in (("gate", NodeType.GATE), ("sink", NodeType.SINK)):
            register_test_node(flow, leader.run_id, name, node_type=kind)
        edge = flow.register_edge("gate", "sink", "left", RoutingMode.COPY, coordination_token=leader)
        op_input, op_output = {"input": "shared"}, {"output": 2}
        op = execution.begin_operation("source", "runtime_preflight", input_data=op_input, coordination_token=leader)
        shared_response = {"answer": "operation"}
        call = execution.record_operation_call(
            op.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"ask": "operation"}),
            RawCallPayload(shared_response),
            effect_class=CallEffect.READS,
            coordination_token=leader,
        )
        execution.complete_operation(op.operation_id, "completed", coordination_token=leader, output_data=op_output, duration_ms=1)
        data = {"value": 100}
        row, token = flow.create_row_with_token("source", 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader)
        member = leader.membership
        work = run.factory.scheduler.enqueue_ready_claimed(
            member_token=member,
            token_id=token.token_id,
            row_id=row.row_id,
            node_id="transform",
            step_index=1,
            ingest_sequence=0,
            row_payload_json=serialize_row_payload(PipelineRow(data, SchemaContract(mode="OBSERVED", fields=(), locked=True))),
            lease_owner=member.worker_id,
            lease_seconds=300,
        )
        state = execution.begin_node_state(token.token_id, "transform", 1, data, member_token=member)
        state_call = execution.record_call(
            state.state_id,
            0,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"ask": "state"}),
            RawCallPayload({"answer": "state"}),
            effect_class=CallEffect.READS,
            member_token=member,
            work_item=work,
        )
        gate = execution.begin_node_state(token.token_id, "gate", 2, data, member_token=member)
        route = execution.record_routing_event(
            gate.state_id, edge.edge_id, RoutingMode.COPY, {"condition": "x", "result": "true"}, member_token=member
        )
        run.finish(RunStatus.FAILED, grade=Grade.REPLAY_REPRODUCIBLE)
        recent = deployment.start("recent")
        assert recent.row(0, shared_response) == call.response_ref
        recent_op = recent.factory.execution.begin_operation(
            "source", "runtime_preflight", input_data=op_input, coordination_token=recent.leader
        )
        recent.factory.execution.complete_operation(recent_op.operation_id, "completed", coordination_token=recent.leader, duration_ms=1)
        recent.finish()

        shared = {stable_hash(op_input), stable_hash(shared_response)}
        expired = {
            stable_hash(data),
            stable_hash(op_output),
            stable_hash({"ask": "operation"}),
            stable_hash({"ask": "state"}),
            stable_hash({"answer": "state"}),
            stable_hash({"condition": "x", "result": "true"}),
        }
        assert {
            row.source_data_ref,
            stable_hash(op_output),
            call.request_ref,
            state_call.request_ref,
            state_call.response_ref,
            route.reason_ref,
        } == expired
        expected = {
            (_site(run, "operations", op.operation_id, "input_data_ref"), stable_hash(op_input)),
            (_site(run, "operations", op.operation_id, "output_data_ref"), stable_hash(op_output)),
            (_site(run, "rows", row.row_id, "source_data_ref"), stable_hash(data)),
            (_site(run, "routing_events", route.event_id, "reason_ref"), stable_hash({"condition": "x", "result": "true"})),
        }
        for record, call_kind in ((call, "operation"), (state_call, "state")):
            expected.add((_site(run, "calls", record.call_id, "request_ref"), stable_hash({"ask": call_kind})))
            expected.add((_site(run, "calls", record.call_id, "response_ref"), stable_hash({"answer": call_kind})))
        assert _content(run) == expected
        with deployment.db.read_only_connection() as conn:
            recent_row = conn.execute(select(rows_table.c.row_id).where(rows_table.c.run_id == "recent")).scalar_one()
            grades = dict(conn.execute(select(runs_table.c.run_id, runs_table.c.reproducibility_grade)).tuples().all())
        assert grades == {"expired": Grade.REPLAY_REPRODUCIBLE, "recent": Grade.FULL_REPRODUCIBLE}
        assert _content(recent) == {
            (_site(recent, "rows", recent_row, "source_data_ref"), stable_hash(shared_response)),
            (_site(recent, "operations", recent_op.operation_id, "input_data_ref"), stable_hash(op_input)),
        }
        assert all(deployment.store.exists(key) for key in shared | expired)

    def test_expanded_token_envelopes_follow_all_owners(self, deployment: RetentionLandscape) -> None:
        graph = _source_graph()
        graph.add_node("expand", node_type=NodeType.TRANSFORM, plugin_name="split")
        graph.add_edge("source", "expand", label="continue")

        def expand(run: RetentionRun, values: list[int]) -> list[str]:
            flow, leader = run.factory.data_flow, run.leader
            register_test_node(flow, leader.run_id, "expand", plugin_name="split")
            row, token = flow.create_row_with_token(
                "source", 0, {"input": leader.run_id}, source_row_index=0, ingest_sequence=0, coordination_token=leader
            )
            contract = SchemaContract(mode="OBSERVED", fields=(), locked=True)
            children, _ = flow.expand_token(
                TokenRef(token_id=token.token_id, run_id=leader.run_id),
                row.row_id,
                [{"n": i} for i in values],
                member_token=leader.membership,
                node_id="expand",
                output_contract=contract,
                step_in_pipeline=1,
            )
            refs = [
                sha256(checkpoint_dumps({"data": {"n": i}, "contract": contract.to_checkpoint_format()}).encode()).hexdigest()
                for i in values
            ]
            assert [child.token_data_ref for child in children] == refs
            assert _content(run) == {(_site(run, "rows", row.row_id, "source_data_ref"), stable_hash({"input": leader.run_id}))} | {
                (_site(run, "tokens", child.token_id, "token_data_ref"), ref) for child, ref in zip(children, refs, strict=True)
            }
            return refs

        old = deployment.start("old", graph=graph)
        first, shared = expand(old, [0, 1])
        old.finish(RunStatus.FAILED)
        new = deployment.start("new", graph=graph)
        assert expand(new, [1]) == [shared]
        new.finish(RunStatus.FAILED)
        assert first != shared and deployment.store.exists(first) and deployment.store.exists(shared)

    def test_aggregation_outputs_keep_their_distinct_envelopes_and_nested_roles(self, deployment: RetentionLandscape) -> None:
        from tests.fixtures.payload_results import _Writer

        graph = _source_graph()
        graph.add_node("aggregate", node_type=NodeType.AGGREGATION, plugin_name="count_agg")
        graph.add_node("reader", node_type=NodeType.TRANSFORM, plugin_name="blob_text_expand", config={"blob_ref_field": "blob_ref"})
        graph.add_edge("source", "aggregate", label="continue")
        graph.add_edge("aggregate", "reader", label="continue")
        run = deployment.start("aggregate-run", graph=graph)
        leader, flow = run.leader, run.factory.data_flow
        register_test_node(flow, leader.run_id, "aggregate", node_type=NodeType.AGGREGATION, plugin_name="count_agg")
        register_test_node(flow, leader.run_id, "reader", plugin_name="blob_text_expand")
        source = run.store.store(b"source")
        for index in range(2):
            flow.create_row_with_token(
                "source",
                index,
                {"blob_ref": source, "source": index},
                token_id=f"tok-{index}",
                row_id=f"row-{index}",
                coordination_token=leader,
                ingest_sequence=index,
                source_row_index=index,
            )
        writer = _Writer(deployment.db, run.factory, run.store, leader)
        writer.start_batch()
        routed = run.store.store(b"routed")
        prior = owner_uses(deployment.db, "RUN", leader.run_id)
        receipt = writer.complete(run.factory, routed)
        run.finish(RunStatus.FAILED)
        with deployment.db.read_only_connection() as conn:
            refs = set(conn.scalars(select(aggregation_result_outputs_table.c.token_data_ref)))
        contract = SchemaContract(mode="OBSERVED", fields=(), locked=True).to_checkpoint_format()
        expected = tuple(
            sha256(checkpoint_dumps({"data": {"blob_ref": routed, "ordinal": i}, "contract": contract}).encode()).hexdigest()
            for i in range(2)
        )
        assert tuple(receipt.output_refs) == expected and refs == set(expected)
        assert owner_uses(deployment.db, "RUN", leader.run_id) == prior | writer.expected_outputs(expected, routed)
        assert all(deployment.store.exists(key) for key in refs | {routed, source})

    def test_export_ownership_and_contents_survive_refusal(self, deployment: RetentionLandscape) -> None:
        expected: dict[str, str] = {}
        runs = {run_id: deployment.start(run_id, determinism=Determinism.IO_READ) for run_id in ("a", "b", "c")}
        for run_id, run in runs.items():
            expected[run_id] = run.row(0, {"row": run_id})
            run.finish(grade=Grade.REPLAY_REPRODUCIBLE)
        coordination = RunCoordinationRepository(deployment.db.engine)
        seat = coordination.acquire_export_leadership(
            run_id="b", worker_id=mint_worker_id("b"), window_seconds=60, payload_binding=runs["b"].store.binding
        )
        try:
            before = {name: _content(run) for name, run in runs.items()}
            assert_refused(["--managed", "purge", "--yes"])
            assert all(deployment.store.exists(key) for key in expected.values())
            owner = coordination.seat_holder(run_id="b")
            assert owner is not None and owner.leader_worker_id == seat.worker_id
            with deployment.db.read_only_connection() as conn:
                r = runs_table.c
                grades = dict(conn.execute(select(r.run_id, r.reproducibility_grade)).tuples().all())
                assert grades == dict.fromkeys(runs, Grade.REPLAY_REPRODUCIBLE)
        finally:
            coordination.release_seat(token=seat)
        assert coordination.seat_holder(run_id="b") is None
        assert_refused(["--managed", "purge", "--yes"])
        assert {name: _content(run) for name, run in runs.items()} == before
        for name, digest in expected.items():
            assert {key for _, key in before[name]} == {digest}
            assert deployment.store.retrieve(digest) == canonical_json({"row": name}).encode()


def test_registered_content_over_sqlite_bind_limit(deployment: RetentionLandscape) -> None:
    run = deployment.start("many")
    keys = [run.store.store(f"candidate-{i}".encode()) for i in range(1051)]
    run.finish()
    with deployment.db.read_only_connection() as conn:
        sqlite = conn.connection.driver_connection
        assert isinstance(sqlite, sqlite3.Connection)
        original = sqlite.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        try:
            assert sqlite.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) == 999
            with pytest.raises(OperationalError, match="too many SQL variables"):
                conn.exec_driver_sql("SELECT 1 WHERE 1 IN (" + ",".join(["?"] * 1000) + ")", (1,) * 1000)
            assert registered_on(conn, run.store.binding.namespace, keys, run_id="many") == frozenset(keys)
        finally:
            sqlite.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, original)
    assert _content(run) == {("", key) for key in keys}
    assert deployment.store.exists(keys[-1])


def _stage(run: RetentionRun, data: bytes) -> str:
    key = sha256(data).hexdigest()
    run.store.verify((key,), content={key: data})
    return key


@pytest.mark.parametrize("failing", ["settle", "settle_and_finalize"])
def test_a_failure_to_register_staged_payloads_never_replaces_the_end_of_the_run(deployment: RetentionLandscape, failing: str) -> None:
    run = deployment.start("ends")
    key = _stage(run, b"never published")
    finalization = RunFinalization()
    with patch.object(
        RunPayloadStore, "settle_staged", autospec=True, side_effect=OperationalError("settle", None, Exception("down"))
    ) as settle:
        if failing == "settle":
            finalization.finalize(run.factory, RunStatus.COMPLETED, coordination_token=run.leader)
        else:
            # The error of the terminal write is the one the caller sees.
            with (
                patch.object(type(run.factory.run_lifecycle), "finalize_run", autospec=True, side_effect=LookupError("terminal write")),
                pytest.raises(LookupError, match="terminal write"),
            ):
                finalization.finalize(run.factory, RunStatus.FAILED, coordination_token=run.leader)
    assert settle.call_count == 1
    assert finalization.status is (RunStatus.COMPLETED if failing == "settle" else RunStatus.RUNNING)
    # Nothing was registered, so the file stays one that no row names.
    assert not _content(run)
    assert deployment.store.exists(key)


def test_orderly_end_registers_only_its_own_staged_files(deployment: RetentionLandscape) -> None:
    run, other = deployment.start("ends"), deployment.start("goes-on")
    run.row(0, {"value": "published"})
    before = _content(run)
    keys = {_stage(run, f"never-published-{i}".encode()) for i in range(130)}
    theirs = _stage(other, b"staged by a run that goes on")
    assert _content(run) == before and not _content(other)
    RunFinalization().finalize(run.factory, RunStatus.COMPLETED, coordination_token=run.leader)
    run.factory.run_coordination.release_seat(token=run.leader)
    assert _content(run) == before | {("", key) for key in keys}
    assert not _content(other)
    assert all(deployment.store.exists(key) for key in keys | {theirs})
