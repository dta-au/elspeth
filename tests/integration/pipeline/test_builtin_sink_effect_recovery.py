"""Recovery proofs for the real local-file sink effect adapters."""

from __future__ import annotations

import csv
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from elspeth.contracts import Artifact, NodeType, PendingOutcome, RoutingMode, TerminalOutcome, TerminalPath, TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.sink_effects import SinkEffectRole, SinkEffectState
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.executors.sink import DiversionCounts, SinkExecutor
from elspeth.engine.executors.sink_effects import SinkEffectCoordinator, SinkEffectExecutionSeam, SinkEffectInjectedFault
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.infrastructure.base import BaseSink
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.sinks.text_sink import TextSink
from tests.fixtures.base_classes import create_observed_contract, inject_write_failure
from tests.fixtures.landscape import leader_coordination_token, make_factory, register_test_node
from tests.fixtures.sink_effects import required_fields_promised_to


def _tokens(
    factory: RecorderFactory,
    *,
    run_id: str,
    source_id: str,
    rows: list[dict[str, object]],
) -> list[TokenInfo]:
    result: list[TokenInfo] = []
    for index, row_data in enumerate(rows):
        row, durable = factory.data_flow.create_row_with_token(
            source_node_id=source_id,
            row_index=index,
            data=row_data,
            source_row_index=index,
            ingest_sequence=index,
            coordination_token=leader_coordination_token(factory, run_id),
        )
        result.append(
            TokenInfo(
                row_id=row.row_id,
                token_id=durable.token_id,
                row_data=PipelineRow(row_data, create_observed_contract(row_data)),
            )
        )
    return result


def _begin(db: LandscapeDB) -> tuple[RecorderFactory, str, str]:
    factory = make_factory(db)
    run = factory.run_lifecycle.begin_run(
        config={},
        canonical_version="v1",
        openrouter_catalog_sha256="0" * 64,
        openrouter_catalog_source="bundled",
    )
    source_id = register_test_node(
        factory.data_flow,
        run.run_id,
        "source",
        node_type=NodeType.SOURCE,
        plugin_name="source",
    )
    return factory, run.run_id, source_id


def _register_sink(factory: RecorderFactory, run_id: str, *, name: str, plugin_name: str) -> str:
    return register_test_node(
        factory.data_flow,
        run_id,
        name,
        node_type=NodeType.SINK,
        plugin_name=plugin_name,
    )


def _csv_sink(path: Path, *, encoding: str = "utf-8", on_write_failure: str = "discard") -> CSVSink:
    return inject_write_failure(
        CSVSink(
            {
                "path": str(path),
                "encoding": encoding,
                "mode": "write",
                "schema": {"mode": "observed"},
            }
        ),
        on_write_failure,
    )


def _json_sink(path: Path, *, on_write_failure: str = "discard") -> JSONSink:
    return inject_write_failure(
        JSONSink(
            {
                "path": str(path),
                "format": "jsonl",
                "mode": "write",
                "schema": {"mode": "observed"},
            }
        ),
        on_write_failure,
    )


def _text_sink(path: Path, *, on_write_failure: str = "discard") -> TextSink:
    return inject_write_failure(
        TextSink(
            {
                "path": str(path),
                "field": "message",
                "mode": "write",
                "schema": {"mode": "observed"},
            }
        ),
        on_write_failure,
    )


def _pending_success() -> PendingOutcome:
    return PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW)


