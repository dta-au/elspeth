"""An owned declaration breach must end the run with a durable terminal.

The source row is canonical in both cases. The invalid spelling belongs to
plugin code. External JSON key rejection and continuation are covered in
test_source_quarantine_kinds.py.
"""

import json
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, RunStatus
from elspeth.contracts.declaration_contracts import _attach_contract_name_from_dispatcher
from elspeth.contracts.enums import NodeStateStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import PassThroughContractViolation, SourceGuaranteedFieldsViolation, UndeclaredOutputFieldsViolation
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.model_loaders import NodeStateLoader, TokenOutcomeLoader
from elspeth.core.landscape.schema import node_states_table, runs_table, token_outcomes_table, tokens_table
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.plugins import PassTransform
from tests.fixtures.stores import MockPayloadStore


class _UndeclaredCreator(PassTransform):
    determinism = Determinism.DETERMINISTIC

    def __init__(self, created_name: str) -> None:
        super().__init__(name="undeclared_creator")
        self._output_schema_config = SchemaConfig.from_dict({"mode": "observed"})
        self._created_name = created_name

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        output = PipelineRow({**row.to_dict(), self._created_name: 1}, row.contract)
        return TransformResult.success(output, success_reason={"action": "test"})


@pytest.mark.parametrize("source_boundary", [False, True], ids=["item", "leader"])
@pytest.mark.parametrize("field", ["extra", "extra\ud800"], ids=["ordinary", "unencodable"])
def test_declaration_failure_retains_origin_and_terminal(source_boundary: bool, field: str) -> None:
    source, transforms, sinks, graph = build_linear_pipeline(
        [{"value": 42}], transforms=[] if source_boundary else [_UndeclaredCreator(field)]
    )
    if source_boundary:
        # A runtime declaration fault, independent of graph/config encoding.
        source.declared_guaranteed_fields = frozenset({field})
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform) for transform in transforms],
        sinks={"default": as_sink(sinks["default"])},
    )
    expected = SourceGuaranteedFieldsViolation if source_boundary else UndeclaredOutputFieldsViolation
    with LandscapeDB.in_memory() as db:
        with pytest.raises(expected) as caught:
            Orchestrator(db).run(config, graph=graph, payload_store=MockPayloadStore())
        assert sinks["default"].results == []
        with db.connection() as conn:
            run = conn.execute(select(runs_table)).one()
            token = conn.execute(select(tokens_table)).one()
            terminal = conn.execute(select(token_outcomes_table)).one()
            state = conn.execute(select(node_states_table).where(node_states_table.c.status == NodeStateStatus.FAILED.value)).one()

    failure = caught.value
    assert run.status == RunStatus.FAILED.value
    assert terminal.run_id == token.run_id == state.run_id == run.run_id == failure.run_id
    assert terminal.token_id == token.token_id == state.token_id == failure.token_id
    assert state.node_id == failure.node_id
    assert terminal.completed == 1
    assert terminal.outcome == TerminalOutcome.FAILURE.value
    assert terminal.path == TerminalPath.UNROUTED.value
    assert terminal.error_hash
    recorded_state = NodeStateLoader().load(state)
    recorded_terminal = TokenOutcomeLoader().load(terminal)
    assert recorded_state.status is NodeStateStatus.FAILED
    assert recorded_state.error_json is not None
    assert recorded_terminal.context_json is not None
    error = json.loads(recorded_state.error_json)
    context = json.loads(recorded_terminal.context_json)
    assert error["type"] == context["exception_type"] == expected.__name__
    assert context["contract_name"] == failure.contract_name
    assert context["plugin"] == failure.plugin
    assert context["run_id"] == run.run_id
    assert context["node_id"] == state.node_id
    assert context["token_id"] == token.token_id
    assert context["row_id"] == token.row_id
    assert error["context"] == context
    if field == "extra":
        assert "payload_unavailable" not in context
        if source_boundary:
            assert context["payload"]["missing"] == [field]
        else:
            assert context["payload"]["violations"] == [{"emitted_index": 0, "undeclared": [field]}]
    else:
        assert context["payload"] is None
        assert context["payload_unavailable"] == "unencodable_text"
        assert context["message"] == error["exception"] == "Declaration violation details contain unencodable text."
        assert r"extra\ud800" not in recorded_terminal.context_json


