"""Route-only cost collection cannot alter or leak validation verdicts."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import litellm
import pytest
from structlog.testing import capture_logs

from elspeth.contracts.known_cost_pricing import KnownCostCounter
from elspeth.contracts.plugin_cost import (
    CostBasis,
    CostCertainty,
    CostNote,
    CostPricedField,
    CostPriceSource,
    CostUnpricedReason,
)
from elspeth.core.dag.models import GraphValidationError
from elspeth.core.known_cost_tokenizer import load_bundled_encoding
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.transforms.llm import transform as llm_module
from elspeth.plugins.transforms.llm.transform import LLMTransform
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution import validation as validation_module
from elspeth.web.execution.schemas import (
    KnownCostNode,
    KnownCostNodeState,
    KnownCostsReport,
    KnownCostsUnavailableReason,
    SessionValidationResponse,
    ValidationReadiness,
    ValidationResult,
)
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from tests.unit.web.execution import test_preflight_yaml_round_trip as fixtures
from tests.unit.web.execution.test_compiled_id_stability import _AllSecretsInventory, _llm_profile_policy_context

_BEDROCK_CLAUDE = {"provider": "bedrock", "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0", "region_name": "us-east-1"}
# An unmapped Bedrock alias priced through an operator pricing identity that
# LiteLLM resolves to an OpenAI model. The tokenizer follows the routed model,
# so it is counted with the cl100k_base stand-in.
_BEDROCK_PRICED_AS_OPENAI = {
    "provider": "bedrock",
    "model": "bedrock/au.primary-profile",
    "pricing_model": "azure/gpt-4o",
    "region_name": "us-east-1",
}


def _policy_with_passthrough(llm_profile: dict[str, object]) -> tuple[OperatorProfileRegistry, PluginAvailabilitySnapshot]:
    """The shared policy fixture's settings, with a non-LLM transform admitted too."""
    settings = WebSettings.model_validate(
        {
            "composer_max_composition_turns": 4,
            "composer_context_max_prompt_tokens": 200_000,
            "composer_max_discovery_turns": 4,
            "composer_timeout_seconds": 60,
            "composer_rate_limit_per_minute": 20,
            "shareable_link_signing_key": b"0123456789abcdef0123456789abcdef",
            "plugin_allowlist": ["source:text", "transform:llm", "transform:passthrough", "sink:json"],
            "llm_profiles": {"llm-default": llm_profile},
            "default_llm_profile": "llm-default",
        }
    )
    runtime_config = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=get_shared_plugin_manager(), settings=runtime_config)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime_config)
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=create_catalog_service(),
        profiles=profiles,
        principal_scope="web:alice",
        secret_inventory=_AllSecretsInventory(),
        generation_key=b"known-costs-generation",
    )
    return profiles, snapshot


def _with_passthrough_after_llm(state: CompositionState) -> CompositionState:
    """Insert a non-LLM transform between the LLM node and the output."""
    llm_node = next(node for node in state.nodes if node.id == "n00")
    rewired = state.with_node(dataclasses.replace(llm_node, on_success="c001"))
    return rewired.with_node(
        NodeSpec(
            id="p00",
            node_type="transform",
            plugin="passthrough",
            input="c001",
            on_success="results",
            on_error="discard",
            options={"schema": {"mode": "observed"}},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
    )


def _run_graph(
    tmp_path: Path,
    *,
    with_costs: bool,
    llm_profile: dict[str, object] = _BEDROCK_CLAUDE,
    llm_nodes: int = 1,
    passthrough: bool = False,
) -> Any:
    graph = fixtures._graph(
        tmp_path,
        llm_nodes=llm_nodes,
        queries=2,
        file_prompts=0,
        prompt=lambda _node, _query: "Always {{ row.text }}",
    )
    state = _with_passthrough_after_llm(graph.state) if passthrough else graph.state
    profiles, snapshot = (_policy_with_passthrough if passthrough else _llm_profile_policy_context)(llm_profile=llm_profile)
    validate = validation_module.validate_pipeline_with_known_costs if with_costs else validation_module.validate_pipeline
    return validate(
        state,
        SimpleNamespace(data_dir=tmp_path),
        yaml_generator,
        plugin_snapshot=snapshot,
        profile_registry=profiles,
        catalog=create_catalog_service(),
        session_id=str(fixtures._SESSION_ID),
    )


def test_route_only_entry_collects_after_instantiation(tmp_path: Path) -> None:
    result, report = _run_graph(tmp_path, with_costs=True)
    assert isinstance(result, ValidationResult)
    assert report.status == "computed"
    assert report.reason is None
    assert set(report.nodes) == {"n00"}
    assert report.nodes["n00"].state is KnownCostNodeState.KNOWN
    cost = report.nodes["n00"].cost
    assert cost is not None
    assert cost.certainty is CostCertainty.PLUS_ROW_DATA
    assert cost.basis is CostBasis.STATIC_TEXT_PROXY_ENCODING
    assert cost.price_source is CostPriceSource.PRICE_CATALOGUE
    assert len(cost.calls) == 2
    assert cost.per_row_quantity == sum(call.quantity for call in cost.calls)
    # LiteLLM's own Bedrock resolution reaches the bare catalogue key.
    rate = litellm.model_cost["anthropic.claude-3-haiku-20240307-v1:0"]["input_cost_per_token"]
    assert cost.priced is True
    assert cost.per_row_cost_usd == pytest.approx(cost.per_row_quantity * rate)
    assert all(call.cost_usd == pytest.approx(call.quantity * rate) for call in cost.calls)
    assert "known_costs" not in result.model_dump()
    route_response = SessionValidationResponse.model_validate({**result.model_dump(), "known_costs": report})
    assert route_response.model_dump()["known_costs"]["nodes"]["n00"]["cost"]["priced"] is True


_SECRET_SENTINEL = "cost-fault-secret-sentinel"


def _raise_runtime_error(*_args: object, **_kwargs: object) -> object:
    raise RuntimeError(_SECRET_SENTINEL)


_PRICE_UNAVAILABLE_NODE = KnownCostsReport(status="computed", reason=None, nodes={"n00": KnownCostNode.price_unavailable()})


# A failure in LiteLLM's pricing of a listed model (the price catalogue, the
# one outside input) is that node's price-unavailable state, and the
# verdict's bytes do not move.
@pytest.mark.parametrize(
    ("target", "attribute"),
    [
        pytest.param(litellm, "get_model_info", id="get-model-info"),
        pytest.param(litellm, "cost_per_token", id="cost-per-token"),
    ],
)
def test_a_catalogue_pricing_fault_is_price_unavailable_and_leaves_validation_bytes_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: object, attribute: str
) -> None:
    baseline = _run_graph(tmp_path, with_costs=False)
    monkeypatch.setattr(target, attribute, _raise_runtime_error)
    result, report = _run_graph(tmp_path, with_costs=True)
    assert report == _PRICE_UNAVAILABLE_NODE
    assert result.model_dump_json() == baseline.model_dump_json()


_HAIKU_KEY = "anthropic.claude-3-haiku-20240307-v1:0"


# A listed catalogue entry LiteLLM's provider match cannot read is the
# catalogue's fault, not ours: the node is price-unavailable and validate
# still answers with identical verdict bytes.
@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param(lambda entry: "not an entry", id="entry-not-a-mapping"),
        pytest.param(lambda entry: {**entry, "litellm_provider": 7}, id="provider-not-text"),
    ],
)
def test_a_malformed_listed_catalogue_entry_is_price_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, malformed: Callable[[dict[str, Any]], object]
) -> None:
    baseline = _run_graph(tmp_path, with_costs=False)
    monkeypatch.setitem(litellm.model_cost, _HAIKU_KEY, malformed(litellm.model_cost[_HAIKU_KEY]))
    result, report = _run_graph(tmp_path, with_costs=True)
    assert report == _PRICE_UNAVAILABLE_NODE
    assert result.model_dump_json() == baseline.model_dump_json()


