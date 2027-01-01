"""What a Web run hands to the engine is the pipeline as declared, in content and in order.

The command line reads the text of ``generate_yaml``. Each way between a saved
Web pipeline and the engine must give that same document: resolved paths, file
text substituted in, and the run document that is stored at the start and read
back when a server takes the run over.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import declared_json
from elspeth.core.config import load_bounded_pipeline_yaml
from elspeth.core.security.secret_audit import SecretAccessRecorder
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.yaml_generator import generate_yaml
from elspeth.web.execution._rendered_pipeline_yaml import RenderedPipelineYaml
from elspeth.web.execution.envelope import (
    EnvelopeRecoveryReason,
    ExecutionEnvelopeRefused,
    build_run_execution_input,
    capture_execution_envelope,
    restore_execution_envelope,
    validate_run_execution_input,
)
from elspeth.web.execution.preflight import resolve_runtime_yaml_paths
from elspeth.web.execution.protocol import FrozenRunSettings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY

_NAMES = st.text(alphabet="abcxyz", min_size=1, max_size=5)
_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers(-99, 99) | _NAMES,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(_NAMES, inner, max_size=4),
    max_leaves=12,
)
_MAPPINGS = st.dictionaries(_NAMES, _VALUES, max_size=5)
_ORDERED_NAMES = st.lists(_NAMES, min_size=2, max_size=5, unique=True)
_SNAPSHOT = PluginAvailabilitySnapshot.create(
    policy_hash="b" * 64,
    principal_scope="local:user",
    available=frozenset({PluginId("source", "csv")}),
    unavailable=(),
    selected=(),
    usable_profile_aliases=(),
    selected_profile_aliases=(),
    binding_generation_fingerprint="c" * 64,
)


@st.composite
def _pipelines(draw: st.DrawFn) -> CompositionState:
    """A saved pipeline with names and option keys in any order; it need not be runnable."""
    sources, branches, routes, outputs = (draw(_ORDERED_NAMES) for _ in range(4))

    def node(node_id: str, node_type: str, **fields: Any) -> dict[str, Any]:
        return {
            "id": node_id,
            "node_type": node_type,
            "plugin": None,
            "input": "rows",
            "on_success": None,
            "on_error": None,
            "options": {},
            **fields,
        }

    joined = {branch: f"{branch}_done" for branch in branches}
    return CompositionState.from_dict(
        {
            "sources": {
                name: {
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {"path": f"/data/{name}.csv", **draw(_MAPPINGS)},
                }
                for name in sources
            },
            "nodes": [
                node("rows", "queue"),
                node("pick", "gate", on_error="discard", condition="row['kind']", routes={route: f"to_{route}" for route in routes}),
                node("fork", "gate", on_error="discard", condition="True", routes={"true": "fork", "false": "out"}, fork_to=branches),
                node("work", "transform", plugin="value_transform", on_success="done", on_error="discard", options=draw(_MAPPINGS)),
                node("merge", "coalesce", on_success="out", branches=joined, policy="require_all", merge="union"),
                node("union", "row_union", on_success="out", branches=joined),
            ],
            "edges": [],
            "outputs": [
                {
                    "name": name,
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {"path": f"/data/{name}.json", **draw(_MAPPINGS)},
                }
                for name in outputs
            ],
            "metadata": {"name": "any", "description": ""},
            "version": 1,
        }
    )


def _in_order(document: object) -> str:
    """Content and order of every mapping, as one text."""
    return json.dumps(document, sort_keys=False)


def _after_a_takeover(document: dict[str, Any]) -> tuple[Any, Any]:
    """Store ``document`` as a started run does, and read both configurations as the next server does."""
    frozen = FrozenRunSettings(_SNAPSHOT, document, document, None)
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="local",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_launch"),
    )
    admitted = json.loads(envelope.to_json())
    # The column holds the parsed document, and the reader writes its text again: the digest must still hold.
    assert declared_json(admitted) == envelope.to_json()
    restored = restore_execution_envelope(
        declared_json(admitted),
        current_snapshot=_SNAPSHOT,
        user_id="user",
        auth_provider_type="local",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_worker"),
    ).settings
    return deep_thaw(restored.executable_config), deep_thaw(restored.audit_safe_config)


@given(_pipelines())
def test_every_way_to_the_engine_gives_the_document_the_command_line_reads(state: CompositionState) -> None:
    text = generate_yaml(state)
    by_command_line = load_bounded_pipeline_yaml(text)
    assert list(by_command_line["sources"]) == list(state.sources)

    web_text = resolve_runtime_yaml_paths(text, "/data", session_id=None)
    started = load_bounded_pipeline_yaml(web_text)
    assert _in_order(started) == _in_order(by_command_line)

    assert _in_order(RenderedPipelineYaml.of_resolved(started).load()) == _in_order(by_command_line)
    not_plain_data = {**started, "when": datetime.date(2020, 1, 1)}
    parsed_back: Any = RenderedPipelineYaml.of_resolved(not_plain_data).load()
    assert parsed_back.pop("when") == not_plain_data["when"]
    assert _in_order(parsed_back) == _in_order(by_command_line)

    for configuration in _after_a_takeover(started):
        assert _in_order(configuration) == _in_order(by_command_line)


@given(_pipelines())
def test_two_saves_of_one_pipeline_give_the_same_text(state: CompositionState) -> None:
    saved_again = CompositionState.from_dict(json.loads(json.dumps(state.to_dict())))
    text = generate_yaml(state)
    assert generate_yaml(saved_again) == text
    web_text = resolve_runtime_yaml_paths(text, "/data", session_id=None)
    assert resolve_runtime_yaml_paths(generate_yaml(saved_again), "/data", session_id=None) == web_text
    assert resolve_runtime_yaml_paths(web_text, "/data", session_id=None) == web_text


def test_a_stored_document_read_in_another_order_is_refused() -> None:
    """The run row's digest covers the order: a document whose order changed in the store is not run."""
    document = {"sources": {"zeta": {"options": {}}, "alpha": {"options": {}}}}
    frozen = FrozenRunSettings(_SNAPSHOT, document, document, None)
    envelope = capture_execution_envelope(
        frozen,
        user_id="user",
        auth_provider_type="local",
        resolver=None,
        implementation_fingerprint="d" * 64,
        deployment_generation="image-1",
        secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
        secret_recorder=SecretAccessRecorder.without_landscape("web_launch"),
    )
    admitted = build_run_execution_input(envelope, frozen, "d" * 64, "image-1", ())
    validate_run_execution_input(admitted)
    resorted = json.dumps(json.loads(admitted.envelope_json), sort_keys=True, separators=(",", ":"))
    with pytest.raises(ExecutionEnvelopeRefused) as refused:
        validate_run_execution_input(replace(admitted, envelope_json=resorted))
    assert refused.value.reason is EnvelopeRecoveryReason.INVALID_ENVELOPE