class _DropsInput(PassTransform):
    determinism = Determinism.DETERMINISTIC
    passes_through_input = True

    def __init__(self, replacement: str, width: int) -> None:
        super().__init__(name="drops_input")
        self._replacement = replacement
        self._width = width

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        data = {f"col{i}": 1 for i in range(self._width - 1)}
        data[self._replacement] = 1
        fields = tuple(FieldContract.inferred(name, name, 1) for name in data)
        contract = SchemaContract(mode="OBSERVED", fields=fields, locked=True)
        output = PipelineRow(data, contract)
        return TransformResult.success(output, success_reason={"action": "test"})


@pytest.mark.parametrize(
    ("replacement", "width"), [("extra", 1), ("extra\ud800", 1), ("extra\ud800", 513)], ids=["ordinary", "unencodable", "wide"]
)
def test_pass_through_failure_preserves_transform_identity(replacement: str, width: int) -> None:
    source, transforms, sinks, graph = build_linear_pipeline([{"value": 42}], transforms=[_DropsInput(replacement, width)])
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform) for transform in transforms],
        sinks={"default": as_sink(sinks["default"])},
    )
    with LandscapeDB.in_memory() as db:
        with pytest.raises(PassThroughContractViolation) as caught:
            Orchestrator(db).run(config, graph=graph, payload_store=MockPayloadStore())
        assert sinks["default"].results == []
        with db.connection() as conn:
            terminal = conn.execute(select(token_outcomes_table)).one()
            state = conn.execute(select(node_states_table).where(node_states_table.c.status == NodeStateStatus.FAILED.value)).one()
    failure = caught.value
    context = json.loads(terminal.context_json)
    assert terminal.outcome == TerminalOutcome.FAILURE.value
    assert terminal.path == TerminalPath.UNROUTED.value
    assert terminal.token_id == state.token_id == context["token_id"] == failure.token_id
    assert terminal.run_id == context["run_id"] == failure.run_id
    assert context["row_id"] == failure.row_id
    assert context["exception_type"] == "PassThroughContractViolation"
    assert json.loads(state.error_json)["context"] == context
    if replacement == "extra":
        assert context["transform"] == failure.transform
        assert context["transform_node_id"] == state.node_id == failure.transform_node_id
        assert context["runtime_observed"] == [replacement]
        assert context["divergence_set"] == ["value"]
        assert "payload_unavailable" not in context
    else:
        assert context["plugin"] == failure.transform
        assert context["node_id"] == state.node_id == failure.transform_node_id
        assert context["contract_name"] == "passes_through_input"
        assert context["payload"] is None
        assert context["payload_unavailable"] == "unencodable_text"
        assert context["message"] == "Declaration violation details contain unencodable text."


def test_unencodable_message_alone_preserves_declaration_identity() -> None:
    violation = SourceGuaranteedFieldsViolation(
        plugin="source",
        node_id="node",
        run_id="run",
        row_id="row",
        token_id="token",
        payload={"declared": ["x"], "runtime_observed": [], "missing": ["x"]},
        message="invalid\udfff",
    )
    _attach_contract_name_from_dispatcher(violation, "source_guaranteed_fields")
    context = violation.to_audit_dict()
    assert context["contract_name"] == "source_guaranteed_fields"
    assert context["payload"] is None
    assert context["payload_unavailable"] == "unencodable_text"
    assert str(violation) == context["message"] == "Declaration violation details contain unencodable text."


def test_unencodable_text_cannot_mask_invalid_numeric_evidence() -> None:
    with pytest.raises(ValueError, match="NaN"):
        SourceGuaranteedFieldsViolation(
            plugin="source",
            node_id="node",
            run_id="run",
            row_id="row",
            token_id="token",
            payload={"declared": ["x\ud800"], "runtime_observed": [], "missing": [float("nan")]},
            message="broken declaration",
        )
