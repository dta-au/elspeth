"""Every graph writer must produce a reloadable draft or face terminal repair."""

from copy import deepcopy
from dataclasses import replace

import pytest

from elspeth.contracts.composer_messages import ComposerMessage, UserMessage
from elspeth.web.composer.audit import BufferingRecorder
from elspeth.web.composer.composition_completion import _attempt_checkpoint_repair
from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.composer.protocol import ComposerConvergenceError
from elspeth.web.composer.state import CompositionState, EdgeSpec, OutputSpec, SourceSpec
from elspeth.web.composer.tools import _BLOB_MUTATION_TOOLS, _MUTATION_TOOLS, _SECRET_MUTATION_TOOLS
from tests.unit.web.composer.test_blob_inline_tools import _inline_ref_state
from tests.unit.web.composer.test_graph_recovery import _draft_node, _empty_state
from tests.unit.web.composer.test_tool_path_parity import FIXTURES, _execute
from tests.unit.web.composer.tool_parity import ParitySurface, ToolParityFixture, blobs

_WRITERS = tuple(f for f in FIXTURES if f.paths[ParitySurface.DIRECT].valid.state_advanced or f.tool_name == "wire_blob_inline_ref")


def test_mutation_examples_cover_all_graph_writers() -> None:
    mutations = set(_MUTATION_TOOLS) | set(_BLOB_MUTATION_TOOLS) | set(_SECRET_MUTATION_TOOLS)
    external_only = {"create_blob", "update_blob", "delete_blob", "report_composer_bug"}
    assert mutations - external_only == {fixture.tool_name for fixture in _WRITERS}


@pytest.mark.parametrize("fixture", _WRITERS, ids=lambda fixture: fixture.tool_name)
def test_successful_graph_edit_round_trips(fixture: ToolParityFixture, request: pytest.FixtureRequest) -> None:
    before, context = fixture.context_factory(request)
    arguments = deepcopy(fixture.valid_arguments)
    if fixture.tool_name == "wire_blob_inline_ref":
        # The argument parity specimen deliberately names a missing file.
        before = _inline_ref_state()
        arguments = {"field_path": "node:classify.options.prompt_template", "blob_id": blobs._BLOB_ID}
    result = _execute(fixture.tool_name, arguments, ParitySurface.DIRECT, before, context)
    assert result.success, result.validation.errors
    assert "draft_changes" in result.to_dict()
    after = result.updated_state
    assert after.version > before.version
    assert qualify_editable_checkpoint(after).eligible
    assert CompositionState.from_dict(after.to_dict()) == after


_NODE = _draft_node()
_OUTPUT = OutputSpec("sink", "csv", {}, "discard")
_EDGE = EdgeSpec("edge", "source", "sink", "on_success", None)
_DRAFT = replace(_empty_state(), version=2, nodes=(_NODE,), outputs=(_OUTPUT,), edges=(_EDGE,))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "candidate"),
    [
        ("duplicate_node_id", replace(_DRAFT, nodes=(_NODE, _NODE))),
        ("duplicate_output_name", replace(_DRAFT, outputs=(_OUTPUT, _OUTPUT))),
        ("duplicate_edge_id", replace(_DRAFT, edges=(_EDGE, _EDGE))),
        ("graph_namespace_collision", replace(_DRAFT, nodes=(_draft_node(id="sink"),))),
        ("source_name_invalid", replace(_DRAFT, sources={"UPPER": SourceSpec("csv", "rows", {}, "discard")})),
        ("output_name_invalid", replace(_DRAFT, outputs=(replace(_OUTPUT, name=" bad"),), edges=())),
        ("node_id_invalid", replace(_DRAFT, nodes=(_draft_node(id="bad id"),))),
        ("reserved_node_id", replace(_DRAFT, nodes=(_draft_node(id="source"),))),
        ("structural_node_plugin_forbidden", replace(_DRAFT, nodes=(_draft_node(node_type="gate", on_error="discard", plugin="csv"),))),
        ("queue_shape_invalid", replace(_DRAFT, nodes=(_draft_node(node_type="queue", plugin=None),))),
        ("edge_id_invalid", replace(_DRAFT, edges=(replace(_EDGE, id=" "),))),
        ("edge_unknown_node", replace(_DRAFT, edges=(replace(_EDGE, from_node="missing"),))),
        ("edge_unknown_node", replace(_DRAFT, edges=(replace(_EDGE, to_node="missing"),))),
    ],
)
async def test_final_repair_names_the_structural_error_and_refuses_exhaustion(reason: str, candidate: CompositionState) -> None:
    # Some malformed combinations are already blocked at individual tool
    # boundaries. Exercise the shared terminal decision independently of them.
    messages: list[ComposerMessage] = []

    async def repair(state: CompositionState, used: int) -> bool:
        return await _attempt_checkpoint_repair(
            state=state,
            initial_version=1,
            llm_messages=messages,
            repair_turns_used=used,
            allow_repair=True,
            turns_used=3,
            recorder=BufferingRecorder(),
            persisted_tool_call_turn=True,
            failed_turn=None,
        )

    assert await repair(candidate, 0)
    (request,) = messages
    assert isinstance(request, UserMessage) and f"({reason})" in request.content
    if reason == "graph_namespace_collision":
        assert "The name 'sink' is used by" in request.content
    with pytest.raises(ComposerConvergenceError) as caught:
        await repair(candidate, 2)
    assert caught.value.partial_state == candidate
    assert caught.value.budget_exhausted == "composition"
    assert not await repair(_DRAFT, 2)
    assert messages == [request]