def _write(
    *,
    factory: RecorderFactory,
    run_id: str,
    sink: BaseSink,
    tokens: list[TokenInfo],
    sink_name: str = "output",
    fault_hook: Callable[[SinkEffectExecutionSeam], None] | None = None,
) -> tuple[Artifact | None, DiversionCounts]:
    assert sink.node_id is not None
    ctx = PluginContext(run_id=run_id, config={}, landscape=factory.plugin_audit_writer(), node_id=sink.node_id)
    return SinkExecutor(
        factory.execution,
        factory.data_flow,
        SpanFactory(),
        run_id,
        factory=factory,
        worker_id="worker-a",
        sink_effect_fault_hook=fault_hook,
        coordination_token=leader_coordination_token(factory, run_id),
        declared_input_proof=required_fields_promised_to(sink),
    ).write(
        sink,
        tokens,
        ctx,
        1,
        sink_name=sink_name,
        pending_outcome=_pending_success(),
        effect_mode="write",
        join_group_id_by_token={t.token_id: None for t in tokens},
        error_hash_by_token={t.token_id: None for t in tokens},
    )


def test_csv_mixed_primary_publishes_accepted_row_and_discards_exact_diversion(tmp_path: Path) -> None:
    output = tmp_path / "mixed.csv"
    db = LandscapeDB(f"sqlite:///{tmp_path / 'mixed.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name="csv")
        accepted, diverted = _tokens(
            factory,
            run_id=run_id,
            source_id=source_id,
            rows=[{"id": 1}, {"id": 2, "unexpected": "quarantine me"}],
        )
        sink = _csv_sink(output)
        sink.node_id = sink_id

        artifact, counts = _write(factory=factory, run_id=run_id, sink=sink, tokens=[accepted, diverted])

        assert artifact is not None
        assert artifact.publication_performed is True
        assert counts == DiversionCounts(discard_mode=1)
        with output.open(newline="", encoding="utf-8") as stream:
            assert list(csv.DictReader(stream)) == [{"id": "1"}]

        accepted_outcome = factory.data_flow.get_token_outcome(accepted.token_id)
        diverted_outcome = factory.data_flow.get_token_outcome(diverted.token_id)
        assert accepted_outcome is not None
        assert accepted_outcome.outcome is TerminalOutcome.SUCCESS
        assert accepted_outcome.path is TerminalPath.DEFAULT_FLOW
        assert accepted_outcome.sink_name == "output"
        assert diverted_outcome is not None
        assert diverted_outcome.outcome is TerminalOutcome.FAILURE
        assert diverted_outcome.path is TerminalPath.SINK_DISCARDED
        assert diverted_outcome.sink_name == "__discard__"

        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 1
        assert effects[0].state is SinkEffectState.FINALIZED
        members = factory.execution.sink_effects.get_members(effects[0].effect_id)
        assert [(member.ordinal, member.prepared_disposition) for member in members] == [(0, "accepted"), (1, "diverted")]
    finally:
        db.close()


def test_csv_primary_routes_one_diversion_through_linked_json_failsink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary_output = tmp_path / "primary.csv"
    failsink_output = tmp_path / "failsink.jsonl"
    db = LandscapeDB(f"sqlite:///{tmp_path / 'linked.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        primary_id = _register_sink(factory, run_id, name="output", plugin_name="csv")
        failsink_id = _register_sink(factory, run_id, name="quarantine", plugin_name="json")
        edge = factory.data_flow.register_edge(
            primary_id, failsink_id, "__failsink__", RoutingMode.DIVERT, coordination_token=leader_coordination_token(factory, run_id)
        )
        accepted, diverted = _tokens(
            factory,
            run_id=run_id,
            source_id=source_id,
            rows=[{"id": 1}, {"id": 2, "unexpected": "preserve me"}],
        )
        primary = _csv_sink(primary_output, on_write_failure="quarantine")
        primary.node_id = primary_id
        failsink = _json_sink(failsink_output)
        failsink.node_id = failsink_id
        ctx = PluginContext(run_id=run_id, config={}, landscape=factory.plugin_audit_writer(), node_id=primary_id)
        returned_commits = 0

        def lose_failsink_response(seam: SinkEffectExecutionSeam) -> None:
            nonlocal returned_commits
            if seam is not SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN:
                return
            returned_commits += 1
            if returned_commits == 2:
                raise SinkEffectInjectedFault(seam)

        with pytest.raises(SinkEffectInjectedFault):
            SinkExecutor(
                factory.execution,
                factory.data_flow,
                SpanFactory(),
                run_id,
                factory=factory,
                worker_id="worker-a",
                sink_effect_fault_hook=lose_failsink_response,
                coordination_token=leader_coordination_token(factory, run_id),
            ).write(
                primary,
                [accepted, diverted],
                ctx,
                1,
                sink_name="output",
                pending_outcome=_pending_success(),
                effect_mode="write",
                failsink=failsink,
                failsink_name="quarantine",
                failsink_effect_mode="write",
                failsink_edge_id=edge.edge_id,
                join_group_id_by_token={t.token_id: None for t in [accepted, diverted]},
                error_hash_by_token={t.token_id: None for t in [accepted, diverted]},
            )

        first_effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        first_primary = next(effect for effect in first_effects if effect.role is SinkEffectRole.PRIMARY)
        first_failsink = next(effect for effect in first_effects if effect.role is SinkEffectRole.FAILSINK)
        assert first_primary.state is SinkEffectState.FINALIZED
        assert first_failsink.state is SinkEffectState.IN_FLIGHT
        assert factory.data_flow.get_token_outcome(diverted.token_id) is None

        recovered_factory = make_factory(db)
        recovered_primary = _csv_sink(primary_output, on_write_failure="quarantine")
        recovered_primary.node_id = primary_id
        recovered_failsink = _json_sink(failsink_output)
        recovered_failsink.node_id = failsink_id
        recovered_ctx = PluginContext(
            run_id=run_id,
            config={},
            landscape=recovered_factory.plugin_audit_writer(),
            node_id=primary_id,
        )
        artifact, counts = SinkExecutor(
            recovered_factory.execution,
            recovered_factory.data_flow,
            SpanFactory(),
            run_id,
            factory=recovered_factory,
            worker_id="worker-a",
            coordination_token=leader_coordination_token(recovered_factory, run_id),
        ).write(
            recovered_primary,
            [accepted, diverted],
            recovered_ctx,
            1,
            sink_name="output",
            pending_outcome=_pending_success(),
            effect_mode="write",
            failsink=recovered_failsink,
            failsink_name="quarantine",
            failsink_effect_mode="write",
            failsink_edge_id=edge.edge_id,
            join_group_id_by_token={t.token_id: None for t in [accepted, diverted]},
            error_hash_by_token={t.token_id: None for t in [accepted, diverted]},
        )

        assert artifact is not None
        assert counts == DiversionCounts(failsink_mode=1)
        with primary_output.open(newline="", encoding="utf-8") as stream:
            assert list(csv.DictReader(stream)) == [{"id": "1"}]
        quarantined = [json.loads(line) for line in failsink_output.read_text(encoding="utf-8").splitlines()]
        assert len(quarantined) == 1
        assert quarantined[0]["id"] == 2
        assert quarantined[0]["unexpected"] == "preserve me"
        assert quarantined[0]["__diverted_from"] == "output"
        assert quarantined[0]["__diversion_reason"].startswith("effect-diversion:")

        accepted_outcome = recovered_factory.data_flow.get_token_outcome(accepted.token_id)
        diverted_outcome = recovered_factory.data_flow.get_token_outcome(diverted.token_id)
        assert accepted_outcome is not None and accepted_outcome.outcome is TerminalOutcome.SUCCESS
        assert diverted_outcome is not None
        assert diverted_outcome.outcome is TerminalOutcome.TRANSIENT
        assert diverted_outcome.path is TerminalPath.SINK_FALLBACK_TO_FAILSINK
        assert diverted_outcome.sink_name == "quarantine"

        effects = recovered_factory.execution.sink_effects.get_effects_for_run(run_id)
        primary_effect = next(effect for effect in effects if effect.role is SinkEffectRole.PRIMARY)
        failsink_effect = next(effect for effect in effects if effect.role is SinkEffectRole.FAILSINK)
        assert primary_effect.state is SinkEffectState.FINALIZED
        assert failsink_effect.state is SinkEffectState.FINALIZED
        assert failsink_effect.primary_effect_id == primary_effect.effect_id
        coordinator = SinkEffectCoordinator(
            factory=recovered_factory, worker_id="worker-a", coordination_token=leader_coordination_token(recovered_factory, run_id)
        )
        members = coordinator._effects.get_members(failsink_effect.effect_id)
        restored = coordinator._restore_routing_context_members(failsink_effect, members)
        assert [member.token_id for member in restored] == [diverted.token_id]
        monkeypatch.setattr(coordinator._effects, "get_effect", lambda _effect_id: replace(primary_effect, effect_id="f" * 64))
        with pytest.raises(LandscapeRecordError, match="primary effect is divergent"):
            coordinator._restore_routing_context_members(failsink_effect, members)
        primary_state = next(
            state for state in recovered_factory.query.get_node_states_for_token(diverted.token_id) if state.node_id == primary_id
        )
        routing_events = recovered_factory.query.get_routing_events(primary_state.state_id)
        assert len(routing_events) == 1
        assert routing_events[0].edge_id == edge.edge_id
        assert routing_events[0].mode is RoutingMode.DIVERT
    finally:
        db.close()


@pytest.mark.parametrize("kind", ("csv", "json"))
def test_builtin_local_sink_response_loss_reconciles_without_duplicate_publication(
    tmp_path: Path,
    kind: Literal["csv", "json"],
) -> None:
    suffix = ".csv" if kind == "csv" else ".jsonl"
    output = tmp_path / f"response-loss{suffix}"
    db = LandscapeDB(f"sqlite:///{tmp_path / f'{kind}-response-loss.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name=kind)
        token = _tokens(factory, run_id=run_id, source_id=source_id, rows=[{"id": 1, "value": "once"}])[0]

        fired = False

        def lose_first_response(seam: SinkEffectExecutionSeam) -> None:
            nonlocal fired
            if seam is SinkEffectExecutionSeam.AFTER_EFFECT_BEFORE_RETURN and not fired:
                fired = True
                raise SinkEffectInjectedFault(seam)

        first = _csv_sink(output) if kind == "csv" else _json_sink(output)
        first.node_id = sink_id
        with pytest.raises(SinkEffectInjectedFault):
            _write(factory=factory, run_id=run_id, sink=first, tokens=[token], fault_hook=lose_first_response)

        recovered_factory = make_factory(db)
        recovered = _csv_sink(output) if kind == "csv" else _json_sink(output)
        recovered.node_id = sink_id
        artifact, counts = _write(factory=recovered_factory, run_id=run_id, sink=recovered, tokens=[token])

        assert artifact is not None
        assert counts == DiversionCounts()
        if kind == "csv":
            with output.open(newline="", encoding="utf-8") as stream:
                assert list(csv.DictReader(stream)) == [{"id": "1", "value": "once"}]
        else:
            assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == [{"id": 1, "value": "once"}]
        effects = recovered_factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 1
        assert effects[0].state is SinkEffectState.FINALIZED
        assert effects[0].artifact_id == artifact.artifact_id
        outcome = recovered_factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome is TerminalOutcome.SUCCESS
        assert outcome.path is TerminalPath.DEFAULT_FLOW
    finally:
        db.close()


@pytest.mark.parametrize("kind", ("csv", "json", "text"))
def test_builtin_local_sink_second_effect_classifies_only_current_members(
    tmp_path: Path,
    kind: Literal["csv", "json", "text"],
) -> None:
    suffix = {"csv": ".csv", "json": ".jsonl", "text": ".txt"}[kind]
    output = tmp_path / f"second-effect{suffix}"
    db = LandscapeDB(f"sqlite:///{tmp_path / f'{kind}-second-effect.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name=kind)
        rows: list[dict[str, object]] = [{"message": "one"}, {"message": "two"}] if kind == "text" else [{"id": 1}, {"id": 2}]
        first_token, second_token = _tokens(factory, run_id=run_id, source_id=source_id, rows=rows)

        def configured_sink() -> CSVSink | JSONSink | TextSink:
            sink = _csv_sink(output) if kind == "csv" else _json_sink(output) if kind == "json" else _text_sink(output)
            sink.node_id = sink_id
            return sink

        first_artifact, first_counts = _write(
            factory=factory,
            run_id=run_id,
            sink=configured_sink(),
            tokens=[first_token],
        )
        second_artifact, second_counts = _write(
            factory=factory,
            run_id=run_id,
            sink=configured_sink(),
            tokens=[second_token],
        )

        assert first_artifact is not None
        assert second_artifact is not None
        assert first_counts == DiversionCounts()
        assert second_counts == DiversionCounts()
        if kind == "csv":
            with output.open(newline="", encoding="utf-8") as stream:
                assert list(csv.DictReader(stream)) == [{"id": "1"}, {"id": "2"}]
        elif kind == "json":
            assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == [{"id": 1}, {"id": 2}]
        else:
            assert output.read_bytes() == b"one\ntwo\n"

        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 2
        second_effect = next(effect for effect in effects if effect.predecessor_effect_id is not None)
        second_members = factory.execution.sink_effects.get_members(second_effect.effect_id)
        assert [(member.ordinal, member.prepared_disposition) for member in second_members] == [(0, "accepted")]
    finally:
        db.close()


def test_json_effect_thaws_nested_pipeline_rows_before_serialization(tmp_path: Path) -> None:
    output = tmp_path / "nested.jsonl"
    db = LandscapeDB(f"sqlite:///{tmp_path / 'nested.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name="json")
        nested_row: dict[str, object] = {
            "id": 1,
            "payload": {
                "flags": [True, False],
                "items": [{"code": "A"}, {"code": "B"}],
            },
        }
        token = _tokens(factory, run_id=run_id, source_id=source_id, rows=[nested_row])[0]
        sink = _json_sink(output)
        sink.node_id = sink_id

        artifact, counts = _write(factory=factory, run_id=run_id, sink=sink, tokens=[token])

        assert artifact is not None
        assert counts == DiversionCounts()
        assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == [nested_row]
        outcome = factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome is TerminalOutcome.SUCCESS
        assert outcome.path is TerminalPath.DEFAULT_FLOW
    finally:
        db.close()


def test_all_diverted_csv_primary_is_virtual_no_publication_and_discards_deterministically(tmp_path: Path) -> None:
    output = tmp_path / "all-diverted.csv"
    db = LandscapeDB(f"sqlite:///{tmp_path / 'all-diverted.db'}")
    try:
        factory, run_id, source_id = _begin(db)
        sink_id = _register_sink(factory, run_id, name="output", plugin_name="csv")
        token = _tokens(factory, run_id=run_id, source_id=source_id, rows=[{"value": "café"}])[0]
        sink = _csv_sink(output, encoding="ascii")
        sink.node_id = sink_id

        artifact, counts = _write(factory=factory, run_id=run_id, sink=sink, tokens=[token])

        assert artifact is not None
        assert artifact.publication_performed is False
        assert artifact.publication_evidence_kind == "virtual"
        assert artifact.size_bytes == 0
        assert not output.exists()
        assert counts == DiversionCounts(discard_mode=1)
        outcome = factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome is TerminalOutcome.FAILURE
        assert outcome.path is TerminalPath.SINK_DISCARDED
        effects = factory.execution.sink_effects.get_effects_for_run(run_id)
        assert len(effects) == 1
        assert effects[0].state is SinkEffectState.FINALIZED
        assert effects[0].publication_performed is False
        assert effects[0].publication_evidence_kind == "virtual"
    finally:
        db.close()
