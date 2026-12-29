"""Replay and verification require independent source ownership before hydration."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.call_data import RawCallPayload
from elspeth.contracts.enums import (
    CallEffect,
    CallStatus,
    CallType,
    Determinism,
    NodeType,
    RunMode,
    RunStatus,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.payload_dependencies import (
    DependencyFailure,
    DependencyKind,
    DependencyManifest,
    DependencyRejection,
    PayloadDependencyError,
)
from elspeth.contracts.payload_identity import PayloadAssociation, PayloadLedgerError
from elspeth.contracts.payload_store import IntegrityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.config import ElspethSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import calls_table, operations_table, payload_refusals_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.rejections import _decode, record_refused_references, source_row_id
from elspeth.core.payload_ledger.row_references import settled_on
from elspeth.core.payload_ledger.runtime import RunPayloadContext, RunPayloadStore
from elspeth.core.replay_payload_store import (
    SourceBoundPayloadStore,
    SourceRefusals,
    collect_source_payload_refs,
    require_call_payload,
    require_published_ref,
)
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator import call_mode_session as call_mode_module
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.engine.orchestrator.source_replay import prepare_audited_sources
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sources.csv_source import CSVSource
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.landscape import make_factory
from tests.fixtures.payload_calls import _run
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.run_payload_admission import completed_source, finish_run, promoted, staged
from tests.fixtures.stores import MockPayloadStore
from tests.helpers.payload_writes import expected_sites, owner_uses
from tests.unit.core.test_replay_local_io import _replay_graph
from tests.unit.engine.orchestrator.test_call_mode_session import _CURRENT_TOKEN, _factory
from tests.unit.engine.orchestrator.test_power_automate_source_verify import _session_fixture
from tests.unit.engine.orchestrator.test_run_payload_admission import _completed_source
from tests.unit.engine.orchestrator.test_source_replay import _source_audit


def test_staging_an_identical_row_locally_does_not_authorize_source_hydration(tmp_path: Path) -> None:
    factory, source, row = _source_audit()
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        completed_source(db, tmp_path, payloads=0, run_id="previous-run")
        context = staged(db, tmp_path, run_id="target", source_run_id="previous-run")
        row.source_data_ref = context.store.store_as(b'{"value":7}', field_name="source_data_ref", critical=True)
        with pytest.raises(AuditIntegrityError):
            prepare_audited_sources(factory, "previous-run", {"primary": source}, source_store=context.store)
        factory.query.get_row_data.assert_not_called()


def _run_with_rows(db: LandscapeDB, tmp_path: Path, run_id: str, count: int, *, parent: str | None = None) -> RunPayloadStore:
    context = staged(db, tmp_path, run_id=run_id, source_run_id=parent)
    leader = promoted(context, mode=RunMode.REPLAY if parent else RunMode.LIVE)
    store = context.activate(token=leader, dependencies=PayloadDependencyPlan.from_graph(_replay_graph("blob_text_expand")))
    data_flow = make_factory(db, payload_store=store).data_flow
    data_flow.register_node(
        "csv",
        NodeType.SOURCE,
        "1.0",
        {},
        node_id="input",
        determinism=Determinism.DETERMINISTIC,
        schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        coordination_token=leader,
    )
    for index in range(count):
        data_flow.create_row_with_token(
            "input",
            index,
            {"index": index},
            token_id=f"{run_id}-token-{index}",
            source_row_index=index,
            ingest_sequence=index,
            coordination_token=leader,
        )
    return store


def test_replayed_row_takes_the_decision_of_the_source_row_at_its_position(tmp_path: Path) -> None:
    """A replayed row that the source run never had proves nothing. It must not read as an accepted reference."""
    digest = stable_hash("never registered")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        origin = _run_with_rows(db, tmp_path, "origin", 2)
        target = _run_with_rows(db, tmp_path, "target", 3)
        rejection = DependencyRejection("reader", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
        record_refused_references(
            origin._ledger,
            row_id=source_row_id("origin", "input", 0),
            unreadable={digest: (rejection,)},
            owner_table="tokens",
            owner_key="origin-token-0",
            envelope_sha256=stable_hash("envelope"),
        )
        refusals = SourceRefusals(target, "origin", frozenset())
        assert refusals.refused((source_row_id("target", "input", 0),), digest, node_id="consumer")
        assert refusals.refused((source_row_id("target", "input", 1), source_row_id("target", "input", 0)), digest, node_id="consumer")
        assert not refusals.refused((source_row_id("target", "input", 1),), digest, node_id="consumer")
        assert not refusals.refused((), digest, node_id="consumer")
        for rows in ((source_row_id("target", "input", 2),), (source_row_id("target", "input", 0), source_row_id("target", "input", 2))):
            with pytest.raises(AuditIntegrityError, match="no matching row in the source run"):
                refusals.refused(rows, digest, node_id="consumer")


def test_replay_of_replay_keeps_the_original_refusal_after_another_run_registers_the_bytes(tmp_path: Path) -> None:
    digest = sha256(b"late").hexdigest()
    graph = _replay_graph("blob_text_expand")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        for name, parent in (("origin", None), ("first", "origin"), ("second", "first")):
            store = _run_with_rows(db, tmp_path, name, 0, parent=parent)
            leader = store.authority.token
            assert leader is not None
            if parent:
                refs = collect_source_payload_refs(
                    RecorderFactory.read_only(db, payload_store=store), parent, source_store=store, graph=graph
                )
                assert not refs.input_refs and not refs.accepted_readers
            flow = make_factory(db, payload_store=store).data_flow
            row, token = flow.create_row_with_token(
                "input", 0, {"blob_ref": digest}, source_row_index=0, ingest_sequence=0, coordination_token=leader
            )
            with db.read_only_connection() as conn:
                f = payload_refusals_table.c
                assert conn.scalars(select(f.digest).where(f.run_id == name, f.row_id == row.row_id)).all() == [digest]
            assert all(use[-1] != digest for use in owner_uses(db, "RUN", name))
            if parent:
                denied = SourceRefusals(store, parent, frozenset()).refused((row.row_id,), digest, node_id="consumer")
                assert denied is not None and denied.failure == DependencyFailure.UNREGISTERED_PAYLOAD
            flow.record_token_outcome_leader(
                TokenRef(token_id=token.token_id, run_id=name),
                TerminalOutcome.SUCCESS,
                TerminalPath.FILTER_DROPPED,
                coordination_token=leader,
            )
            finish_run(store)
            if parent is None:
                other = staged(db, tmp_path, run_id="unrelated")
                assert other.store.store(b"late") == digest
                finish_run(other.activate(token=promoted(other)))


def test_a_late_file_is_refused_only_to_the_steps_that_the_source_run_named(tmp_path: Path) -> None:
    digest, unknown = stable_hash("shown late"), stable_hash("never registered")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        origin = _run_with_rows(db, tmp_path, "origin", 1)
        refusals = SourceRefusals(_run_with_rows(db, tmp_path, "target", 1), "origin", frozenset())

        def refuse(
            step: str, *, further: bool = False, ref: str = digest, failure: DependencyFailure = DependencyFailure.NOT_YET_VISIBLE
        ) -> None:
            refused = {ref: (DependencyRejection(step, f"{step}_ref", DependencyKind.SCALAR, failure),)}
            record_refused_references(
                origin._ledger,
                row_id=source_row_id("origin", "input", 0),
                unreadable={} if further else refused,
                further_steps=refused if further else None,
                owner_table="tokens",
                owner_key="origin-token-0",
                envelope_sha256=stable_hash("envelope"),
            )

        refuse("later")
        # The plan declares the reads of this step, and no refusal names it.
        assert refusals.refused((source_row_id("target", "input", 0),), digest, node_id="consumer") is None
        # No envelope declares what this step reads, so the row's decision stands.
        undeclared = refusals.refused((source_row_id("target", "input", 0),), digest, node_id="expand")
        assert undeclared is not None and undeclared.steps == ("later",)
        for _ in range(2):
            refuse("consumer", further=True)
            named = refusals.refused((source_row_id("target", "input", 0),), digest, node_id="consumer")
            assert named is not None and (named.steps, named.fields) == (("consumer",), ("consumer_ref",))
        # A reference that nobody registered is refused to the whole row.
        refuse("later", ref=unknown, failure=DependencyFailure.UNREGISTERED_PAYLOAD)
        assert refusals.refused((source_row_id("target", "input", 0),), unknown, node_id="consumer") is not None


def test_only_the_two_reasons_of_a_refused_reference_are_written_and_read(tmp_path: Path) -> None:
    digest = stable_hash("shown late")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        store = _run_with_rows(db, tmp_path, "origin", 1)
        rejection = DependencyRejection("consumer", "blob_ref", DependencyKind.SCALAR, DependencyFailure.MISSING_FIELD)
        with pytest.raises(AuditIntegrityError, match="row, digest or step"):
            record_refused_references(
                store._ledger,
                row_id=source_row_id("origin", "input", 0),
                unreadable={digest: (rejection,)},
                owner_table="tokens",
                owner_key="origin-token-0",
                envelope_sha256=stable_hash("envelope"),
            )
        record_refused_references(
            store._ledger,
            row_id=source_row_id("origin", "input", 0),
            unreadable={digest: (replace(rejection, failure=DependencyFailure.UNREGISTERED_PAYLOAD),)},
            owner_table="tokens",
            owner_key="origin-token-0",
            envelope_sha256=stable_hash("envelope"),
        )
        with db.read_only_connection() as conn:
            saved = conn.execute(select(payload_refusals_table).where(payload_refusals_table.c.digest == digest)).one()
        import json

        altered = {**json.loads(saved.evidence_json), "failure": "missing_field"}
        with pytest.raises(AuditIntegrityError, match="row, digest or step"):
            _decode(saved.decision_key, saved.row_id, digest, saved.worker_id, canonical_json(altered))


@pytest.mark.parametrize("named,accepted,refused", [(False, True, False), (True, True, True), (False, False, True)])
def test_batch_refusal_preserves_only_accepted_earlier_reader(tmp_path: Path, named: bool, accepted: bool, refused: bool) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        origin = _run_with_rows(db, tmp_path, "origin", 2)
        target = _run_with_rows(db, tmp_path, "target", 2)
        digest = origin.store(b"same bytes")
        step = "consumer" if named else "later"
        rejection = DependencyRejection(step, "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
        record_refused_references(
            origin._ledger,
            row_id=source_row_id("origin", "input", 0),
            unreadable={digest: (rejection,)},
            owner_table="aggregation_result_outputs",
            owner_key="batch",
            envelope_sha256=stable_hash("output"),
        )
        readers = frozenset(
            {(source_row_id("origin", "input", 0) if accepted else source_row_id("origin", "input", 1), "consumer", digest)}
        )
        evidence = SourceRefusals(target, "origin", readers)
        assert (evidence.refused((source_row_id("target", "input", 0),), digest, node_id="consumer") is not None) is refused
        assert evidence.refused((source_row_id("target", "input", 0),), digest, node_id=None) is not None
        assert evidence.refused((source_row_id("target", "input", 1),), digest, node_id="consumer") is None


def test_source_row_may_only_lack_a_reference_that_a_step_reads(tmp_path: Path) -> None:
    """A producer wrote the other kinds itself, so a defect there is damaged evidence and not a row's miss."""
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        store = _run_with_rows(db, tmp_path, "origin", 1)

        def declare(kind: DependencyKind) -> frozenset[str]:
            rejection = DependencyRejection("reader", "blob_ref", kind, DependencyFailure.INVALID_BLOB_REF)
            with db.read_only_connection() as conn:
                accepted = settled_on(
                    conn,
                    store,
                    row_id=source_row_id("origin", "input", 0),
                    prefix=stable_hash(("origin", "rows", source_row_id("origin", "input", 0))),
                    direct=(("source_data_ref", stable_hash({"index": 0})),),
                    manifest=DependencyManifest((), (rejection,)),
                )
                return accepted.digests

        assert declare(DependencyKind.SCALAR) == frozenset()
        for kind in (DependencyKind.FETCH, DependencyKind.PDF):
            with pytest.raises(PayloadDependencyError):
                declare(kind)


