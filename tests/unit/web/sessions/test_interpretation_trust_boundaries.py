"""Malformed-input honesty tests for the interpretation Tier-3 boundaries.

Each test pins the raising invariant declared by the matching
``@trust_boundary`` metadata in ``web/sessions/pending_interpretation.py``: the boundary
rejects a malformed persisted composer shape with
``InterpretationPlaceholderConsumedError`` instead of defaulting it away.
The ``trust_boundary.tests`` gate binds
these nodeids (and their AST fingerprints) to the decorated functions.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.blobs.prompt_editor import PromptBinding, repin_prompt_bindings
from elspeth.web.composer.source_demand import build_source_data_contract_draft
from elspeth.web.composer.tools._common import _pending_interpretation_requirement
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, SOURCE_AUTHORING_KEY, parse_interpretation_requirements
from elspeth.web.sessions.pending_interpretation import (
    StoredDraft,
    _find_llm_transform_node,
    _has_matching_vague_term_requirement,
    _matching_pending_requirement_index,
    _patch_llm_transform_prompt,
    _patch_structured_interpretation_prompt,
    _require_mapping,
    _resolve_invented_source,
    _resolve_source_data_contract,
    _reviewed_content_identity,
    _SessionPendingInterpretationPlanner,
)
from elspeth.web.sessions.protocol import (
    CompositionStateRecord,
    InterpretationNodePluginMutatedError,
    InterpretationPlaceholderConsumedError,
    SessionPendingInterpretationCommand,
    SessionPendingInterpretationSnapshot,
)


def _llm_node(options: dict[str, object]) -> dict[str, object]:
    return {
        "id": "n1",
        "node_type": "transform",
        "plugin": "llm",
        "options": options,
    }


def _state_record(nodes: list[dict[str, object]]) -> CompositionStateRecord:
    return CompositionStateRecord(
        id=uuid4(),
        session_id=uuid4(),
        version=1,
        nodes=nodes,
        edges=None,
        outputs=None,
        metadata_=None,
        is_valid=True,
        validation_errors=None,
        created_at=datetime(2026, 8, 31, 12, 0, 0, tzinfo=UTC),
        derived_from_state_id=None,
    )


@pytest.mark.parametrize("queries", [None, [None], [{"template": "inline"}]])
def test_repin_requires_a_query_record_and_a_marker(queries) -> None:
    state = _state_record([_llm_node({"queries": queries})])
    with pytest.raises(AuditIntegrityError):
        repin_prompt_bindings(state, (PromptBinding("n1", "queries.0.template", "utf-8"),), "a" * 64)


def test_wrong_node_kind_cannot_receive_a_prompt_review() -> None:
    node = {**_llm_node({"prompt_template": "hi"}), "node_type": "gate"}
    with pytest.raises(InterpretationNodePluginMutatedError, match="expected node_type"):
        _find_llm_transform_node(StoredDraft(_state_record([node])), affected_node_id="n1", context="review")


@pytest.mark.parametrize("sources", [None, {}])
def test_missing_source_cannot_receive_a_resolution(sources) -> None:
    state = replace(_state_record([]), sources=sources)
    draft = build_source_data_contract_draft(("name",), None)
    args = {"event_id": "e", "affected_node_id": "source:primary", "user_term": "names", "llm_draft": draft, "accepted_value": draft}
    with pytest.raises(InterpretationPlaceholderConsumedError, match="invented_source requires"):
        _resolve_invented_source(state, **args)
    with pytest.raises(InterpretationPlaceholderConsumedError, match="source_data_contract requires"):
        _resolve_source_data_contract(state, settled_by_opt_out=False, **args)


def test_missing_authoring_metadata_prevents_invented_source_review() -> None:
    state = replace(_state_record([]), sources={"primary": {"options": {}}})
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _resolve_invented_source(
            state, event_id="e", affected_node_id="source:primary", user_term="names", llm_draft="Joe", accepted_value="Joe"
        )
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _reviewed_content_identity(
            StoredDraft(state),
            kind=InterpretationKind.INVENTED_SOURCE,
            affected_node_id="source:primary",
            user_term="names",
            context="review",
        )


def test_require_mapping_rejects_non_mapping() -> None:
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _require_mapping(["not", "a", "mapping"], message="ctx: value is not a mapping")


def test_invented_source_splice_leaves_unchecked_sibling_key_untouched() -> None:
    source = {
        "options": {
            SOURCE_AUTHORING_KEY: {"content_hash": "a" * 64, "modality": "llm_generated", "resolved_kind": None, "review_event_id": None},
            INTERPRETATION_REQUIREMENTS_KEY: [
                _pending_interpretation_requirement(
                    requirement_id="src", kind=InterpretationKind.INVENTED_SOURCE, user_term="websites", draft="example.org"
                ),
            ],
        }
    }
    state = replace(_state_record([]), sources={"primary": source, 42: {"plugin": 17}})
    sources, nodes, prompt_hash = _resolve_invented_source(
        state,
        event_id="review-one",
        affected_node_id="source:primary",
        user_term="websites",
        llm_draft="example.org",
        accepted_value="example.org",
    )

    assert state.sources is not None
    assert list(sources) == ["primary", 42]
    assert sources[42] == {"plugin": 17}
    assert sources[42] is state.sources[42]
    assert sources["primary"]["options"][SOURCE_AUTHORING_KEY]["review_event_id"] == "review-one"
    assert nodes is state.nodes
    assert prompt_hash is None


@pytest.mark.parametrize("value", ["not-a-list", ["not-a-mapping"], None])
def test_matching_pending_requirement_index_rejects_malformed_value(value: object) -> None:
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _matching_pending_requirement_index(
            list(
                parse_interpretation_requirements({INTERPRETATION_REQUIREMENTS_KEY: value}, refusal=InterpretationPlaceholderConsumedError)
                or ()
            ),
            kind=InterpretationKind.VAGUE_TERM,
            user_term="recent",
            context="ctx",
        )
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _has_matching_vague_term_requirement(
            list(
                parse_interpretation_requirements({INTERPRETATION_REQUIREMENTS_KEY: value}, refusal=InterpretationPlaceholderConsumedError)
                or ()
            ),
            user_term="recent",
            require_pending=True,
        )


def test_has_matching_vague_term_requirement_absent_is_false() -> None:
    assert (
        _has_matching_vague_term_requirement(
            list(parse_interpretation_requirements({}, refusal=InterpretationPlaceholderConsumedError) or ()),
            user_term="recent",
            require_pending=True,
        )
        is False
    )


def test_has_matching_vague_term_requirement_matches_pending_row() -> None:
    row = _pending_interpretation_requirement(
        requirement_id="req-1", kind=InterpretationKind.VAGUE_TERM, user_term="recent", draft="last 30 days"
    )
    assert _has_matching_vague_term_requirement([row], user_term="recent", require_pending=True) is True
    row["status"] = "resolved"
    row["accepted_value"] = "last month"
    assert _has_matching_vague_term_requirement([row], user_term="recent", require_pending=True) is False
    assert _has_matching_vague_term_requirement([row], user_term="recent", require_pending=False) is True


def test_patch_structured_interpretation_prompt_rejects_non_list_requirements() -> None:
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _patch_structured_interpretation_prompt(
            options={"interpretation_requirements": "not-a-list"},
            affected_node_id="n1",
            user_term="recent",
            accepted_value="last 30 days",
        )


@pytest.mark.parametrize("options", (None, [], {}, {"prompt_template": 7}))
def test_patch_llm_transform_prompt_rejects_malformed_options(options: object) -> None:
    state = _state_record([{"id": "n1", "node_type": "transform", "plugin": "llm", "options": options}])
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _patch_llm_transform_prompt(
            state,
            affected_node_id="n1",
            user_term="recent",
            accepted_value="last 30 days",
        )


def test_reviewed_content_identity_rejects_malformed_requirements() -> None:
    state_record = _state_record(
        [
            _llm_node(
                {
                    "prompt_template": "classify {{interpretation:recent}} rows",
                    "interpretation_requirements": "not-a-list",
                }
            )
        ]
    )
    with pytest.raises(InterpretationPlaceholderConsumedError):
        _reviewed_content_identity(
            StoredDraft(state_record),
            kind=InterpretationKind.VAGUE_TERM,
            affected_node_id="n1",
            user_term="recent",
            context="ctx",
        )


@pytest.mark.parametrize(
    ("kind", "content", "known"),
    [
        (InterpretationKind.LLM_PROMPT_TEMPLATE, {}, "faa0ac0dfd93baa5a5c28fd5ad02aed5ee2e90dc89f5395391c656736cd8d7ce"),
        (
            InterpretationKind.LLM_MODEL_CHOICE,
            {"model": "gpt-test"},
            "81d36a502294b072c47709f177613cd2d22eb0ced2c48bce26532292265f2ae2",
        ),
        (
            InterpretationKind.VAGUE_TERM,
            {
                "prompt_template_parts": [
                    {"kind": "text", "text": "Rate "},
                    {"kind": "interpretation_ref", "requirement_id": "row-one"},
                ]
            },
            "8f03e3ff4e97d6b2d54b0ad1ba88d33dea725da9d249ab778e9817e3f22a9b76",
        ),
    ],
)
def test_reviewed_content_identity_changes_with_the_reviewed_row(kind: InterpretationKind, content: dict[str, object], known: str) -> None:
    row = _pending_interpretation_requirement(requirement_id="row-one", kind=kind, user_term="recent", draft="last 30 days")

    def identity(changed: dict[str, str]) -> str:
        return _reviewed_content_identity(
            StoredDraft(
                _state_record(
                    [
                        _llm_node(
                            {"prompt_template": "Rate {{ row.colour }}", **content, INTERPRETATION_REQUIREMENTS_KEY: [{**row, **changed}]}
                        )
                    ]
                )
            ),
            kind=kind,
            affected_node_id="n1",
            user_term="recent",
            context="ctx",
        )

    reviewed = identity({})
    # Stored rows carry this hash: its parts and their names stay as they are.
    assert reviewed == known
    assert identity({"display_title": "Another title"}) == reviewed
    assert identity({"draft": "last 60 days"}) != reviewed
    if kind is not InterpretationKind.VAGUE_TERM:
        assert identity({"id": "row-two"}) != reviewed


def test_pending_interpretation_plan_rejects_malformed_requirements() -> None:
    state = _state_record([_llm_node({"interpretation_requirements": "not-a-list"})])
    command = SessionPendingInterpretationCommand(
        event_id=uuid4(),
        opt_out_marker_event_id=uuid4(),
        composition_state_id=state.id,
        affected_node_id="n1",
        tool_call_id="call_1",
        user_term="recent",
        kind=InterpretationKind.VAGUE_TERM,
        llm_draft="last 30 days",
        surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
        model_identifier="composer-model",
        model_version="composer-model",
        provider="composer",
        composer_skill_hash="a" * 64,
        created_at=datetime(2026, 8, 31, 12, 0, 0, tzinfo=UTC),
    )
    snapshot = SessionPendingInterpretationSnapshot(
        anchor_state=state, live_state=state, pending_sites=(), review_disabled=False, opt_out_marker_exists=False
    )

    class UnreachableValidator:
        def validate(self, candidate):
            pytest.fail("malformed requirements must be rejected before validation")

    with pytest.raises(InterpretationPlaceholderConsumedError):
        _SessionPendingInterpretationPlanner.plan(command, snapshot, UnreachableValidator())


@pytest.mark.parametrize(
    ("sources", "reason"), [({}, "requires persisted source"), ({"primary": {"options": {}}}, "requires source.options")]
)
def test_missing_source_evidence_prevents_staging_the_review(sources, reason: str) -> None:
    state = replace(_state_record([]), sources=sources)
    command = SessionPendingInterpretationCommand(
        event_id=uuid4(),
        opt_out_marker_event_id=uuid4(),
        composition_state_id=state.id,
        affected_node_id="source:primary",
        tool_call_id="call_1",
        user_term="names",
        kind=InterpretationKind.INVENTED_SOURCE,
        llm_draft="Joe",
        surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
        model_identifier="composer-model",
        model_version="composer-model",
        provider="composer",
        composer_skill_hash="a" * 64,
        created_at=datetime(2026, 8, 31, 12, 0, 0, tzinfo=UTC),
    )
    snapshot = SessionPendingInterpretationSnapshot(
        anchor_state=state, live_state=state, pending_sites=(), review_disabled=False, opt_out_marker_exists=False
    )

    class UnreachableValidator:
        def validate(self, candidate):
            pytest.fail("missing source must be rejected before validation")

    with pytest.raises(ValueError, match=reason):
        _SessionPendingInterpretationPlanner.plan(command, snapshot, UnreachableValidator())
