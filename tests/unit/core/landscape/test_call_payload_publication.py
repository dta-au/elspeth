"""Call references and publication provenance under the actual business fences."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic

import pytest
from sqlalchemy import Connection, Insert, Update, event, select
from sqlalchemy.engine.interfaces import ExecutionContext

from elspeth.contracts import Call, CallStatus, CallType, Determinism, NodeType
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError, SchedulerLeaseLostError
from elspeth.contracts.payload_admission import SealedAttempt
from elspeth.contracts.payload_identity import PayloadAttemptError
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.core.canonical import canonical_json
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.payload_codec import serialize_row_payload
from elspeth.core.landscape.schema import calls_table, run_coordination_events_table, run_coordination_table, token_work_items_table
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_associations_table as associations
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.payload_store import FilesystemPayloadStore
from tests.fixtures.landscape import leader_coordination_token
from tests.fixtures.stores import MockPayloadStore
from tests.unit.core.payload_ledger.test_dependencies import _receipt
from tests.unit.core.payload_ledger.test_inline import REMOVAL_STOPPED, being_removed

_RUN = "run-calls"
_REQUEST = b'{"prompt":1}'
_RESPONSE = b'{"answer":2}'


@pytest.fixture
def call_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'calls.db'}"


@dataclass(frozen=True)
class _Run:
    db: LandscapeDB
    store: RunPayloadStore
    factory: RecorderFactory
    token: CoordinationToken
    operation_id: str
    journal: Path


@contextmanager
def _run(url: str, root: Path, *, alternate: bool = False, journal: bool = True, pdf: bool = False) -> Iterator[_Run]:
    journal_path = root / "journal.jsonl"
    with LandscapeDB.from_url(
        url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
        dump_to_jsonl=journal,
        dump_to_jsonl_path=str(journal_path),
        dump_to_jsonl_include_payloads=journal,
        dump_to_jsonl_payload_base_path=str(root / ("alternate" if alternate else "payloads")),
        dump_to_jsonl_fail_on_error=True,
    ) as db:
        context = RunPayloadContext.stage(db, root=root / "payloads", run_id=_RUN)
        setup = RecorderFactory(db)
        setup.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id=_RUN,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
            leader_worker_id=mint_worker_id(_RUN),
            payload_admission=context.admission,
            payload_associations=context.associations,
        )
        token = leader_coordination_token(setup, _RUN)
        graph = ExecutionGraph()
        graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="loader")
        if pdf:
            graph.add_node(
                "read",
                node_type=NodeType.TRANSFORM,
                plugin_name="pdf_rasterize",
                config={"page_number_field": "n", "page_blob_ref_field": "output"},
            )
            graph.add_edge("source", "read", label="continue")
        else:
            graph.add_node("transform", node_type=NodeType.TRANSFORM, plugin_name="transform")
            graph.add_edge("source", "transform", label="continue")
        store = context.activate(token=token, dependencies=PayloadDependencyPlan.from_graph(graph))
        setup.data_flow.register_node(
            plugin_name="loader",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source",
            determinism=Determinism.IO_READ,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=token,
        )
        factory = RecorderFactory(db, payload_store=store)
        operation = factory.execution.begin_operation("source", "source_load", coordination_token=token)
        yield _Run(db, store, factory, token, operation.operation_id, journal_path)


def _existing_request(run: _Run) -> str:
    # A separate writer owns the original attempt. This call must adopt the digest.
    producer = RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token)
    return producer.store(_REQUEST)


def _coverage(db: LandscapeDB) -> list[tuple[str, str, str, bool, bool, bool]]:
    p, a, o, m = publications.c, associations.c, obligations.c, acquisitions.c
    with db.read_only_connection() as conn:
        return list(
            conn.execute(
                select(p.owner_key, a.field_name, a.sha256, a.critical, o.critical, m.supplied)
                .select_from(publications)
                .join(associations, a.publication_id == p.publication_id)
                .join(obligations, (o.publication_id == a.publication_id) & (o.sha256 == a.sha256))
                .join(acquisitions, (m.attempt_id == o.attempt_id) & (m.sha256 == o.sha256))
                .where(p.owner_table == "calls")
                .order_by(p.owner_key, a.field_name)
            ).tuples()
        )


def _only_refusal(run: _Run) -> dict[str, object]:
    events = run_coordination_events_table.c
    with run.db.read_only_connection() as conn:
        assert conn.execute(select(calls_table)).all() == []
        contexts = [
            json.loads(row)
            for row in conn.scalars(select(events.context_json).where(events.run_id == _RUN, events.event_type == "fence_refusal"))
        ]
    assert _coverage(run.db) == []
    [refusal] = [context for context in contexts if "refused_call" in context]
    assert type(refusal) is dict
    return refusal


def _observe_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    held = LedgerStore.read_held
    reads: list[str] = []

    def read(
        store: LedgerStore, sealed: SealedAttempt, key: str, *, max_bytes: int | None = None, checked_later: bool = False
    ) -> bytes | None:
        require_no_active_transaction(store.db.engine)
        reads.append(key)
        return held(store, sealed, key, max_bytes=max_bytes, checked_later=checked_later)

    monkeypatch.setattr(LedgerStore, "read_held", read)
    return reads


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
            # Five distinct pages exceed the default per-attempt bound. Preserve
            # the sixth page's separate provenance even though its bytes repeat.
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
                if (
                    isinstance(statement_obj, Insert)
                    and statement_obj.table is publications
                    and context.compiled_parameters[0]["operation_id"].startswith("call:pdf:")
                ):
                    raise AuditIntegrityError("refuse page declaration")

            if scenario == "inconsistent":
                with pytest.raises(AuditIntegrityError, match="PDF receipt differs"):
                    record()
                with run.db.read_only_connection() as conn:
                    assert conn.execute(select(calls_table)).all() == []
                return
            if scenario in ("missing", "rollback"):
                if scenario == "rollback":
                    event.listen(run.db.engine, "before_cursor_execute", refuse_pages)
                with pytest.raises(LandscapePostCommitError) as caught:
                    record()
                if scenario == "rollback":
                    assert str(caught.value.__cause__) == "refuse page declaration"
                assert _coverage(run.db) == []
                with run.db.read_only_connection() as conn:
                    assert conn.execute(select(calls_table.c.request_ref, calls_table.c.response_ref)).all() == [(None, None)]
                rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
                assert [row["response_ref"] for row in rows if "request_ref" in row] == [None]
                return

            call = record()
            assert call.response_ref == sha256(response).hexdigest()
            assert _coverage(run.db) == sorted(
                [
                    (call.call_id, "request_ref", sha256(_REQUEST).hexdigest(), False, False, True),
                    (call.call_id, "response_ref", call.response_ref, True, True, supplied is None),
                    *(
                        (call.call_id, entry.location, entry.sha256, True, True, False)
                        for entry in plan.pdf_dependencies("read", receipt).entries
                    ),
                ]
            )
            with run.db.read_only_connection() as conn:
                assert conn.scalars(
                    select(publications.c.member_count).where(publications.c.operation_id == f"call:pdf:{call.call_id}")
                ).all() == [5]

    @pytest.mark.parametrize("bound", [False, True])
    def test_runnable_refuses_storeless_and_ephemeral_call_writers(self, call_url: str, tmp_path: Path, bound: bool) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            writer = RecorderFactory(run.db, payload_store=MockPayloadStore() if bound else None)
            with pytest.raises(AuditIntegrityError, match="RUNNABLE"):
                writer.execution.record_operation_call(
                    run.operation_id, CallType.HTTP, CallStatus.SUCCESS, RawCallPayload({}), coordination_token=run.token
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
                    op.operation_id, CallType.HTTP, CallStatus.SUCCESS, RawCallPayload({}), coordination_token=token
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
                run.operation_id, CallType.HTTP, CallStatus.SUCCESS, RawCallPayload({}), call_index=0, coordination_token=run.token
            )
            req = _existing_request(run)
            resp = sha256(_RESPONSE).hexdigest()
            reads = _observe_reads(monkeypatch)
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
            final = "governed" if explicit else f"call_{run.operation_id}_1"
            assert (recorded.call_id, recorded.call_index, recorded.request_ref, recorded.response_ref) == (final, 1, req, resp)
            assert _coverage(run.db) == sorted(
                [
                    (original.call_id, "request_ref", sha256(b"{}").hexdigest(), False, False, True),
                    (final, "request_ref", req, False, False, False),
                    (final, "response_ref", resp, True, True, True),
                ]
            )
            assert reads == [req, req, resp]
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
                with pytest.raises(SchedulerLeaseLostError):
                    worker.execution.record_call(
                        state.state_id,
                        0,
                        CallType.HTTP,
                        CallStatus.SUCCESS,
                        data,
                        data,
                        request_ref=ref,
                        member_token=member,
                        work_item=item,
                    )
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
                    state.state_id, 0, CallType.HTTP, CallStatus.SUCCESS, data, data, member_token=member, work_item=item
                )
            call = worker.execution.record_call(
                state.state_id, 0, CallType.HTTP, CallStatus.SUCCESS, data, data, member_token=member, work_item=item
            )
            ref = sha256(_REQUEST).hexdigest()
            assert _coverage(run.db) == [
                (call.call_id, "request_ref", ref, False, False, True),
                (call.call_id, "response_ref", ref, False, False, True),
            ]
            with run.db.read_only_connection() as conn:
                assert conn.scalars(select(publications.c.member_count).where(publications.c.owner_table == "calls")).all() == [1]
                assert conn.scalars(
                    select(attempts.c.worker_id)
                    .join(obligations, obligations.c.attempt_id == attempts.c.attempt_id)
                    .join(publications, publications.c.publication_id == obligations.c.publication_id)
                    .where(publications.c.owner_table == "calls")
                ).all() == [member.worker_id]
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
            with pytest.raises(RunLeadershipLostError):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    call_index=index,
                    request_ref=ref,
                    coordination_token=run.token,
                )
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
            with pytest.raises(AuditIntegrityError, match="publication"):
                reader.get_call_response_data(call.call_id)

    @pytest.mark.parametrize("has_response", [False, True])
    def test_replay_grade_requires_a_response_hash_even_for_adopted_fields(self, call_url: str, tmp_path: Path, has_response: bool) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = _existing_request(run)
            data = RawCallPayload({"prompt": 1})
            call = run.factory.execution.record_operation_call(
                run.operation_id,
                CallType.HTTP,
                CallStatus.SUCCESS,
                data,
                data if has_response else None,
                request_ref=ref,
                response_ref=ref,
                coordination_token=run.token,
            )
            assert _coverage(run.db) == [
                (call.call_id, "request_ref", ref, False, has_response, False),
                (call.call_id, "response_ref", ref, has_response, has_response, False),
            ]

    def test_a_ref_that_is_being_removed_keeps_the_stores_advice_as_the_cause(
        self, call_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = being_removed(run.db, run.store, _REQUEST)
            # One operation's budget, and so the wait, is short here. The store's own tests cover the wait.
            monkeypatch.setattr(RunPayloadPolicy, "deadline", lambda policy: monotonic() + 0.4)
            with pytest.raises(LandscapeRecordError, match="adoption") as refused:
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    request_ref=ref,
                    coordination_token=run.token,
                )
            cause = refused.value.__cause__
            assert type(cause) is PayloadAttemptError
            assert cause.args == (REMOVAL_STOPPED,)
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []

    def test_missing_ref_refused_before_insert_without_journal(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            with pytest.raises(LandscapeRecordError, match="adoption"):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    request_ref=sha256(_REQUEST).hexdigest(),
                    coordination_token=run.token,
                )
            assert _coverage(run.db) == []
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
                if owners and isinstance(stmt, Insert) and stmt.table is publications:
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
                    request_ref=req,
                    coordination_token=run.token,
                )
            assert str(raised.value.__cause__) == "refuse second publication"
            event.remove(run.db.engine, "before_cursor_execute", refuse)
            first = f"call_{run.operation_id}_0"
            assert _coverage(run.db) == [(first, "request_ref", req, False, False, False)]
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table.c.call_id, calls_table.c.request_ref, calls_table.c.response_ref)).all() == [
                    (first, req, None)
                ]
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
                    request_ref=req,
                    coordination_token=run.token,
                )
            first = f"call_{run.operation_id}_0"
            assert _coverage(run.db) == [(first, "request_ref", req, False, False, False)]
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table.c.call_id, calls_table.c.request_ref, calls_table.c.response_ref)).all() == [
                    (first, req, None)
                ]
            rows = [json.loads(line) for line in run.journal.read_bytes().splitlines()]
            assert [row["response_ref"] for row in rows if "request_ref" in row] == [None]


class TestSQLiteCallPublication(CallPublicationCases):
    """File-backed SQLite with a single available connection."""

    def test_skipped_call_insert_rolls_back_publication(self, call_url: str, tmp_path: Path) -> None:
        with _run(call_url, tmp_path, journal=False) as run:
            ref = _existing_request(run)
            with run.db.write_connection() as conn:
                conn.exec_driver_sql("CREATE TRIGGER skip_call BEFORE INSERT ON calls BEGIN SELECT RAISE(IGNORE); END")
            with pytest.raises(AuditIntegrityError, match="insert"):
                run.factory.execution.record_operation_call(
                    run.operation_id,
                    CallType.HTTP,
                    CallStatus.SUCCESS,
                    RawCallPayload({"prompt": 1}),
                    request_ref=ref,
                    coordination_token=run.token,
                )
            assert _coverage(run.db) == []
            with run.db.read_only_connection() as conn:
                assert conn.execute(select(calls_table)).all() == []