def _csv_pipeline(tmp_path: Path, mode: RunMode) -> tuple[PipelineConfig, ExecutionGraph, ElspethSettings]:
    settings = ElspethSettings(
        sources={"primary": {"plugin": "csv", "on_success": "out"}},
        sinks={"out": {"plugin": "csv", "on_write_failure": "discard"}},
        run_mode=mode,
        replay_from=None if mode is RunMode.LIVE else "origin",
        concurrency={"max_workers": 1},
    )
    config = PipelineConfig(
        sources={
            "primary": as_source(
                CSVSource({"path": str(tmp_path / "in.csv"), "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
            )
        },
        transforms=[],
        sinks={"out": as_sink(CSVSink({"path": str(tmp_path / "out.csv"), "schema": {"mode": "observed"}}))},
        config={} if mode is RunMode.LIVE else {"run_mode": mode.value, "replay_from": "origin"},
    )
    return config, build_production_graph(config), settings


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_ephemeral_target_never_hydrates_a_durable_source(tmp_path: Path, mode: RunMode) -> None:
    config, graph, settings = _csv_pipeline(tmp_path, mode)
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        memory = MockPayloadStore()
        key = memory.store(b"source input")
        assert _completed_source(db, tmp_path / "payload") == key
        with (
            patch(
                "elspeth.engine.orchestrator.run_lifecycle.prepare_audited_sources", side_effect=AssertionError("unexpected read")
            ) as hydrate,
            pytest.raises(PayloadLedgerError, match="audit-only source"),
        ):
            Orchestrator(db).run(
                config,
                graph,
                settings,
                payload_store=memory,
                run_id="child",
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
            )
        hydrate.assert_not_called()


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_ephemeral_payloads_allow_entirely_in_memory_replay_and_verify(tmp_path: Path, mode: RunMode) -> None:
    (tmp_path / "in.csv").write_text("value\n7\n", encoding="utf-8")
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        memory = MockPayloadStore()
        for current, name in ((RunMode.LIVE, "origin"), (mode, "child")):
            config, graph, settings = _csv_pipeline(tmp_path, current)
            result = Orchestrator(db).run(
                config,
                graph,
                settings,
                payload_store=memory,
                run_id=name,
                openrouter_catalog_sha256="b" * 64,
                openrouter_catalog_source="bundled",
            )
            assert result.run_id == name
            assert result.status is RunStatus.COMPLETED
            assert result.rows_processed == 1


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_local_request_does_not_establish_source_call_ownership(tmp_path: Path, mode: RunMode) -> None:
    factory, call = _factory()
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        completed_source(db, tmp_path, run_id="source", payloads=0)
        context = staged(db, tmp_path, run_id="current", source_run_id="source")
        factory.payload_store = context.store
        call.request_ref = call.request_hash = context.store.store_as(b"{}", field_name="request_ref", critical=False)
        call.response_ref = call.response_hash = None
        with pytest.raises(AuditIntegrityError, match="request_ref"):
            AuditedCallModeSession(factory, current_run_id="current", source_run_id="source", mode=mode, coordination_token=_CURRENT_TOKEN)
        factory.execution.get_call_request_data.assert_not_called()
        factory.execution.get_call_response_data.assert_not_called()


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_promoted_child_reads_its_exact_inherited_roles_after_admission(tmp_path: Path, mode: RunMode) -> None:
    exercise_promoted_child(f"sqlite:///{tmp_path / 'ledger.db'}", tmp_path, mode)


def test_verify_current_policy_does_not_authorize_archived_operation_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session, factory, source, _ = _session_fixture()
    metadata = {"source_plugin": "power_automate", "source_read_verification_policy": "power-automate-canonical-json-v1"}
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        parent = staged(db, tmp_path, run_id="source")
        parent.store.store_as(canonical_json(metadata).encode(), field_name="unrelated", critical=False)
        finish_run(parent.activate(token=promoted(parent)))
        context = staged(db, tmp_path, run_id="current", source_run_id="source")
        digest = context.store.store_as(canonical_json(metadata).encode(), field_name="input_data_ref", critical=False)
        assert factory.execution.get_operation("op-current").input_data_ref == digest
        assert factory.execution.get_operation("op-source").input_data_ref == digest
        factory.payload_store = context.store
        reads: list[str] = []
        read = RunPayloadStore.retrieve_bounded

        def observe(store: RunPayloadStore, content_hash: str, *, max_bytes: int) -> bytes | None:
            assert not reads, "Source operation metadata was read before checking its publication"
            reads.append(content_hash)
            return read(store, content_hash, max_bytes=max_bytes)

        monkeypatch.setattr(RunPayloadStore, "retrieve_bounded", observe)
        with (
            pytest.raises(AuditIntegrityError, match="direct payload site"),
            session.source_read_scope(source=source, current_operation_id="op-current"),
        ):
            pytest.fail("Unpublished source operation was admitted")
        assert reads == [digest]


@pytest.mark.parametrize("cold", [False, True])
def test_current_operation_input_is_held_by_its_own_publication(tmp_path: Path, cold: bool) -> None:
    """The process that began the operation and a resumed leader read the same evidence."""
    metadata = {"source_plugin": "power_automate", "source_read_verification_policy": "power-automate-canonical-json-v1"}
    _, factory, _, _ = _session_fixture()
    with _run(f"sqlite:///{tmp_path / 'calls.db'}", tmp_path, journal=False) as run:
        repository = run.factory.execution
        operation = repository.begin_operation("source", "source_load", input_data=metadata, coordination_token=run.token)
        store = run.store
        if cold:
            store = RunPayloadStore.resume(run.db, binding=run.store.binding, token=run.token, dependencies=run.store.dependencies)
        session = AuditedCallModeSession(
            factory, current_run_id=run.token.run_id, source_run_id="source", mode=RunMode.VERIFY, coordination_token=run.token
        )
        factory.payload_store = store
        factory.execution.get_operation.side_effect = repository.get_operation
        session._require_source_policy_operation(operation.operation_id, run_id=run.token.run_id, node_id="source")

        # Equal bytes that another operation published give this one no authority.
        unpublished = repository.begin_operation("source", "source_load", coordination_token=run.token)
        recorded = repository.get_operation(operation.operation_id)
        assert recorded is not None
        claimed = replace(recorded, operation_id=unpublished.operation_id)
        factory.execution.get_operation.side_effect = {unpublished.operation_id: claimed}.__getitem__
        with pytest.raises(AuditIntegrityError, match="direct payload site"):
            session._require_source_policy_operation(unpublished.operation_id, run_id=run.token.run_id, node_id="source")


def exercise_promoted_child(url: str, tmp_path: Path, mode: RunMode) -> None:
    graph = _replay_graph("blob_text_expand")
    plan = PayloadDependencyPlan.from_graph(graph)
    with LandscapeDB.from_url(url) as db:
        source = _run_with_rows(db, tmp_path, "origin", 0)
        token = source.authority.token
        assert token is not None
        content = source.store(b"one input")
        data = {"blob_ref": content}
        row_ref = stable_hash(data)
        factory = make_factory(db, payload_store=source)
        row, created = factory.data_flow.create_row_with_token(
            "input", 0, data, source_row_index=0, ingest_sequence=0, coordination_token=token
        )
        assert row.source_data_ref == row_ref
        factory.data_flow.record_token_outcome_leader(
            TokenRef(token_id=created.token_id, run_id="origin"),
            TerminalOutcome.SUCCESS,
            TerminalPath.FILTER_DROPPED,
            coordination_token=token,
        )
        finish_run(source)
        copied = staged(db, tmp_path, run_id="target", source_run_id="origin")
        reader = RecorderFactory.read_only(db, payload_store=copied.store)
        with pytest.raises(AuditIntegrityError):
            require_published_ref(
                copied.store, source_run_id="origin", owner_table="rows", owner_key="different", field_name="source_data_ref", ref=row_ref
            )
        refs = collect_source_payload_refs(reader, "origin", source_store=copied.store, graph=graph)
        assert refs.input_refs == {content} and not refs.output_refs
        assert row_ref not in refs.input_refs
        with pytest.raises(AuditIntegrityError, match=r"payload site|dependency"):
            collect_source_payload_refs(
                reader, "origin", source_store=copied.store, graph=_replay_graph("blob_json_expand", source="field")
            )

        target = promoted(copied, mode=mode)
        assert owner_uses(db, "RUN", "target") == {
            (source.binding.namespace, "RUN", "target", "CONTENT", "", key) for key in (row_ref, content)
        }
        active = copied.activate(token=target, dependencies=plan)
        refs = collect_source_payload_refs(RecorderFactory.read_only(db, payload_store=active), "origin", source_store=active, graph=graph)
        assert refs.input_refs == {content}
        assert refs.accepted_readers == {(row.row_id, "consumer", content)}
        assert active.retrieve(content) == b"one input"


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_call_session_only_reads_exact_published_source_fields(tmp_path: Path, mode: RunMode) -> None:
    exercise_replayed_calls(f"sqlite:///{tmp_path / 'calls.db'}", tmp_path, mode)


def exercise_replayed_calls(url: str, tmp_path: Path, mode: RunMode) -> None:
    with _run(url, tmp_path, journal=False) as run:
        repo = run.factory.execution
        repo.complete_operation(run.operation_id, "completed", coordination_token=run.token, duration_ms=1.0)
        operation = repo.begin_operation("source", "runtime_preflight", coordination_token=run.token)
        call = repo.record_operation_call(
            operation.operation_id,
            CallType.HTTP,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": 1}),
            RawCallPayload({"answer": 2}),
            effect_class=CallEffect.READS,
            coordination_token=run.token,
        )
        repo.complete_operation(operation.operation_id, "completed", coordination_token=run.token, duration_ms=1.0)
        run.factory.run_lifecycle.finalize_run(RunStatus.COMPLETED, coordination_token=run.token)
        run.factory.run_coordination.release_seat(token=run.token)
        origin = run.token.run_id
        roles = (
            PayloadAssociation("request_ref", stable_hash({"prompt": 1}), True),
            PayloadAssociation("response_ref", stable_hash({"answer": 2}), True),
        )
        assert (call.request_ref, call.response_ref) == (roles[0].sha256, roles[1].sha256)
        assert owner_uses(run.db, "RUN", origin) == expected_sites(run.store, "calls", call.call_id, roles)
        copied = RunPayloadContext.stage(run.db, root=run.store.binding.root, run_id="target", source_run_id=origin)
        require_call_payload(copied.store, origin, call, response=False)
        require_call_payload(copied.store, origin, call, response=True)
        reader = RecorderFactory(run.db, payload_store=copied.store)
        assert reader.execution.get_call_request_data(call.call_id).data == {"prompt": 1}
        assert reader.execution.get_call_response_data(call.call_id).data == {"answer": 2}

        token = promoted(copied, mode=mode)
        assert owner_uses(run.db, "RUN", "target") == {
            (run.store.binding.namespace, "RUN", "target", "CONTENT", "", key) for key in (call.request_ref, call.response_ref)
        }
        copied.activate(token=token, dependencies=run.store.dependencies)
        cold = RunPayloadStore.resume(run.db, binding=run.store.binding, token=token)
        factory = RecorderFactory(run.db, payload_store=cold)

        def preflight() -> AuditedCallModeSession:
            return AuditedCallModeSession(factory, current_run_id="target", source_run_id=origin, mode=mode, coordination_token=token)

        session = preflight()
        with pytest.raises(AuditIntegrityError, match="1 unconsumed source calls"):
            session.assert_complete()
        with run.db.write_connection() as conn:
            conn.execute(
                calls_table.update()
                .where(calls_table.c.call_id == call.call_id)
                .values(response_ref=call.request_ref, response_hash=call.request_hash)
            )
        with pytest.raises(AuditIntegrityError, match=r"response_ref site|direct payload site"):
            preflight()
        # What the preflight proved holds for that record only.
        changed = replace(call, response_ref=call.request_ref, response_hash=call.request_hash)
        with pytest.raises(AuditIntegrityError, match=r"response_ref site|direct payload site"):
            session._archived_response(changed)
        with run.db.write_connection() as conn:
            conn.execute(
                calls_table.update()
                .where(calls_table.c.call_id == call.call_id)
                .values(response_ref=call.response_ref, response_hash=call.response_hash)
            )
        # The exact preflight proof still permits both reads.
        with patch.object(call_mode_module, "require_call_payload") as proof:
            assert session._archived_request(call).data == {"prompt": 1}
            assert session._archived_response(call).data == {"answer": 2}
        proof.assert_not_called()
        # Without live authority the earlier proof is worth nothing, although the file is still there.
        make_factory(run.db).run_lifecycle.finalize_run(RunStatus.FAILED, coordination_token=token)
        for read in (session._archived_request, session._archived_response):
            with pytest.raises(AuditIntegrityError, match=r"payload retrieval failed|Payload integrity check failed") as refused:
                read(call)
            assert isinstance(refused.value.__cause__, PayloadLedgerError)


def test_blob_rows_source_declaration_proves_only_existence_before_any_row(tmp_path: Path) -> None:
    exercise_replayed_descriptors(f"sqlite:///{tmp_path / 'blobs.db'}", tmp_path)


def exercise_replayed_descriptors(url: str, tmp_path: Path) -> None:
    digest = stable_hash({"a": 1})
    graph = ExecutionGraph()
    descriptor = {
        "blob_id": "00000000-0000-4000-a000-000000000001",
        "payload_ref": digest,
        "filename": "a.png",
        "mime_type": "image/png",
        "size_bytes": 7,
    }
    graph.add_node("files", node_type=NodeType.SOURCE, plugin_name="blob_rows", config={"blobs": [descriptor]})
    root = tmp_path / "payload"
    with LandscapeDB.from_url(url) as db:
        source = RunPayloadContext.stage(db, root=root, run_id="origin")
        setup = make_factory(db)
        token = promoted(source)
        active = source.activate(token=token, dependencies=PayloadDependencyPlan.from_graph(graph))
        assert active.store(b'{"a":1}') == digest
        setup.data_flow.register_node(
            plugin_name="blob_rows",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={"blobs": [descriptor]},
            node_id="files",
            determinism=Determinism.IO_READ,
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            coordination_token=token,
        )
        repo = RecorderFactory(db, payload_store=active).execution
        op = repo.begin_operation("files", "source_load", coordination_token=token, input_data={})
        repo.complete_operation(op.operation_id, "completed", coordination_token=token, duration_ms=1.0)
        setup.run_lifecycle.finalize_run(RunStatus.EMPTY, coordination_token=token)
        stage = RunPayloadContext.stage(db, root=root, run_id="target", source_run_id="origin")
        store = stage.store
        factory = RecorderFactory.read_only(db, payload_store=store)
        require_published_ref(
            store,
            source_run_id="origin",
            owner_table="operations",
            owner_key=op.operation_id,
            field_name="input_data_ref",
            ref=op.input_data_ref,
        )
        refs = collect_source_payload_refs(factory, "origin", source_store=store, graph=graph)
        assert not refs.input_refs and not refs.output_refs
        bound = SourceBoundPayloadStore(
            mode=RunMode.VERIFY, source_store=store, current_store=store, source_refs=refs.input_refs, existence_refs=refs.existence_refs
        )
        assert bound.exists(digest)
        with pytest.raises(IntegrityError):
            bound.retrieve(digest)
        with pytest.raises(IntegrityError):
            bound.retrieve_bounded(digest, max_bytes=7)
        changed = ExecutionGraph()
        changed.add_node(
            "files", node_type=NodeType.SOURCE, plugin_name="blob_rows", config={"blobs": [{**descriptor, "payload_ref": stable_hash({})}]}
        )
        with pytest.raises(AuditIntegrityError, match=r"payload dependency|Payload dependency|payload site"):
            collect_source_payload_refs(factory, "origin", source_store=store, graph=changed)
        with db.write_connection() as conn:
            conn.execute(
                operations_table.update()
                .where(operations_table.c.operation_id == op.operation_id)
                .values(status="open", completed_at=None, duration_ms=None)
            )
        with pytest.raises(AuditIntegrityError, match="completed source"):
            collect_source_payload_refs(factory, "origin", source_store=store, graph=graph)