# A fault in the plugin's own cost code is an ELSPETH bug: it propagates out
# of validate instead of becoming a display state.
@pytest.mark.parametrize(
    ("target", "attribute"),
    [
        pytest.param(LLMTransform, "known_row_cost", id="plugin"),
        pytest.param(llm_module, "known_cost_counter", id="encoding"),
    ],
)
def test_a_fault_in_the_plugins_own_cost_code_propagates_out_of_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: object, attribute: str
) -> None:
    monkeypatch.setattr(target, attribute, _raise_runtime_error)
    with pytest.raises(RuntimeError, match=_SECRET_SENTINEL):
        _run_graph(tmp_path, with_costs=True)


def test_a_known_row_cost_of_the_wrong_type_makes_validate_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A return that is neither owned declaration is a plugin contract break, not a display state."""
    monkeypatch.setattr(LLMTransform, "known_row_cost", lambda _plugin: {"per_row_quantity": 1})
    with pytest.raises(TypeError, match=r"LLMTransform\.known_row_cost\(\) returned dict"):
        _run_graph(tmp_path, with_costs=True)


def test_one_node_whose_pricing_fails_is_price_unavailable_and_the_others_keep_their_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pricing failure is that node's own state; it never hides another node's figure."""
    real_get_model_info = litellm.get_model_info
    calls: list[object] = []

    def fail_first(*args: Any, **kwargs: Any) -> Any:
        # LiteLLM's own lookup fails for the first node's first call only.
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError(_SECRET_SENTINEL)
        return real_get_model_info(*args, **kwargs)

    monkeypatch.setattr(litellm, "get_model_info", fail_first)
    with capture_logs() as logs:
        _, report = _run_graph(tmp_path, with_costs=True, llm_nodes=2)
    assert report.status == "computed"
    assert report.reason is None
    assert report.nodes["n00"] == KnownCostNode.price_unavailable()
    assert report.nodes["n01"].state is KnownCostNodeState.KNOWN
    other = report.nodes["n01"].cost
    assert other is not None
    assert other.priced is True
    rate = litellm.model_cost["anthropic.claude-3-haiku-20240307-v1:0"]["input_cost_per_token"]
    assert other.per_row_cost_usd == pytest.approx(other.per_row_quantity * rate)
    failures = [entry for entry in logs if entry["event"].startswith("known_cost")]
    assert failures == [
        {"event": "known_cost_pricing_failed", "node_id": "n00", "exc_class": "KnownInputPricingError", "log_level": "warning"}
    ]
    assert _SECRET_SENTINEL not in repr(logs)
    served = json.loads(report.model_dump_json())
    assert served["nodes"]["n00"] == {"state": "price_unavailable", "cost": None}


def test_a_non_llm_transform_gets_the_explicit_no_cost_data_marker(tmp_path: Path) -> None:
    """Every transform node has an entry; the passthrough's is the typed marker, not an absence."""
    result, report = _run_graph(tmp_path, with_costs=True, passthrough=True)
    assert report.status == "computed"
    assert set(report.nodes) == {"n00", "p00"}
    assert report.nodes["p00"] == KnownCostNode.no_cost_data()
    assert report.nodes["n00"].state is KnownCostNodeState.KNOWN
    served = json.loads(SessionValidationResponse.model_validate({**result.model_dump(), "known_costs": report}).model_dump_json())
    assert served["known_costs"]["nodes"]["p00"] == {"state": "no_cost_data", "cost": None}


def test_a_node_entry_carries_a_cost_exactly_when_known() -> None:
    with pytest.raises(ValueError, match="exactly when its state is known"):
        KnownCostNode(state=KnownCostNodeState.NO_COST_DATA, cost=LLMTransform(_OPENROUTER_GPT_4O).known_row_cost())
    with pytest.raises(ValueError, match="exactly when its state is known"):
        KnownCostNode(state=KnownCostNodeState.KNOWN, cost=None)


def _wire_strings(value: object) -> Iterator[str]:
    """Every key and every scalar value of a JSON payload, as text."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _wire_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _wire_strings(item)
    else:
        yield str(value)


def _leaks(payload: object, forbidden: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(text, word) for text in _wire_strings(payload) for word in forbidden if word.lower() in text.lower()]


def test_wire_walker_finds_identities_in_keys_and_values() -> None:
    """Positive control for the walker the wire-shape test relies on."""
    payload = {"nodes": {"n00": {"calls": [{"name": "x", "extra": ["deep", {"o200k_base": 1}]}], "model": "Bedrock/AU.primary"}}}
    assert _leaks(payload, ("o200k", "bedrock/")) == [("o200k_base", "o200k"), ("Bedrock/AU.primary", "bedrock/")]
    assert _leaks({"nodes": {"n00": {"calls": [{"name": "x"}]}}}, ("o200k", "bedrock/")) == []


@pytest.mark.parametrize(
    ("llm_profile", "encoding", "identity_strings"),
    [
        pytest.param(
            _BEDROCK_CLAUDE,
            "cl100k_base",
            ("bedrock/anthropic.claude-3-haiku-20240307-v1:0", "anthropic.claude-3-haiku-20240307-v1:0", "claude", "anthropic"),
            id="bedrock-claude",
        ),
        pytest.param(
            _BEDROCK_PRICED_AS_OPENAI,
            "cl100k_base",
            ("bedrock/au.primary-profile", "au.primary-profile", "azure/gpt-4o", "gpt-4o", "azure"),
            id="bedrock-priced-as-openai",
        ),
    ],
)
def test_known_costs_wire_carries_no_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    llm_profile: dict[str, object],
    encoding: str,
    identity_strings: tuple[str, ...],
) -> None:
    """No key or value of the served cost payload names a model, identity, route or encoding."""
    load_bundled_encoding.cache_clear()
    used: list[str] = []
    real_counter: Callable[[str | None], KnownCostCounter] = llm_module.known_cost_counter
    # Counted differently by the two bundled encodings, so a count names the encoding that made it.
    probe = "Größenordnung über Straßen"
    encoding_by_count = {len(load_bundled_encoding(name).encode_ordinary(probe)): name for name in ("cl100k_base", "o200k_base")}
    assert len(encoding_by_count) == 2

    def recording(tokenizer_model: str | None) -> KnownCostCounter:
        chosen = real_counter(tokenizer_model)
        used.append(encoding_by_count[chosen.count(probe)])
        return chosen

    monkeypatch.setattr(llm_module, "known_cost_counter", recording)
    result, report = _run_graph(tmp_path, with_costs=True, llm_profile=llm_profile)
    assert used == [encoding]
    assert report.status == "computed"
    cost = report.nodes["n00"].cost
    assert cost is not None
    assert cost.priced is True
    served = json.loads(SessionValidationResponse.model_validate({**result.model_dump(), "known_costs": report}).model_dump_json())
    known_costs = served["known_costs"]
    assert _leaks(known_costs, (*identity_strings, *_ALWAYS_FORBIDDEN)) == []
    # The new typed fields travel as their enum values, nothing more.
    served_cost = known_costs["nodes"]["n00"]["cost"]
    assert (served_cost["basis"], served_cost["price_source"]) == (cost.basis.value, cost.price_source.value)
    # Call names are the authored query names, never an identity.
    assert [call["name"] for call in served_cost["calls"]] == ["s00q00", "s00q01"]
    load_bundled_encoding.cache_clear()


@pytest.mark.parametrize(
    ("llm_profile", "priced_field"),
    [
        pytest.param(_BEDROCK_CLAUDE, CostPricedField.MODEL_SETTING, id="model-setting"),
        pytest.param(_BEDROCK_PRICED_AS_OPENAI, CostPricedField.PRICING_MODEL_OVERRIDE, id="pricing-model-override"),
    ],
)
def test_served_priced_field_is_only_ever_a_typed_value(
    tmp_path: Path,
    llm_profile: dict[str, object],
    priced_field: CostPricedField,
    fresh_encodings: None,
) -> None:
    """The priced field names which configured field was priced, as an enum value; never the field's value."""
    result, report = _run_graph(tmp_path, with_costs=True, llm_profile=llm_profile)
    assert report.status == "computed"
    served = json.loads(SessionValidationResponse.model_validate({**result.model_dump(), "known_costs": report}).model_dump_json())
    served_cost = served["known_costs"]["nodes"]["n00"]["cost"]
    assert served_cost["priced_field"] == priced_field.value
    assert served_cost["priced_field"] in {field.value for field in CostPricedField}


_ALWAYS_FORBIDDEN = ("bedrock", "openrouter/", "cl100k", "o200k", "tiktoken", "claude", "anthropic", "gpt", "openai", "azure", "litellm")
_OPENROUTER_GPT_4O = {
    "provider": "openrouter",
    "api_key": "test-key",
    "model": "openai/gpt-4o",
    "prompt_template": "Classify {{ row.text }}",
    "schema": {"mode": "observed"},
    "required_input_fields": ["text"],
}


def test_o200k_route_cost_wire_carries_no_identity(fresh_encodings: None) -> None:
    """An own-encoding (o200k) route's served entry names no model, route or encoding either."""
    cost = LLMTransform(_OPENROUTER_GPT_4O).known_row_cost()
    assert cost.basis is CostBasis.STATIC_TEXT_MODEL_ENCODING
    assert cost.priced is True
    report = KnownCostsReport(status="computed", reason=None, nodes={"n00": KnownCostNode.known(cost)})
    served = json.loads(report.model_dump_json())
    assert _leaks(served, _ALWAYS_FORBIDDEN) == []


@pytest.mark.parametrize(
    "enum_type",
    [
        CostCertainty,
        CostBasis,
        CostPriceSource,
        CostPricedField,
        CostUnpricedReason,
        CostNote,
        KnownCostNodeState,
        KnownCostsUnavailableReason,
    ],
)
def test_no_typed_wire_value_names_an_identity(enum_type: type[Any]) -> None:
    """Every value the typed fields can take is checked, not only the ones a fixture happens to reach."""
    values = [member.value for member in enum_type]
    assert values
    assert _leaks(values, _ALWAYS_FORBIDDEN) == []


@pytest.fixture
def fresh_encodings() -> Iterator[None]:
    load_bundled_encoding.cache_clear()
    yield
    load_bundled_encoding.cache_clear()


def test_later_graph_failure_retains_already_collected_costs(tmp_path: Path) -> None:
    with patch.object(validation_module, "build_runtime_graph", side_effect=GraphValidationError("forced graph failure")):
        result, report = _run_graph(tmp_path, with_costs=True)
    assert result.is_valid is False
    assert report.status == "computed"
    assert "n00" in report.nodes


def test_base_validation_result_cannot_hold_costs() -> None:
    assert "known_costs" not in ValidationResult.model_fields
    result = ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
    )
    assert "known_costs" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_route_cost_method_bypasses_shared_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.web.composer.state import CompositionState, PipelineMetadata
    from elspeth.web.execution.service import ExecutionServiceImpl

    state = CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)
    base = ValidationResult(
        is_valid=False,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(authoring_valid=False, execution_ready=False, completion_ready=False, blockers=[]),
    )
    report = KnownCostsReport.unavailable(KnownCostsUnavailableReason.BEFORE_PLUGIN_INSTANTIATION)
    service = object.__new__(ExecutionServiceImpl)
    monkeypatch.setattr(ExecutionServiceImpl, "_plugin_snapshot_for_user", lambda *_args, **_kwargs: object())

    def preflight(_self: object, _state: object, **kwargs: Any) -> ValidationResult:
        kwargs["known_costs_sink"].append(report)
        return base

    monkeypatch.setattr(ExecutionServiceImpl, "_authoritative_state_preflight_sync", preflight)
    result, costs = await service.validate_state_with_known_costs(
        state,
        session_operation_context=object(),  # the stub does not consume it
    )
    assert result == base
    assert costs == report
