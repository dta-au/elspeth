# tests/integration/plugins/llm/test_multi_query.py
"""Integration tests for multi-query LLM transform.

Tests verify the multi-query transform processes multiple named queries
correctly through the executor, using the unified LLMTransform with
provider="azure" and queries dict config.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import closing, contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts import NodeType, TransformResult
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.identity import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler import serialize_row_payload
from elspeth.engine.executors import TransformExecutor
from elspeth.engine.spans import SpanFactory
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.testing import make_pipeline_row
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token, make_factory

DYNAMIC_SCHEMA = {"mode": "observed"}


class _CallRecord:
    def __init__(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.args = args
        self.kwargs = kwargs


class _CallRecorder:
    def __init__(self, side_effect: Any = None) -> None:
        self.side_effect = side_effect
        self.call_args: _CallRecord | None = None
        self.call_args_list: list[_CallRecord] = []

    @property
    def call_count(self) -> int:
        return len(self.call_args_list)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        record = _CallRecord(args, kwargs)
        self.call_args = record
        self.call_args_list.append(record)
        if self.side_effect is not None:
            return self.side_effect(*args, **kwargs)
        return None


class _AzureOpenAIClientDouble:
    def __init__(self, create_response: Any) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=_CallRecorder(create_response)))
        self.close = _CallRecorder()


def make_full_config() -> dict[str, Any]:
    """Create realistic config with 10 named queries (2 case studies x 5 criteria).

    Uses the unified LLMTransform queries dict format where each query has
    named input_fields mapping template variables to row columns, and
    output_fields defining typed output columns.
    """
    return {
        "provider": "azure",
        "deployment_name": "gpt-4o",
        "endpoint": "https://test.openai.azure.com",
        "api_key": "test-key",
        "system_prompt": 'You are an assessment AI. Respond in JSON: {"score": <0-100>, "rationale": "<text>"}',
        "prompt_template": """
Case Study:
Background: {{ row.background }}
Symptoms: {{ row.symptoms }}
History: {{ row.history }}

Criterion: {{ row.criterion_name }}
Description: {{ row.criterion_description }}

