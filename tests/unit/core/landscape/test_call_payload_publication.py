"""Call references and publication provenance under the actual business fences."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import Connection, Insert, Update, event, select
from sqlalchemy.engine.interfaces import ExecutionContext

from elspeth.contracts import Call, CallStatus, CallType, Determinism, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, SchedulerLeaseLostError
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.core.landscape.schema import calls_table, run_coordination_events_table, run_coordination_table, token_work_items_table
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_coordination_token
from tests.fixtures.payload_calls import _REQUEST, _RESPONSE, _RUN, _existing_request, _Run, _run
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.payload_ledger.test_dependencies import _receipt


@pytest.fixture
def call_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'calls.db'}"


def _coverage(db: LandscapeDB) -> set[tuple[str, str]]:
    with db.read_only_connection() as conn:
        prefixes = {stable_hash((_RUN, "calls", key)) for key in conn.scalars(select(calls_table.c.call_id))}
        return {
            (site, digest)
            for site, digest in conn.execute(select(uses.c.site, uses.c.digest).where(uses.c.owner_id == _RUN, uses.c.purpose == "CONTENT"))
            if site[:64] in prefixes
        }


def _fields(key: str, **fields: str) -> set[tuple[str, str]]:
    return {(stable_hash((_RUN, "calls", key)) + stable_hash(field), digest) for field, digest in fields.items()}


def _only_refusal(run: _Run) -> dict[str, object]:
    events = run_coordination_events_table.c
    with run.db.read_only_connection() as conn:
        assert conn.execute(select(calls_table)).all() == []
        contexts = [
            json.loads(row)
            for row in conn.scalars(select(events.context_json).where(events.run_id == _RUN, events.event_type == "fence_refusal"))
        ]
    assert not _coverage(run.db)
    [refusal] = [context for context in contexts if "refused_call" in context]
    assert type(refusal) is dict
    return refusal


class CallPublicationCases:
    @pytest.mark.parametrize("scenario", ["generated", "supplied", "inconsistent", "missing", "rollback"])
    def test_pdf_pages_publish_with_response(self, call_url: str, tmp_path: Path, scenario: str) -> None:
        with _run(call_url, tmp_path, pdf=True) as run:
            setup = run.factory
            plan = run.store.dependencies
            assert plan is not None
            producer = RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)
            setup.data_flow.register_node(
                plugin_name="pdf_rasterize",
                node_type=NodeType.TRANSFORM,
                node_id="read",
                plugin_version="1.0",
                config={"page_number_field": "n", "page_blob_ref_field": "output"},
                determinism=Determinism.IO_READ,
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=run.token,
            )
            row = {"blob_ref": run.store.store(b"input")}
            _, token = setup.data_flow.create_row_with_token(
                "source", 0, row, source_row_index=0, ingest_sequence=0, coordination_token=run.token
            )
            member = run.token.membership
            item = setup.scheduler.enqueue_ready_claimed(
                member_token=member,
                token_id=token.token_id,
                row_id=token.row_id,
                node_id="read",
                step_index=1,
                ingest_sequence=0,
                row_payload_json=serialize_row_payload(PipelineRow(row, SchemaContract(mode="OBSERVED", fields=(), locked=True))),
                lease_owner=member.worker_id,
                lease_seconds=300,
            )
            state = setup.execution.begin_node_state(token.token_id, "read", 1, row, member_token=member)
            receipt = _receipt()
            # Equal content still occupies two different page positions.
            pages = [producer.store(f"page-{index}".encode()) for index in range(5)]
            pages.append(pages[0])
            if scenario == "missing":
                pages[-1] = sha256(b"missing-page").hexdigest()
            receipt["page_count"] = len(pages)
            receipt["rendered"] = [{**receipt["rendered"][0], "page_ref": ref, "page_number": index} for index, ref in enumerate(pages, 1)]
            receipt["rows"] = [{"n": index, "output": ref} for index, ref in enumerate(pages, 1)]
            if scenario == "inconsistent":
                receipt["rendered"][0]["page_ref"] = pages[1]
            response = canonical_json(receipt).encode()
            supplied = producer.store(response) if scenario == "supplied" else None
            baseline = owner_uses(run.db, "RUN", _RUN)

            def record() -> Call:
                return setup.execution.record_call(
                    state.state_id,
                    0,
                    CallType.FILESYSTEM,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    RawCallPayload(receipt),
                    member_token=member,
                    work_item=item,
                    response_ref=supplied,
                )

            def refuse_pages(
                conn: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool
            ) -> None:
                if context.compiled is None:
                    return
                statement_obj = context.compiled.statement
                if isinstance(statement_obj, Insert) and statement_obj.table is uses:
                    raise AuditIntegrityError("refuse page declaration")

            if scenario == "inconsistent":
                with pytest.raises(AuditIntegrityError, match="PDF receipt differs"):
                    record()
                with run.db.read_only_connection() as conn:
                    assert conn.execute(select(calls_table)).all() == []
                assert owner_uses(run.db, "RUN", _RUN) == baseline
                return
            if scenario in ("missing", "rollback"):
                if scenario == "rollback":
                    event.listen(run.db.engine, "before_cursor_execute", refuse_pages)
                with pytest.raises(LandscapePostCommitError) as caught:
                    record()
                if scenario == "rollback":
                    assert str(caught.value.__cause__) == "refuse page declaration"
                assert owner_uses(run.db, "RUN", _RUN) == baseline
                with run.db.read_only_connection() as conn:
                    assert conn.execute(select(calls_table.c.request_ref, calls_table.c.response_ref)).one() == (None, None)
                rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
                assert [row["response_ref"] for row in rows if "request_ref" in row] == [None]
                return

            call = record()
            assert call.response_ref == sha256(response).hexdigest()
            expected = _fields(call.call_id, request_ref=sha256(_REQUEST).hexdigest(), response_ref=sha256(response).hexdigest())
            for index, digest in enumerate(pages):
                expected.update(_fields(call.call_id, **{canonical_json(["pdf", "read", "rendered.page_ref", index]): digest}))
            assert _coverage(run.db) == expected

    @pytest.mark.parametrize("bound", [False, True])
    def test_runnable_refuses_storeless_and_ephemeral_call_writers(self, call_url: str, tmp_path: Path, bound: bool) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            writer = RecorderFactory(run.db, payload_store=MockPayloadStore() if bound else None)
            with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
                writer.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({}),
                    effect_class=CallEffect.READS,
                    coordination_token=run.token,
                )
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []

    def test_audit_only_refuses_unbound_filesystem_store(self, call_url: str, tmp_path: Path) -> None:
        with LandscapeDB.from_url(call_url) as db:
            setup = RecorderFactory(db)
            setup.run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=_RUN,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
                leader_worker_id=mint_worker_id(_RUN),
            )
            token = leader_coordination_token(setup, _RUN)
            node = setup.data_flow.register_node(
                plugin_name="loader",
                node_type=NodeType.SOURCE,
                plugin_version="1.0",
                config={},
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=token,
            )
            op = setup.execution.begin_operation(node.node_id, "source_load", coordination_token=token)
            raw = FilesystemPayloadStore(tmp_path / "raw")
            writer = RecorderFactory(db, payload_store=raw)
            with pytest.raises(AuditIntegrityError, match="bound"):
                writer.execution.record_operation_call(
                    op.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({}),
                    effect_class=CallEffect.READS,
                    coordination_token=token,
                )
            assert list(raw.base_path.iterdir()) == []
            with db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []

    @pytest.mark.parametrize("explicit", [False, True])
    def test_mixed_fields_follow_the_final_operation_id(
        self, call_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool
    ) -> None:
        with _run(call_url, tmp_path) as run:
            repo = run.factory.execution
            competing = RecorderFactory(run.db, payload_store=run.store).execution
            assert competing.allocate_operation_call_index(run.operation_id, coordination_token=run.token) == 0
            assert repo.allocate_operation_call_index(run.operation_id, coordination_token=run.token) == 0
            original = competing.record_operation_call(
                run.operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({}),
                effect_class=CallEffect.READS,
                call_index=0,
                coordination_token=run.token,
            )
            req = _existing_request(run)
            resp = sha256(_RESPONSE).hexdigest()
            read = files.read
            verified = []

            def observe(*args, **kwargs):
                require_no_active_transaction(run.db.engine)
                verified.append(args[1])
                return read(*args, **kwargs)

            monkeypatch.setattr(files, "read", observe)
            recorded = repo.record_operation_call(
                run.operation_id,
                CallType.LLM,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": 1}),
                RawCallPayload({"answer": 2}),
                request_ref=req,
                call_index=0,
                call_id="governed" if explicit else None,
                coordination_token=run.token,
            )
            assert req in verified
            final = "governed" if explicit else f"call_{run.operation_id}_1"
            assert (recorded.call_id, recorded.call_index, recorded.request_ref, recorded.response_ref) == (final, 1, req, resp)
            assert _coverage(run.db) == _fields(original.call_id, request_ref=sha256(b"{}").hexdigest()) | _fields(
                final, request_ref=req, response_ref=resp
            )
            rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
            inserted, updated = [row for row in rows if "request_ref" in row and row["request_ref"] == req]
            assert inserted["request_payload"] == updated["request_payload"] == _REQUEST.decode()
            assert inserted["response_ref"] is None
            assert updated["response_payload"] == _RESPONSE.decode()
            assert all(
                final in (row["parameters"].values() if isinstance(row["parameters"], dict) else row["parameters"])
                for row in (inserted, updated)
            )
            assert run.store.retrieve(resp) == _RESPONSE

    @pytest.mark.parametrize("lease_lost", [False, True])
    def test_follower_publication_respects_item_lease(self, call_url: str, tmp_path: Path, lease_lost: bool) -> None:
        with _run(call_url, tmp_path, journal=not lease_lost) as run:
            factory = run.factory
            header = factory.run_lifecycle.get_run(_RUN)
            assert header is not None
            member = factory.run_coordination.admit_follower(
                run_id=_RUN,
                worker_id=mint_worker_id(_RUN),
                config_hash=header.config_hash,
                window_seconds=300,
                payload_binding=run.store.binding,
            )
            factory.data_flow.register_node(
                plugin_name="transform",
                node_type=NodeType.TRANSFORM,
                plugin_version="1.0",
                config={},
                node_id="transform",
                determinism=Determinism.DETERMINISTIC,
                schema_config=SchemaConfig.from_dict({"mode": "observed"}),
                coordination_token=run.token,
            )
            _, token = factory.data_flow.create_row_with_token(
                "source", 0, {"value": 1}, source_row_index=0, ingest_sequence=0, coordination_token=run.token
            )
            follower = member_payload_store(run.db, binding=run.store.binding, member_token=member, dependencies=run.store.dependencies)
            worker = RecorderFactory(run.db, payload_store=follower)
            item = worker.scheduler.enqueue_ready_claimed(
                member_token=member,
                token_id=token.token_id,
                row_id=token.row_id,
                node_id="transform",
                step_index=1,
                ingest_sequence=0,
                row_payload_json=serialize_row_payload(PipelineRow({"value": 1}, SchemaContract(mode="OBSERVED", fields=(), locked=True))),
                lease_owner=member.worker_id,
                lease_seconds=300,
            )
            state = worker.execution.begin_node_state(token.token_id, "transform", 1, {"value": 1}, member_token=member)
            data = RawCallPayload({"prompt": 1})
            if lease_lost:
                ref = _existing_request(run)
                with run.db.write_connection() as conn:
                    conn.execute(
                        token_work_items_table.update()
                        .where(token_work_items_table.c.work_item_id == item.work_item_id)
                        .values(status="terminal", lease_owner=None)
                    )
                before = owner_uses(run.db, "RUN", _RUN)
                with pytest.raises(SchedulerLeaseLostError):
                    worker.execution.record_call(
                        state.state_id,
                        0,
                        CallType.HTTP,
                        CallStatus.SUCCESS,
                        data,
                        data,
                        effect_class=CallEffect.READS,
                        request_ref=ref,
                        member_token=member,
                        work_item=item,
                    )
                assert owner_uses(run.db, "RUN", _RUN) == before
                context = _only_refusal(run)
                assert context["verb"] == "record_call"
                assert context["fence"] == "item"
                assert context["work_item_id"] == item.work_item_id
                refused = context["refused_call"]
                assert type(refused) is dict
                assert (refused["state_id"], refused["request_hash"]) == (state.state_id, ref)
                return
            with pytest.raises(AuditIntegrityError, match="worker"):
                factory.execution.record_call(
                    state.state_id,
                    0,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    data,
                    data,
                    effect_class=CallEffect.READS,
                    member_token=member,
                    work_item=item,
                )
            call = worker.execution.record_call(
                state.state_id,
                0,
                CallType.HTTP,
                CallStatus.SUCCESS,
                data,
                data,
                effect_class=CallEffect.READS,
                member_token=member,
                work_item=item,
            )
            ref = sha256(_REQUEST).hexdigest()
            assert _coverage(run.db) == _fields(call.call_id, request_ref=ref, response_ref=ref)
            assert worker.execution.get_call_response_data(call.call_id).data == {"prompt": 1}

    @pytest.mark.parametrize("index", [None, 3])
    def test_leader_refusal_during_adoption_preserves_original_call(self, call_url: str, tmp_path: Path, index: int | None) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = _existing_request(run)
            with run.db.write_connection() as conn:
                conn.execute(
                    run_coordination_table.update()
                    .where(run_coordination_table.c.run_id == _RUN)
                    .values(leader_epoch=run.token.leader_epoch + 1)
                )
            before = owner_uses(run.db, "RUN", _RUN)
            with pytest.raises(RunLeadershipLostError):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    effect_class=CallEffect.READS,
                    call_index=index,
                    request_ref=ref,
                    coordination_token=run.token,
                )
            assert owner_uses(run.db, "RUN", _RUN) == before
            context = _only_refusal(run)
            assert context["verb"] == ("allocate_operation_call_index" if index is None else "record_operation_call")
            assert context["fence"] == "leader"
            refused = context["refused_call"]
            assert type(refused) is dict
            assert (refused["operation_id"], refused["request_hash"]) == (run.operation_id, ref)
            assert refused["call_index"] == index
            assert refused["call_id"] == (None if index is None else f"call_{run.operation_id}_{index}")

    def test_fresh_same_run_reader_requires_owner_and_field(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            call = run.factory.execution.record_operation_call(
                run.operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": 1}),
                RawCallPayload({"answer": 2}),
                effect_class=CallEffect.READS,
                coordination_token=run.token,
            )
            fresh = RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)
            reader = RecorderFactory(run.db, payload_store=fresh).execution
            assert reader.get_call_response_data(call.call_id).data == {"answer": 2}
            assert reader.get_call_request_data(call.call_id).data == {"prompt": 1}
            with run.db.write_connection() as conn:
                conn.execute(
                    calls_table.update()
                    .where(calls_table.c.call_id == call.call_id)
                    .values(response_ref=call.request_ref, response_hash=call.request_hash)
                )
            with pytest.raises(AuditIntegrityError, match="site"):
                reader.get_call_response_data(call.call_id)

    @pytest.mark.parametrize("has_response", [False, True])
    def test_replay_grade_requires_a_response_hash_even_for_adopted_fields(self, call_url: str, tmp_path: Path, has_response: bool) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = _existing_request(run)
            data = RawCallPayload({"prompt": 1})

            def record() -> Call:
                return run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    data,
                    data if has_response else None,
                    effect_class=CallEffect.READS,
                    request_ref=ref,
                    response_ref=ref,
                    coordination_token=run.token,
                )

            if not has_response:
                with pytest.raises(AuditIntegrityError, match="hash"):
                    record()
                with run.db.read_only_connection() as conn:
                    assert not conn.execute(select(calls_table)).all()
                return
            call = record()
            assert call.request_hash == call.response_hash == ref
            assert _coverage(run.db) == _fields(call.call_id, request_ref=ref, response_ref=ref)

    def test_missing_ref_refused_before_insert_without_journal(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            with pytest.raises(LandscapeRecordError, match="adoption"):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    effect_class=CallEffect.READS,
                    request_ref=sha256(_REQUEST).hexdigest(),
                    coordination_token=run.token,
                )
            assert not _coverage(run.db)
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []

    def test_failed_second_publication_preserves_insert_only(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path) as run:
            req = _existing_request(run)
            owners: list[Connection] = []

            def refuse(conn: Connection, cursor: object, statement: str, params: object, context: ExecutionContext, many: bool) -> None:
                if context.compiled is None:
                    return
                stmt = context.compiled.statement
                if isinstance(stmt, Update) and stmt.table is calls_table:
                    owners.append(conn)
                if owners and isinstance(stmt, Insert) and stmt.table is uses:
                    assert owners == [conn]
                    raise AuditIntegrityError("refuse second publication")

            event.listen(run.db.engine, "before_cursor_execute", refuse)
            with pytest.raises(LandscapePostCommitError, match="payload reference update") as raised:
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    RawCallPayload({"answer": 2}),
                    effect_class=CallEffect.READS,
                    request_ref=req,
                    coordination_token=run.token,
                )
            assert str(raised.value.__cause__) == "refuse second publication"
            event.remove(run.db.engine, "before_cursor_execute", refuse)
            first = f"call_{run.operation_id}_0"
            assert _coverage(run.db) == _fields(first, request_ref=req)
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table.c.call_id, calls_table.c.request_ref, calls_table.c.response_ref)).one() == (
                    first,
                    req,
                    None,
                )
            rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
            assert [row["response_ref"] for row in rows if "request_ref" in row] == [None]

    def test_strict_separate_root_refuses_missing_generated_response(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, alternate=True) as run:
            req = _existing_request(run)
            assert FilesystemPayloadStore(tmp_path / "alternate").store(_REQUEST) == req
            with pytest.raises(LandscapePostCommitError, match="payload reference update"):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    RawCallPayload({"answer": 2}),
                    effect_class=CallEffect.READS,
                    request_ref=req,
                    coordination_token=run.token,
                )
            first = f"call_{run.operation_id}_0"
            assert _coverage(run.db) == _fields(first, request_ref=req)
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table.c.call_id, calls_table.c.request_ref, calls_table.c.response_ref)).one() == (
                    first,
                    req,
                    None,
                )
            rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
            assert [row["response_ref"] for row in rows if "request_ref" in row] == [None]


class TestSQLiteCallPublication(CallPublicationCases):
    """File-backed SQLite with a single available connection."""

    def test_skipped_call_insert_rolls_back_publication(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = _existing_request(run)
            before = owner_uses(run.db, "RUN", _RUN)
            with run.db.write_connection() as conn:
                conn.exec_driver_sql("CREATE TRIGGER skip_call BEFORE INSERT ON calls BEGIN SELECT RAISE(IGNORE); END")
            with pytest.raises(AuditIntegrityError, match="insert"):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    effect_class=CallEffect.READS,
                    request_ref=ref,
                    coordination_token=run.token,
                )
            assert owner_uses(run.db, "RUN", _RUN) == before
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []
