"""Independent pins for the Composer storage and node vocabularies."""

from dataclasses import fields

import pytest

from elspeth.contracts.composer_state import (
    CompositionEdgePayload,
    CompositionJsonObject,
    CompositionNodePayload,
    CompositionObjectPayload,
    CompositionOutputPayload,
    CompositionSourcePayload,
    CompositionStatePayload,
    NodeType,
    StoredCompositionMetadataPayload,
)
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.literal_values import literal_values
from elspeth.core.config import QueueSettings
from elspeth.web.composer import state


def test_composition_root_admission_matches_storage_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    original = state._restore_object
    root_admissions: list[set[str] | None] = []

    def observe(value: object, field: str, *, allowed_fields: set[str] | None = None) -> CompositionObjectPayload:
        if field == "composition":
            root_admissions.append(allowed_fields)
        return original(value, field, allowed_fields=allowed_fields)

    authored = state.CompositionState(nodes=(), edges=(), outputs=(), metadata=state.PipelineMetadata(), version=1)
    monkeypatch.setattr(state, "_restore_object", observe)
    assert state.CompositionState.from_dict(authored.to_dict()) == authored

    required, optional = resolve_payload_schema_key_sets(CompositionStatePayload)
    assert root_admissions == [required | optional]


@pytest.mark.parametrize(
    ("spec", "payload"),
    [
        (state.PipelineMetadata, StoredCompositionMetadataPayload),
        (state.SourceSpec, CompositionSourcePayload),
        (state.NodeSpec, CompositionNodePayload),
        (state.EdgeSpec, CompositionEdgePayload),
        (state.OutputSpec, CompositionOutputPayload),
    ],
)
def test_spec_storage_payload_keys_match_dataclass_fields(spec: type, payload: type) -> None:
    required, optional = resolve_payload_schema_key_sets(payload)
    assert required | optional == {field.name for field in fields(spec)}


@pytest.mark.parametrize(
    "mapping",
    [
        pytest.param(state._NODE_TYPE_NAME_LABELS, id="name-labels"),
        pytest.param(state._RUNTIME_SECTION_BY_NODE_TYPE, id="runtime-sections"),
    ],
)
def test_node_map_domain_matches_composer_node_type(mapping: dict[str, str]) -> None:
    assert mapping.keys() == set(literal_values(NodeType))


@pytest.mark.parametrize(
    ("options", "expected_error"),
    [
        pytest.param(QueueSettings(description="Waiting rows").model_dump(), None, id="runtime-options"),
        pytest.param({"description": None}, None, id="nullable-description"),
        pytest.param({"description": 17}, "options.description must be a string", id="invalid-description"),
        pytest.param({"buffer": 17}, "contains unknown option(s): ['buffer']", id="unknown-option"),
    ],
)
def test_queue_configuration_recognizes_only_runtime_options(options: CompositionJsonObject, expected_error: str | None) -> None:
    node = state.NodeSpec("queue_a", "queue", None, "queue_a", None, None, options, None, None, None, None, None, None)
    error = state.queue_node_contract_error(node)
    if expected_error is None:
        assert error is None
    else:
        assert error is not None and expected_error in error