Assess this case against the criterion.
""",
        "queries": {
            "cs1_diagnosis": {
                "input_fields": {
                    "background": "cs1_background",
                    "symptoms": "cs1_symptoms",
                    "history": "cs1_history",
                    "criterion_name": "cs1_diagnosis_criterion_name",
                    "criterion_description": "cs1_diagnosis_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs1_treatment": {
                "input_fields": {
                    "background": "cs1_background",
                    "symptoms": "cs1_symptoms",
                    "history": "cs1_history",
                    "criterion_name": "cs1_treatment_criterion_name",
                    "criterion_description": "cs1_treatment_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs1_prognosis": {
                "input_fields": {
                    "background": "cs1_background",
                    "symptoms": "cs1_symptoms",
                    "history": "cs1_history",
                    "criterion_name": "cs1_prognosis_criterion_name",
                    "criterion_description": "cs1_prognosis_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs1_risk": {
                "input_fields": {
                    "background": "cs1_background",
                    "symptoms": "cs1_symptoms",
                    "history": "cs1_history",
                    "criterion_name": "cs1_risk_criterion_name",
                    "criterion_description": "cs1_risk_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs1_followup": {
                "input_fields": {
                    "background": "cs1_background",
                    "symptoms": "cs1_symptoms",
                    "history": "cs1_history",
                    "criterion_name": "cs1_followup_criterion_name",
                    "criterion_description": "cs1_followup_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs2_diagnosis": {
                "input_fields": {
                    "background": "cs2_background",
                    "symptoms": "cs2_symptoms",
                    "history": "cs2_history",
                    "criterion_name": "cs2_diagnosis_criterion_name",
                    "criterion_description": "cs2_diagnosis_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs2_treatment": {
                "input_fields": {
                    "background": "cs2_background",
                    "symptoms": "cs2_symptoms",
                    "history": "cs2_history",
                    "criterion_name": "cs2_treatment_criterion_name",
                    "criterion_description": "cs2_treatment_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs2_prognosis": {
                "input_fields": {
                    "background": "cs2_background",
                    "symptoms": "cs2_symptoms",
                    "history": "cs2_history",
                    "criterion_name": "cs2_prognosis_criterion_name",
                    "criterion_description": "cs2_prognosis_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs2_risk": {
                "input_fields": {
                    "background": "cs2_background",
                    "symptoms": "cs2_symptoms",
                    "history": "cs2_history",
                    "criterion_name": "cs2_risk_criterion_name",
                    "criterion_description": "cs2_risk_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
            "cs2_followup": {
                "input_fields": {
                    "background": "cs2_background",
                    "symptoms": "cs2_symptoms",
                    "history": "cs2_history",
                    "criterion_name": "cs2_followup_criterion_name",
                    "criterion_description": "cs2_followup_criterion_desc",
                },
                "output_fields": [
                    {"suffix": "score", "type": "integer"},
                    {"suffix": "rationale", "type": "string"},
                ],
            },
        },
        "schema": {"mode": "observed"},
        "required_input_fields": [],  # Explicit opt-out for this test
        "pool_size": 10,  # All 10 queries in parallel
        "temperature": 0.0,
    }


@contextmanager
def mock_azure_openai_multi_query(
    responses: list[dict[str, Any]],
) -> Generator[_AzureOpenAIClientDouble, None, None]:
    """Context manager to mock Azure OpenAI for multi-query processing.

    Args:
        responses: List of response dicts to return in order (cycles if exhausted)

    Yields:
        Client double for assertions
    """
    call_count = [0]

    def make_response(**_kwargs: Any) -> SimpleNamespace:
        content = json.dumps(responses[call_count[0] % len(responses)])
        call_count[0] += 1
        raw_response = {
            "model": "gpt-4o",
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        }
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=content),
                )
            ],
            model="gpt-4o",
            usage=SimpleNamespace(prompt_tokens=50, completion_tokens=20, cost=0.001),
            model_dump=lambda *_args, **_kwargs: raw_response,
        )

    with patch("openai.AzureOpenAI") as mock_azure_class:
        mock_client = _AzureOpenAIClientDouble(make_response)
        mock_azure_class.return_value = mock_client
        yield mock_client


@pytest.fixture
def factory(tmp_path) -> RecorderFactory:
    """Create factory with file-based DB for cross-thread access.

    LLMTransform uses BatchTransformMixin which processes
    rows in a background thread. SQLite in-memory databases are
    per-connection, so the background thread would get an empty DB.
    A file-based temp DB is shared across threads correctly.
    """
    db = LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}")
    return make_factory(db)


@pytest.fixture
def executor(factory: RecorderFactory) -> TransformExecutor:
    """Create TransformExecutor for testing."""
    spans = SpanFactory()
    step_resolver = lambda node_id: 0  # noqa: E731
    return TransformExecutor(
        factory.execution, spans, step_resolver, data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
    )


@pytest.fixture
def run_id(factory: RecorderFactory) -> str:
    """Create a run for testing."""
    run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
    return run.run_id


@pytest.fixture
def node_id(factory: RecorderFactory, run_id: str) -> str:
    """Create a node for testing."""
    schema = SchemaConfig.from_dict(DYNAMIC_SCHEMA)
    node = factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, run_id),
        plugin_name="llm",
        node_type=NodeType.TRANSFORM,
        plugin_version="1.0",
        config={},
        schema_config=schema,
    )
    return node.node_id


def create_token_in_factory(
    factory: RecorderFactory,
    run_id: str,
    node_id: str,
    row_id: str,
    token_id: str,
    row_data: dict[str, Any],
    row_index: int = 0,
) -> TokenInfo:
    """Create row and token in factory, return TokenInfo."""
    row, db_token = factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run_id),
        source_node_id=node_id,
        row_index=row_index,
        data=row_data,
        row_id=row_id,
        token_id=token_id,
        source_row_index=row_index,
        ingest_sequence=row_index,
    )
    # Wrap row_data in PipelineRow with contract
    pipeline_row = make_pipeline_row(row_data)
    return TokenInfo(row_id=row.row_id, token_id=db_token.token_id, row_data=pipeline_row)


def _claim_context(factory: RecorderFactory, run_id: str, node_id: str, token: TokenInfo, *, ingest_sequence: int = 0) -> PluginContext:
    """Bind the executor to a real scheduler claim for this input row."""
    leader = leader_coordination_token(factory, run_id)
    item = factory.scheduler.enqueue_ready_claimed(
        member_token=leader.membership,
        token_id=token.token_id,
        row_id=token.row_id,
        node_id=node_id,
        step_index=0,
        ingest_sequence=ingest_sequence,
        row_payload_json=serialize_row_payload(token.row_data),
        lease_owner=leader.worker_id,
        lease_seconds=300,
    )
    return make_context(
        run_id=run_id,
        node_id=node_id,
        token=token,
        landscape=factory.plugin_audit_writer(),
        coordination_token=leader,
        work_item=item,
    )


def attribute_ordered_semantic_calls(transform, original_row, calls, factory, *, completed):
    """Test-local reconstruction from the recorded stream, with no publication claim for a crash prefix."""
    from elspeth.contracts import CallStatus, CallType, propagate_contract
    from elspeth.contracts.errors import DeclaredOutputTypeViolation
    from elspeth.contracts.schema_contract import PipelineRow
    from elspeth.contracts.token_usage import TokenUsage
    from elspeth.plugins.transforms.llm import populate_llm_operational_fields
    from elspeth.plugins.transforms.llm.provider import classify_finish_reason_failure, finish_reason_from_raw_response
    from elspeth.plugins.transforms.llm.validation import extract_structured_fields, strip_markdown_fences

    plan = transform._config.ordered_query_plan()
    semantic = sorted((call for call in calls if call.call_type is CallType.LLM), key=lambda call: call.call_index)
    accepted_row = original_row
    query_index = 0
    attributed = []
    for call_index, call in enumerate(semantic):
        spec = plan.specs[query_index]
        if call.status is CallStatus.ERROR:
            error = json.loads(call.error_json)
            # A call can permit another attempt even when the row has spent its budget.
            attributed.append((spec.name, "retryable" if error["retryable"] else "rejected"))
            if not error["retryable"]:
                break
            continue
        assert call.response_ref is not None
        response = json.loads(factory.payload_store.retrieve(call.response_ref))
        if classify_finish_reason_failure(finish_reason_from_raw_response(response["raw_response"])) is not None:
            attributed.append((spec.name, "rejected"))
            break
        content = strip_markdown_fences(response["content"])
        extracted, error = extract_structured_fields(content, spec.output_fields) if spec.output_fields else ({}, None)
        if error is not None:
            attributed.append((spec.name, "rejected"))
            break
        fields = {f"{spec.name}_{suffix}": value for suffix, value in extracted.items()}
        prefix = f"{spec.name}_{transform._config.response_field}"
        fields[prefix] = content
        populate_llm_operational_fields(fields, prefix, usage=TokenUsage.from_dict(response["usage"]), model=response["model"])
        output = {**accepted_row.to_dict(), **fields}
        contract = propagate_contract(input_contract=accepted_row.contract, output_row=output, transform_adds_fields=True)
        candidate = PipelineRow(output, transform._apply_declared_output_field_contracts(contract))
        try:
            transform._verify_intermediate_output(accepted_row, candidate)
        except DeclaredOutputTypeViolation:
            attributed.append((spec.name, "rejected"))
            break
        accepted = completed or call_index < len(semantic) - 1
        attributed.append((spec.name, "accepted" if accepted else "unknown"))
        accepted_row = candidate
        query_index += 1
    return attributed


class TestMultiQueryIntegration:
    """Full integration tests for multi-query transform via TransformExecutor."""

    def test_ordered_identical_requests_retries_and_transport_filtering(
        self, factory: RecorderFactory, executor: TransformExecutor, run_id: str, node_id: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import replace

        import httpx
        import openai

        from elspeth.contracts import CallType
        from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

        config = ordered_options()
        config.update(deployment_name="gpt-4o", endpoint="https://test.openai.azure.com", api_key="test-key", required_input_fields=[])
        for query in config["queries"]:
            query.update(input_fields={"text": "text"}, template="{{ row.text }}", output_fields=[{"suffix": "score", "type": "integer"}])
        node_id = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="llm",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config=config,
            schema_config=SchemaConfig.from_dict(DYNAMIC_SCHEMA),
        ).node_id
        monkeypatch.setattr("elspeth.plugins.transforms.llm.service_wait.time.sleep", lambda _: None)
        with mock_azure_openai_multi_query([{"score": 5}, {"score": 6}]) as client, closing(LLMTransform(config)) as transform:
            create = client.chat.completions.create.side_effect
            attempts = 0

            def retry_b(**kwargs):
                nonlocal attempts
                attempts += 1
                if attempts in (2, 3):
                    raise openai.RateLimitError(
                        "synthetic capacity",
                        response=httpx.Response(429, request=httpx.Request("POST", "https://test.openai.azure.com")),
                        body={},
                    )
                return create(**kwargs)

            client.chat.completions.create.side_effect = retry_b
            transform.node_id = node_id
            transform.on_error = "discard"
            transform.on_start(
                make_context(
                    run_id=run_id, landscape=factory.plugin_audit_writer(), coordination_token=leader_coordination_token(factory, run_id)
                )
            )
            token = create_token_in_factory(factory, run_id, node_id, "retry-row", "retry-token", {"text": "identical"})
            result, _, _ = executor.execute_transform(
                transform=transform, token=token, ctx=_claim_context(factory, run_id, node_id, token), attempt=FIRST_NODE_ATTEMPT
            )
            assert result.status == "success"
            (state,) = factory.query.get_node_states_for_token(token.token_id)
            calls = factory.query.get_calls(state.state_id)
            assert len(calls) == 4
            assert len({call.request_hash for call in calls}) == 1
            assert attribute_ordered_semantic_calls(transform, token.row_data, calls, factory, completed=True) == [
                ("extract", "accepted"),
                ("assess", "retryable"),
                ("assess", "retryable"),
                ("assess", "accepted"),
            ]
            transport = replace(calls[0], call_type=CallType.HTTP, call_id="synthetic-transport")
            assert attribute_ordered_semantic_calls(
                transform, token.row_data, [transport, *calls], factory, completed=True
            ) == attribute_ordered_semantic_calls(transform, token.row_data, calls, factory, completed=True)

    @pytest.mark.parametrize(
        ("bad_query", "succeeds"),
        [(None, True), (0, False), (1, False), (0, True), (1, True)],
        ids=["None", "0", "1", "recover-extract", "recover-assess"],
    )
    def test_ordered_dependency_audit_and_original_failure_row(
        self, factory: RecorderFactory, executor: TransformExecutor, run_id: str, node_id: str, bad_query: int | None, succeeds: bool
    ) -> None:
        """Retry only the invalid dependency, admitting the next query only after a valid result."""
        from elspeth.contracts import CallStatus, CallType
        from elspeth.contracts.audit import NodeStateCompleted, NodeStateFailed
        from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

        config = ordered_options()
        # This executor fixture deliberately has no graph-proven input table.
        config["required_input_fields"] = []
        config.update(deployment_name="gpt-4o", endpoint="https://test.openai.azure.com", api_key="test-key")
        config["queries"][0]["response_format"] = "structured"
        config["queries"][1]["output_fields"] = [{"suffix": "verdict", "type": "boolean"}]
        config["queries"][1]["response_format"] = "structured"
        node_id = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run_id),
            plugin_name="llm",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config=config,
            schema_config=SchemaConfig.from_dict(DYNAMIC_SCHEMA),
        ).node_id
        token = create_token_in_factory(factory, run_id, node_id, "ordered-row", "ordered-token", {"text": "original"})
        ctx = _claim_context(factory, run_id, node_id, token)
        assert ctx.max_attempts == 3
        responses: list[dict[str, Any]] = [{"score": 5.0}, {"verdict": True}]
        expected = [("extract", "accepted"), ("assess", "accepted")]
        if bad_query is not None:
            # Recover on the last allowed dispatch, or exhaust the same
            # budget without publishing any dependent query.
            name = expected[bad_query][0]
            invalid = {"score": None} if bad_query == 0 else {"verdict": None}
            failures = ctx.max_attempts - 1 if succeeds else ctx.max_attempts
            stop = bad_query if succeeds else len(expected)
            responses[bad_query:stop] = [invalid] * failures
            expected[bad_query:stop] = [(name, "retryable")] * failures
        with mock_azure_openai_multi_query(responses) as client, closing(LLMTransform(config)) as transform:
            transform.node_id = node_id
            transform.on_error = "discard"
            transform.on_start(
                make_context(
                    run_id=run_id,
                    landscape=factory.plugin_audit_writer(),
                    coordination_token=leader_coordination_token(factory, run_id),
                )
            )
            result, returned, error_sink = executor.execute_transform(transform=transform, token=token, ctx=ctx, attempt=FIRST_NODE_ATTEMPT)
            assert result.status == ("success" if succeeds else "error")
            assert token.row_data.to_dict() == {"text": "original"}
            prompts = {"extract": "original", "assess": "5"}
            sent = [call.kwargs["messages"][-1]["content"] for call in client.chat.completions.create.call_args_list]
            assert sent == [prompts[name] for name, _ in expected]
            (state,) = factory.query.get_node_states_for_token(token.token_id)
            calls = [call for call in factory.query.get_calls(state.state_id) if call.call_type is CallType.LLM]
            assert len(calls) == len({call.call_id for call in calls}) == len(expected)
            assert [call.call_index for call in calls] == list(range(len(expected)))
            assert all(call.prompt_tokens == 50 and call.completion_tokens == 20 for call in calls)
            rejected = []
            for call, (name, disposition), response in zip(calls, expected, responses, strict=True):
                assert call.request_ref is not None and call.response_ref is not None
                request = json.loads(factory.payload_store.retrieve(call.request_ref))
                assert request["messages"][-1]["content"] == prompts[name]
                recorded = json.loads(factory.payload_store.retrieve(call.response_ref))
                assert json.loads(recorded["content"]) == response
                if disposition == "accepted":
                    assert call.status is CallStatus.SUCCESS and call.error_json is None
                else:
                    assert call.status is CallStatus.ERROR and call.error_json is not None
                    verdict = json.loads(call.error_json)
                    assert verdict["type"] == "MalformedGenerationError"
                    assert verdict["retryable"] is True and verdict["message"] == "field_type_mismatch"
                    rejected.append({"call_id": call.call_id, "reason": "field_type_mismatch"})
            recorded_node = factory.data_flow.get_node(node_id, run_id)
            assert recorded_node is not None
            recorded_config = json.loads(recorded_node.config_json)
            assert recorded_config["queries"] == config["queries"]
            attribution = attribute_ordered_semantic_calls(transform, token.row_data, calls, factory, completed=succeeds)
            assert attribution == expected
            # A persisted successful response alone is not durable acceptance.
            prefix = attribute_ordered_semantic_calls(transform, token.row_data, calls[:1], factory, completed=False)
            assert prefix[-1][1] == ("retryable" if bad_query == 0 else "unknown")
            errors = factory.data_flow.get_transform_errors_for_token(token.token_id)
            if succeeds:
                assert error_sink is None and errors == []
                assert isinstance(state, NodeStateCompleted) and state.success_reason_json is not None
                metadata = json.loads(state.success_reason_json)["metadata"]
                if rejected:
                    assert metadata["rejected_attempts"] == rejected
                else:
                    assert "rejected_attempts" not in metadata
                assert result.row["extract_score"] == 5
                assert result.row["assess_verdict"] is True
            else:
                assert result.row is None and not result.retryable
                assert returned.row_data.to_dict() == {"text": "original"}
                assert isinstance(state, NodeStateFailed) and state.error_json is not None
                assert result.reason["reason"] == "field_type_mismatch"
                assert result.reason["query_index"] == bad_query
                assert result.reason["discarded_successful_queries"] == bad_query
                assert result.reason["attempts"] == ctx.max_attempts
                assert result.reason["rejected_attempts"] == tuple(rejected)
                (error,) = errors
                assert error_sink == error.destination == "discard"
                assert json.loads(error.row_data_json) == {"text": "original"}
                assert json.loads(error.error_details_json) == json.loads(state.error_json) == deep_thaw(dict(result.reason))

    def test_full_assessment_matrix(
        self,
        factory: RecorderFactory,
        executor: TransformExecutor,
        run_id: str,
        node_id: str,
    ) -> None:
        """Test complete 2x5 assessment matrix (10 LLM calls)."""
        # Generate responses for all 10 queries
        responses: list[dict[str, Any]] = []
        for cs in ["cs1", "cs2"]:
            for crit in ["diagnosis", "treatment", "prognosis", "risk", "followup"]:
                responses.append(
                    {
                        "score": len(responses) * 10,
                        "rationale": f"Assessment for {cs}_{crit}",
                    }
                )

        with (
            mock_azure_openai_multi_query(responses) as mock_client,
            # closing() guarantees the batch runtime's worker threads shut down
            # even when an assertion fails — leaked non-daemon threads block
            # interpreter exit and hang the whole pytest run.
            closing(LLMTransform(make_full_config())) as transform,
        ):
            transform.node_id = node_id
            transform.on_error = "discard"

            ctx = make_context(
                run_id=run_id,
                landscape=factory.plugin_audit_writer(),
                coordination_token=leader_coordination_token(factory, run_id),
            )
            transform.on_start(ctx)

            # Build row data with all named input fields that queries reference
            row_data: dict[str, Any] = {
                "user_id": "user-001",
                "cs1_background": "45yo male, office worker",
                "cs1_symptoms": "Chest pain, shortness of breath",
                "cs1_history": "Family history of heart disease",
                "cs2_background": "32yo female, athlete",
                "cs2_symptoms": "Knee pain after running",
                "cs2_history": "Previous ACL injury",
            }
            # Add criterion name/description fields for each query
            criteria_info = {
                "diagnosis": ("Diagnostic accuracy", "Assess diagnostic accuracy"),
                "treatment": ("Treatment plan", "Assess treatment plan"),
                "prognosis": ("Prognosis accuracy", "Assess prognosis accuracy"),
                "risk": ("Risk identification", "Assess risk identification"),
                "followup": ("Follow-up planning", "Assess follow-up planning"),
            }
            for cs in ["cs1", "cs2"]:
                for crit, (name, desc) in criteria_info.items():
                    row_data[f"{cs}_{crit}_criterion_name"] = name
                    row_data[f"{cs}_{crit}_criterion_desc"] = desc

            token = create_token_in_factory(
                factory,
                run_id,
                node_id,
                row_id="row-1",
                token_id="token-1",
                row_data=row_data,
            )

            result, _, error_sink = executor.execute_transform(
                transform=transform,
                token=token,
                ctx=_claim_context(factory, run_id, node_id, token),
                attempt=FIRST_NODE_ATTEMPT,
            )

            # Should succeed
            assert result.status == "success", f"Expected success, got {result.status}: {result.reason}"
            assert error_sink is None

            # Should have made 10 LLM calls (10 named queries)
            assert mock_client.chat.completions.create.call_count == 10

            # Output should have all assessment fields
            output = result.row
            assert output is not None, "Result row should not be None"
            assert output["user_id"] == "user-001"  # Original preserved

            # Check all score and rationale fields exist (prefixed by query name)
            for cs in ["cs1", "cs2"]:
                for crit in ["diagnosis", "treatment", "prognosis", "risk", "followup"]:
                    query_name = f"{cs}_{crit}"
                    assert f"{query_name}_score" in output, f"Missing {query_name}_score"
                    assert f"{query_name}_rationale" in output, f"Missing {query_name}_rationale"

            # Verify audit trail - LLM calls were recorded via AuditedLLMClient.
            # execute_transform scopes ctx.state_id for the duration of the
            # operation and restores it afterwards (plugin_context_scope), so
            # resolve the real state from the audit trail via the token.
            from elspeth.contracts import CallStatus, CallType

            states = factory.query.get_node_states_for_token(token.token_id)
            assert len(states) == 1, f"Expected one node state for token, got {len(states)}"
            calls = factory.query.get_calls(states[0].state_id)
            llm_calls = [c for c in calls if c.call_type == CallType.LLM]
            assert len(llm_calls) == 10, f"Expected 10 LLM calls recorded, got {len(llm_calls)}"
            assert all(c.status == CallStatus.SUCCESS for c in llm_calls)

    def test_multiple_rows_through_multi_query(
        self,
        factory: RecorderFactory,
        executor: TransformExecutor,
        run_id: str,
        node_id: str,
    ) -> None:
        """Verify multiple rows process without deadlock through multi-query transform."""
        # Simplified config: 2 named queries = 2 LLM calls per row
        config: dict[str, Any] = {
            "provider": "azure",
            "deployment_name": "gpt-4o",
            "endpoint": "https://test.openai.azure.com",
            "api_key": "test-key",
            "system_prompt": "Respond in JSON",
            "prompt_template": "Assess: {{ row.background }} against {{ row.criterion_name }}",
            "queries": {
                "case_quality": {
                    "input_fields": {
                        "background": "background",
                        "criterion_name": "quality_criterion_name",
                    },
                    "output_fields": [{"suffix": "score", "type": "integer"}],
                },
                "case_safety": {
                    "input_fields": {
                        "background": "background",
                        "criterion_name": "safety_criterion_name",
                    },
                    "output_fields": [{"suffix": "score", "type": "integer"}],
                },
            },
            "schema": {"mode": "observed"},
            "required_input_fields": [],  # Explicit opt-out for this test
            "pool_size": 5,
        }

        # 2 queries per row, cycle for multiple rows
        responses = [
            {"score": 80},
            {"score": 90},
        ]

        with (
            mock_azure_openai_multi_query(responses) as mock_client,
            # closing() guarantees worker-thread shutdown even on assertion
            # failure; without it a failed run hangs pytest at exit.
            closing(LLMTransform(config)) as transform,
        ):
            transform.node_id = node_id
            transform.on_error = "discard"

            ctx = make_context(
                run_id=run_id,
                landscape=factory.plugin_audit_writer(),
                coordination_token=leader_coordination_token(factory, run_id),
            )
            transform.on_start(ctx)

            # Process 3 rows
            rows = [
                {"background": "Row 1 data", "quality_criterion_name": "Quality check", "safety_criterion_name": "Safety check"},
                {"background": "Row 2 data", "quality_criterion_name": "Quality check", "safety_criterion_name": "Safety check"},
                {"background": "Row 3 data", "quality_criterion_name": "Quality check", "safety_criterion_name": "Safety check"},
            ]
            results: list[TransformResult] = []

            for i, row_data in enumerate(rows):
                token = create_token_in_factory(
                    factory,
                    run_id,
                    node_id,
                    row_id=f"row-{i}",
                    token_id=f"token-{i}",
                    row_data=row_data,
                    row_index=i,
                )

                result, _, _error_sink = executor.execute_transform(
                    transform=transform,
                    token=token,
                    ctx=_claim_context(factory, run_id, node_id, token, ingest_sequence=i),
                    attempt=FIRST_NODE_ATTEMPT,
                )
                results.append(result)

            # All 3 should succeed (this would hang with the old bug)
            assert all(r.status == "success" for r in results)

            # Each row makes 2 LLM calls (2 queries), so 6 total
            assert mock_client.chat.completions.create.call_count == 6

            # Verify each row has the expected output fields
            for result in results:
                assert result.row is not None
                assert "case_quality_score" in result.row
                assert "case_safety_score" in result.row

            # Verify audit trail - every row's node state recorded its 2 LLM
            # calls. ctx.state_id is scoped per operation and restored after
            # execute_transform (plugin_context_scope), so resolve each row's
            # state from the audit trail via its token.
            from elspeth.contracts import CallStatus, CallType

            for i in range(len(rows)):
                states = factory.query.get_node_states_for_token(f"token-{i}")
                assert len(states) == 1, f"Expected one node state for token-{i}, got {len(states)}"
                calls = factory.query.get_calls(states[0].state_id)
                llm_calls = [c for c in calls if c.call_type == CallType.LLM]
                assert len(llm_calls) == 2, f"Expected 2 LLM calls for row {i}, got {len(llm_calls)}"
                assert all(c.status == CallStatus.SUCCESS for c in llm_calls)

            transform.close()
