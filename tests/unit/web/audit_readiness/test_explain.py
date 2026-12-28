"""Tests for the Explain narrative builder."""

from __future__ import annotations

import pytest

from elspeth.web.audit_readiness.explain import RETENTION_NARRATIVE_LINE, build_narrative
from elspeth.web.composer.state import (
    CompositionState,
    PipelineMetadata,
    SourceSpec,
)

# Import shared factories (co-located in test_service.py or extracted to
# tests/unit/web/audit_readiness/conftest.py if this module grows).
# These factories cover ALL required NodeSpec/OutputSpec kwargs (review B1, B2).
from tests.unit.web.audit_readiness.test_service import _policy_readiness_snapshot, make_node_spec, make_output_spec


def _state(*, source_plugin="csv", transforms=(), sinks=(("out", "csv"),)):
    src = (
        SourceSpec(
            plugin=source_plugin,
            on_success="src_out",
            options={},
            on_validation_failure="quarantine",
        )
        if source_plugin is not None
        else None
    )
    nodes = tuple(
        make_node_spec(
            nid,
            plg,
            input="src_out" if i == 0 else f"t{i - 1}_out",
            on_success=f"t{i}_out",
        )
        for i, (nid, plg) in enumerate(transforms)
    )
    outputs = tuple(make_output_spec(n, p) for n, p in sinks)
    return CompositionState(
        source=src,
        nodes=nodes,
        edges=(),
        outputs=outputs,
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )


def test_opens_with_recorded_promise():
    text = build_narrative(_state())
    assert text.startswith("When you run this pipeline, ELSPETH will record:")


def test_names_source_plugin():
    text = build_narrative(_state(source_plugin="csv"))
    assert "csv" in text.lower()


def test_walks_transforms_in_order():
    text = build_narrative(
        _state(transforms=(("t1", "passthrough"), ("t2", "llm"))),
    )
    assert text.index("t1") < text.index("t2")


def test_calls_out_llm_recording_details():
    text = build_narrative(_state(transforms=(("judge", "llm"),)))
    assert "prompt" in text.lower()
    assert "response" in text.lower() or "model" in text.lower()


def test_calls_out_source_native_llm_recording_details_without_values():
    state = _state(source_plugin="llm", transforms=())
    source = state.sources["source"]
    state = CompositionState(
        sources={
            "source": SourceSpec(
                plugin=source.plugin,
                on_success=source.on_success,
                options={
                    "prompt_template": "PROMPT_CANARY_DO_NOT_RENDER",
                    "profile": "PROFILE_CANARY_DO_NOT_RENDER",
                    "model": "MODEL_CANARY_DO_NOT_RENDER",
                    "api_key": "SECRET_CANARY_DO_NOT_RENDER",
                },
                on_validation_failure=source.on_validation_failure,
            )
        },
        nodes=state.nodes,
        edges=state.edges,
        outputs=state.outputs,
        metadata=state.metadata,
        version=state.version,
    )

    text = build_narrative(state)

    assert "one authored prompt" in text
    assert "one generated row" in text
    assert "served model" in text
    assert "provider-reported usage" in text
    assert "timestamp" in text
    assert "source_load operation" in text
    assert "prompt and response evidence" in text
    assert "for each row" not in text
    assert "LLM transform" not in text
    for canary in ("PROMPT_CANARY", "PROFILE_CANARY", "MODEL_CANARY", "SECRET_CANARY"):
        assert canary not in text


def test_includes_each_sink():
    text = build_narrative(
        _state(sinks=(("primary", "csv"), ("backup", "json"))),
    )
    assert "primary" in text and "backup" in text


def test_retention_line_describes_unavailable_cleanup_and_replay_impact():
    for state in (_state(), _state(transforms=(("t", "web_scrape"),)), _state(source_plugin="llm")):
        retention_lines = [line for line in build_narrative(state).splitlines() if line.startswith("Retention:")]
        assert retention_lines == [RETENTION_NARRATIVE_LINE]
        assert "Payload cleanup is unavailable" in retention_lines[0]
        assert "purge" not in retention_lines[0]
        assert "row-level hashes" in retention_lines[0]
        assert "replay" in retention_lines[0]
    assert not any(character.isdigit() for character in RETENTION_NARRATIVE_LINE)


def test_no_narrative_line_cites_the_payload_retention_policy():
    """A composition cannot establish a deployment's purge schedule."""
    state = _state(source_plugin="llm", transforms=(("scrape", "web_scrape"),))
    text = build_narrative(state)
    assert "retention policy" not in text
    assert "days by default" not in text


def test_includes_sanitized_plugin_policy_readiness_rows():
    readiness = _policy_readiness_snapshot(tutorial_profile=None)

    text = build_narrative(
        _state(),
        plugin_policy_readiness=readiness,
    )

    assert "Web plugin policy readiness:" in text
    assert "Tutorial LLM profile: error" in text


def test_is_deterministic():
    s = _state(transforms=(("t", "passthrough"),))
    assert build_narrative(s) == build_narrative(s)


def test_no_source_explains_incomplete():
    text = build_narrative(_state(source_plugin=None))
    assert "no source" in text.lower() or "incomplete" in text.lower()


def test_closes_with_evidence_promise():
    text = build_narrative(_state())
    assert "evidence" in text.lower() or "answer" in text.lower()
    assert text.endswith("A missing payload file leaves its recorded hash available.")


def test_calls_out_dataverse_sink_as_boundary():
    """Pins that ``explain.py`` emits a boundary narrative when the plugin
    name is ``'dataverse'``. The production code dispatches by plugin name
    (``if plugin == "dataverse":`` in ``audit_readiness/explain.py``)
    because the narrative text is plugin-specific — each external-boundary
    sink has tailored prose naming the receiving system (Dataverse
    instance, Azure Blob container, etc.).

    Boundary classification at the panel level (``_build_plugin_trust_row``
    in ``audit_readiness/service.py``) is verified by
    ``tests/unit/web/audit_readiness/test_boundary_predicate_parity.py``;
    the (kind, determinism) predicate there independently confirms that
    every Sink is a boundary plugin.
    """
    text = build_narrative(_state(sinks=(("primary", "dataverse"),)))
    assert "Dataverse" in text
    assert "external boundary" in text.lower()
    assert "Dataverse instance" in text


def test_transform_node_with_none_plugin_raises_runtime_error():
    state = _state(transforms=(("bad_transform", None),))

    with pytest.raises(RuntimeError, match=r"bad_transform.*plugin=None"):
        build_narrative(state)


# ---------------------------------------------------------------------------
# Node-kind widening of the Explain narrative (elspeth-1c8a4b6199).
#
# ``build_narrative`` enumerated ``node_type == "transform"`` alone, so a
# collector or aggregation node contributed NO line at all — the operator
# read a complete-looking account of what the run records with a whole
# plugin-hosting node missing from it. The AGGREGATION half of that was
# LIVE, not latent: an aggregation node hosting ``web_scrape`` validates
# with zero composer errors today, so the narrative really did omit a real
# authorable node's external-boundary line. See the header comment in
# ``test_service.py``'s widening block for the per-kind reachability split.
# ---------------------------------------------------------------------------


def _node_kind_state(node_type):
    return CompositionState(
        source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
        nodes=(make_node_spec("n1", "web_scrape", input="src_out", on_success="n1_out", node_type=node_type),),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )


@pytest.mark.parametrize("node_type", ["collector", "aggregation"])
def test_narrative_describes_plugin_hosting_node_kinds(node_type):
    text = build_narrative(_node_kind_state(node_type))

    assert "n1" in text
    assert "web scrape" in text  # the plugin-specific boundary prose, not the fallback


@pytest.mark.parametrize("node_type", ["collector", "aggregation"])
def test_generic_narrative_line_is_node_kind_aware(node_type):
    """A plugin with no tailored arm falls through to the generic line. The
    transform wording ("per-row outcome") describes a node that processes
    one row at a time and is wrong for a node consuming a batch or a
    collected group, so the fallback carries a per-kind arm.
    """
    state = CompositionState(
        source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
        nodes=(make_node_spec("n1", "batch_stats", input="src_out", on_success="n1_out", node_type=node_type),),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )

    line = next(ln for ln in build_narrative(state).splitlines() if ln.startswith("- n1 "))

    assert line.startswith(f"- n1 (batch_stats {node_type}) — ")
    assert "per-row outcome" not in line


def test_transform_narrative_line_is_unchanged_by_the_widening():
    """The transform arm is the control: the widening must not move a single
    byte of the prose an operator already reads today.
    """
    state = CompositionState(
        source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
        nodes=(make_node_spec("n1", "batch_stats", input="src_out", on_success="n1_out", node_type="transform"),),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )

    text = build_narrative(state)

    assert "- n1 (batch_stats transform) — input row hash, output row hash, and per-row outcome recorded." in text


@pytest.mark.parametrize("node_type", ["collector", "aggregation"])
def test_plugin_hosting_node_with_none_plugin_raises_runtime_error(node_type):
    """The Tier-1 guard follows the widening. Skipping ``plugin is None``
    nodes wholesale would have widened the loop while silently discarding
    this detection for every kind it widened to.
    """
    state = CompositionState(
        source=SourceSpec(plugin="csv", on_success="src_out", options={}, on_validation_failure="quarantine"),
        nodes=(make_node_spec("bad_node", None, input="src_out", on_success="n1_out", node_type=node_type),),
        edges=(),
        outputs=(make_output_spec("out", "csv"),),
        metadata=PipelineMetadata(name="t", description=""),
        version=1,
    )

    with pytest.raises(RuntimeError, match=rf"{node_type} node 'bad_node' has plugin=None"):
        build_narrative(state)
