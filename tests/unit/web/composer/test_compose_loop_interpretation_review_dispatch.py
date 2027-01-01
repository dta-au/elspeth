"""Compose-loop dispatch tests for ``request_interpretation_review`` (Phase 5b Task 5 follow-on).

Task 5 (commit a37a08f4a) shipped the tool surface — registry, handler,
rate limits, redaction, F-6 service writer — but the tool was not yet
reachable through the live compose loop. This module covers the
compose-loop wiring delivered in the Task 5 follow-on commit:

* **F-5a startup assert**: ``ComposerServiceImpl.__init__`` re-reads the
  composer skill markdown and asserts its SHA-256 still matches the
  LRU-cached hash. Mid-process on-disk drift raises ``RuntimeError`` with
  an operator-actionable message.
* **F-5c skill_markdown_history upsert**: the first ``_compose_loop``
  entry upserts the in-memory skill text into
  ``skill_markdown_history`` (INSERT OR IGNORE). Subsequent compose()
  calls observe the per-instance flag and skip the upsert.
* **Compose-loop dispatch**: ``_SESSION_AWARE_TOOL_HANDLERS`` is now
  recognised by the loop; ``request_interpretation_review`` is awaited
  with the injected service methods and the result is recorded through
  the same audit envelope discipline as the sync path.
* **F-6 rate-cap branch**: the per-term rate cap raises a
  ``ToolArgumentError`` carrying ``code=RATE_CAP_PER_TERM``; the
  dispatcher emits the F-15 ``interpretation_rate_cap_exceeded``
  operational telemetry signal AND writes the
  AUTO_INTERPRETED_NO_SURFACES audit row BEFORE returning the ARG_ERROR
  to the LLM.

Test-path discipline (``engine-patterns-reference`` skill §Test Path Integrity,
"Never bypass production code paths in tests"):
all tests drive the compose loop through ``_run_one_turn_for_test``,
which exercises the same ``_compose_loop`` body the live web server
uses.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import insert, select
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationKind,
    InterpretationSource,
)
from elspeth.contracts.composer_messages import ComposerMessage, lower_for_provider
from elspeth.contracts.prompt_guard import DetachedPromptGuardEvidence
from elspeth.core.dag import ExecutionGraph
from elspeth.web.composer._compose_loop_carriers import _AdmittedAssistantMessage
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointVerdict
from elspeth.web.composer.composition_completion import _pending_interpretation_review_repair_message
from elspeth.web.composer.interpretation_surfacing import _has_pending_prompt_template_requirement
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.no_tool_policy import (
    ADVISOR_REPAIR_INTERMEDIATE_PUBLIC_MESSAGE,
    TrustedSystemNoticeSegment,
    is_pending_interpretation_handoff,
    visible_message_segments,
)
from elspeth.web.composer.prompts import render_system_prompt
from elspeth.web.composer.protocol import ComposerPluginCrashError, ToolArgumentError
from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.session_tool import _INTERPRETATION_REVIEW_BLOCKED_MESSAGE
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_USER_TERM,
    backtraced_source_demand,
    build_source_data_contract_draft,
    sample_header_for_source,
)
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools import (
    _SESSION_AWARE_TOOL_HANDLERS,
    RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE,
    RATE_CAP_PER_SESSION_DAY_CODE,
    RATE_CAP_PER_TERM_CODE,
    ToolResult,
)
from elspeth.web.composer.tools._common import normalize_tool_result_validation
from elspeth.web.composer.turn_effects import AdvisorPublicationReview, TurnEvidence
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    PROMPT_TEMPLATE_PARTS_KEY,
    SOURCE_AUTHORING_KEY,
    InterpretationReviewPending,
    materialize_state_for_execution,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    composition_rejection_events_table,
    sessions_table,
    skill_markdown_history_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import InterpretationPlaceholderConsumedError, SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry, observed_value
from tests.helpers.prompt_review import reviewed_anchor_for, reviewed_anchor_kwargs
from tests.helpers.session_fences import acquire_compose_context, ensure_session_fence
from tests.helpers.tool_calls import admit_stand_in
from tests.unit.web.composer._helpers import _stub_advisor_end_gate_clean  # noqa: F401  (autouse end-gate CLEAN stub)
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

# The backend-authored handoff suffix, byte-identical to the one composed in
# ``elspeth.web.composer.service`` (and mirrored in
# test_no_tool_finalize_universal_qualification.py). The bare form is a strict
# prefix of the validation-qualified variant, so counting it catches a double
# append in either rendering.
_HANDOFF_SUFFIX = "Interpretation review cards are ready for this pipeline. Review the pending assumptions to continue."
_PROSE_ONLY_CORRECTION = "I've corrected the spelling in my explanation. No pipeline settings were edited, and no records were processed."


def _assert_checkpoint_receipt(message: str, raw: str | None, *, count: int | None = None) -> None:
    segments = visible_message_segments(content=message, raw_content=raw)
    receipts = [
        segment
        for segment in segments
        if isinstance(segment, TrustedSystemNoticeSegment) and segment.content.startswith("Checkpoint save status: ")
    ]
    assert len(receipts) == 1
    assert receipts[0] is segments[-1]
    if count is not None:
        assert receipts[0].content.startswith(f"Checkpoint save status: Verified checkpoint evidence covers {count} saved draft revisions.")


# ---------------------------------------------------------------------------
# Lightweight fake LLM that emits a single request_interpretation_review call.
# ---------------------------------------------------------------------------


def _fake_response_with_tool_call(
    *,
    tool_call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    response_model: str = "anthropic/claude-opus-4-7-20260101",
    content: str | None = None,
) -> Any:
    """Build a minimal LiteLLM-shaped response carrying one tool call.

    The real LiteLLM response has a long surface; the compose loop reads
    only ``response.choices[0].message.{content,tool_calls}`` and
    ``response.model`` for ``safe_response_model``. We synthesise the
    minimum the loop needs.
    """
    return _fake_response_with_tool_calls(
        tool_calls=[{"id": tool_call_id, "name": tool_name, "arguments": arguments}],
        response_model=response_model,
        content=content,
    )


def _execution_ready() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[])


def _fake_response_with_tool_calls(
    *,
    tool_calls: list[dict[str, Any]],
    response_model: str = "anthropic/claude-opus-4-7-20260101",
    content: str | None = None,
) -> Any:
    """Build a minimal LiteLLM-shaped response carrying one or more tool calls."""

    class _Func:
        def __init__(self, name: str, arguments: str) -> None:
            self.name = name
            self.arguments = arguments

    class _ToolCall:
        def __init__(self, id_: str, function: _Func) -> None:
            self.id = id_
            self.function = function

    class _Message:
        def __init__(self, tool_calls: list[_ToolCall] | None, content: str | None) -> None:
            self.tool_calls = tool_calls
            self.content = content

    class _Choice:
        def __init__(self, message: _Message) -> None:
            self.message = message

    class _Response:
        def __init__(self) -> None:
            self.choices = [
                _Choice(
                    _Message(
                        tool_calls=[
                            _ToolCall(
                                str(call["id"]),
                                _Func(
                                    str(call["name"]),
                                    json.dumps({"pipeline": call["arguments"]} if call["name"] == "set_pipeline" else call["arguments"]),
                                ),
                            )
                            for call in tool_calls
                        ],
                        content=content,
                    )
                )
            ]
            self.model = response_model

    return _Response()


def _fake_text_response(text: str) -> Any:
    """Build a no-tool-calls assistant response (terminates the compose loop)."""

    class _Message:
        def __init__(self, content: str) -> None:
            self.content = content
            self.tool_calls = None

    class _Choice:
        def __init__(self, message: _Message) -> None:
            self.message = message

    class _Response:
        def __init__(self) -> None:
            self.choices = [_Choice(_Message(text))]
            self.model = "anthropic/claude-opus-4-7-20260101"

    return _Response()


class _ScriptedLLM:
    """Returns a sequence of pre-built LiteLLM responses in order."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.messages: list[list[dict[str, Any]]] = []
        self.tools: list[Any] = []

    async def __call__(
        self,
        _messages: list[dict[str, Any]],
        _tools: Any,
        *,
        provider_custody: object | None = None,
        credential_state: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> Any:
        self.messages.append(_messages)
        self.tools.append(_tools)
        if not self._responses:
            return _admit_composer_llm_completion(_fake_text_response("Done."))
        return _admit_composer_llm_completion(self._responses.pop(0))


@dataclass(frozen=True)
class _RecordedAsyncCall:
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


class _AdvisorCheckpointFake:
    """Async advisor test double that records awaits and returns one verdict."""

    def __init__(self, verdict: AdvisorCheckpointVerdict, *, publication_admit: bool = False) -> None:
        self._verdict = verdict
        self._publication_admit = publication_admit
        self.await_count = 0
        self.await_args_list: list[_RecordedAsyncCall] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> AdvisorCheckpointVerdict:
        self.await_count += 1
        self.await_args_list.append(_RecordedAsyncCall(args=args, kwargs=kwargs))
        if self._publication_admit and kwargs["phase"] == "end":
            review = kwargs["publication_review"]
            if type(review) is not AdvisorPublicationReview:
                raise TypeError("Explicit P4 admission fixture requires the actual candidate/evidence snapshot")
            return replace(self._verdict, publication_verdict="ADMIT", publication_binding=review.binding)
        return self._verdict


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    from tests.fixtures.identities import ensure_test_identity

    with eng.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return eng


@pytest.fixture
def sessions_service(engine) -> SessionServiceImpl:
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.sessions"),
    )


# Every transform fixture below sets ``on_error`` explicitly. These NodeSpecs are
# built directly, bypassing the mutation boundaries that supply the value in
# production (``_execute_upsert_node``, ``_execute_set_pipeline``,
# ``_prepare_transform_candidate``, all of which default it to "discard"), so an
# omitted ``on_error`` here models a state NO authoring path can produce — and one
# Stage 1 rejects outright with ``transform_missing_on_error``. It stayed harmless
# only while nothing drove these states through YAML generation; e4fae9948 began
# running a runtime preflight on the budget-exhaustion finalize path, which reaches
# ``generate_yaml`` and trips its guard ("Transform ... has on_error=None"),
# surfacing as an INTERNAL preflight error rather than a validation verdict.
#
# Do NOT "fix" that guard by defaulting ``on_error`` at the boundary by analogy
# with the coalesce ``merge`` default: ``merge`` mirrors a real runtime default,
# whereas ``TransformSettings.on_error`` is REQUIRED with no default, so defaulting
# it would invent a routing decision and suppress ``transform_missing_on_error``.
#
# A/B-attributing a failure like this across commits needs one trick, because a
# bare worktree run silently imports the MAIN checkout via the editable install:
#     PYTHONPATH=<worktree>/src <venv>/bin/python -m pytest <test>
# Verify ``elspeth.__file__`` points into the worktree BEFORE trusting the result.
def _llm_node_spec(term: str = "cool") -> NodeSpec:
    return NodeSpec(
        id="rate_node",
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error="discard",
        options={"prompt_template": f"Rate how {{{{interpretation:{term}}}}} this row is."},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _llm_node_spec_with_id(node_id: str, *, term: str = "cool") -> NodeSpec:
    """Build an LLM-transform NodeSpec with a caller-chosen id and an
    ``{{interpretation:<term>}}`` placeholder. Used by the rate-cap tests
    that need multiple distinct sites sharing one user_term — the dedup
    gate keys on (kind, user_term, affected_node_id) so distinct ids
    accumulate the per-term count without idempotent intercepts.
    """
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin="llm",
        input="rows",
        on_success="out",
        on_error="discard",
        options={"prompt_template": f"Rate how {{{{interpretation:{term}}}}} this row is."},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _state_with_llm_node(term: str = "cool") -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(_llm_node_spec(term),),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_prompt_template_review_node() -> CompositionState:
    prompt = "Read {{ row.html }} and return JSON."
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="rate_node",
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="out",
                on_error="discard",
                options={
                    "prompt_template": prompt,
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "prompt_template_review",
                            "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                            "user_term": "llm_prompt_template:rate_node",
                            "status": "pending",
                            "draft": prompt,
                            "event_id": None,
                            "accepted_value": None,
                            "accepted_artifact_hash": None,
                            "resolved_prompt_template_hash": None,
                        }
                    ],
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_source_data_contract(csv_path: Path) -> CompositionState:
    """Uploaded observed source whose graph demands one acknowledged field."""
    csv_path.write_text("colour\nred\n", encoding="utf-8")
    return CompositionState(
        source=None,
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": str(csv_path), "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec(
                id="select_colour",
                node_type="transform",
                plugin="field_mapper",
                input="rows",
                on_success="selected",
                on_error="discard",
                options={
                    "mapping": {"colour": "colour"},
                    "select_only": True,
                    "required_input_fields": ["colour"],
                    "schema": {"mode": "observed"},
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _wired_source_data_contract_state(tmp_path: Path, *, independent_blocker: bool, size: int) -> CompositionState:
    state = _state_with_source_data_contract(tmp_path / "colours.csv")
    output = OutputSpec(
        name="selected",
        plugin="csv",
        on_write_failure="discard",
        options={
            "path": str(tmp_path / "selected.csv"),
            "schema": {"mode": "observed", "required_fields": ["impossible"]} if independent_blocker else {"mode": "observed"},
        },
    )
    select = replace(state.nodes[0], input="rows" if size == 1 else f"q{size - 1}")
    preceding = tuple(
        replace(
            select,
            id=f"pass_{index}",
            input="rows" if index == 1 else f"q{index - 1}",
            on_success=f"q{index}",
        )
        for index in range(1, size)
    )
    state = replace(state, nodes=(*preceding, select), outputs=(output,))
    assert backtraced_source_demand(state, "source") == ("colour",)
    return state


async def _save_complete_state(
    service: SessionServiceImpl,
    state: CompositionState,
    *,
    data_dir: Path,
) -> tuple[UUID, UUID, CompositionState]:
    session = await service.create_session("alice", "Select colour", "local")
    source_dir = data_dir / "blobs" / str(session.id)
    output_dir = data_dir / "outputs" / str(session.id)
    source_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    sources = dict(state.sources)
    for name, source in state.sources.items():
        source_path_value = source.options["path"]
        assert isinstance(source_path_value, str)
        source_path = Path(source_path_value)
        admitted_path = source_dir / source_path.name
        source_path.replace(admitted_path)
        sources[name] = replace(source, options={**source.options, "path": str(admitted_path)})
    outputs = list(state.outputs)
    for index, output in enumerate(outputs):
        output_path_value = output.options["path"]
        assert isinstance(output_path_value, str)
        admitted_path = output_dir / Path(output_path_value).name
        outputs[index] = replace(output, options={**output.options, "path": str(admitted_path)})
    state = replace(state, sources=sources, outputs=tuple(outputs))
    document = state.to_dict()
    record = await service.save_composition_state(
        session.id,
        CompositionStateData(
            sources=document["sources"],
            nodes=document["nodes"],
            outputs=document["outputs"],
            edges=document["edges"],
            metadata_=document["metadata"],
            is_valid=state.validate().is_valid,
        ),
        provenance="tool_call",
    )
    return session.id, record.id, state


def _state_with_source_review() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={
                "path": "/tmp/generated.csv",
                SOURCE_AUTHORING_KEY: {
                    "modality": "llm_generated",
                    "content_hash": "0" * 64,
                    "review_event_id": None,
                    "resolved_kind": None,
                },
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": "source_review:inline_source_url_list",
                        "kind": InterpretationKind.INVENTED_SOURCE.value,
                        "user_term": "inline_source_url_list",
                        "status": "pending",
                        "draft": "url\nhttps://example.gov.au/\n",
                        "event_id": None,
                        "accepted_value": None,
                        "accepted_artifact_hash": None,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_pipeline_decision_review() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="drop_raw_html",
                node_type="transform",
                plugin="field_mapper",
                input="scored_rows",
                on_success="clean_rows",
                on_error="discard",
                options={
                    "mapping": {
                        "url": "url",
                        "agency": "agency",
                        "primary_colours": "primary_colours",
                    },
                    "select_only": True,
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "id": "drop_raw_html_review",
                            "kind": InterpretationKind.PIPELINE_DECISION.value,
                            "user_term": "drop_raw_html_fields",
                            "status": "pending",
                            "draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
                            "event_id": None,
                            "accepted_value": None,
                            "accepted_artifact_hash": None,
                            "resolved_prompt_template_hash": None,
                        }
                    ],
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_unreviewed_raw_html_cleanup() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="fetch_pages",
                node_type="transform",
                plugin="web_scrape",
                input="rows",
                on_success="scraped_rows",
                on_error="discard",
                options={
                    "url_field": "url",
                    "content_field": "content",
                    "fingerprint_field": "content_fingerprint",
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="drop_raw_html",
                node_type="transform",
                plugin="field_mapper",
                input="scored_rows",
                on_success="clean_rows",
                on_error="discard",
                options={
                    "mapping": {
                        "url": "url",
                        "primary_colours": "primary_colours",
                    },
                    "select_only": True,
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _set_pipeline_with_pending_interpretation_args(term: str = "cool") -> dict[str, Any]:
    return {
        "source": {
            "plugin": "null",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {},
        },
        "nodes": [
            {
                "id": "rate_node",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "scored_rows",
                "on_error": "discard",
                "options": {
                    "provider": "openrouter",
                    "model": "openai/gpt-4o",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "prompt_template": f"Rate how {{{{interpretation:{term}}}}} this row is.",
                    "schema": {"mode": "observed"},
                },
            }
        ],
        "edges": [],
        "outputs": [],
    }


async def _seed_session_and_state(
    service: SessionServiceImpl,
    *,
    user_id: str = "alice",
    state: CompositionState | None = None,
) -> tuple[UUID, UUID]:
    """Seed a session row + composition_states row carrying the LLM node.

    Returns ``(session_id, composition_state_id)``.
    """
    session_id = uuid4()
    with service._engine.begin() as conn:
        from tests.fixtures.identities import ensure_test_identity

        ensure_test_identity(conn, identity_id=user_id)
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id=user_id,
                auth_provider_type="local",
                title="Phase 5b Task 5 follow-on test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    state_dict = (state or _state_with_llm_node()).to_dict()
    state_record = await service.save_composition_state(
        session_id,
        CompositionStateData(
            nodes=state_dict["nodes"],
            sources=state_dict["sources"],
            metadata_=state_dict["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    return session_id, state_record.id


@pytest.fixture(autouse=True)
def _force_composer_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent of local API keys — same pattern as the wider
    composer test suite (conftest.py ``_composer_available_for_phase3``)."""

    def _available(**kwargs: object) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=str(kwargs["model"]), provider="anthropic")

    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", _available)


def _build_composer(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    *,
    max_composition_turns: int = 15,
    with_csv_plugins: bool = False,
) -> ComposerServiceImpl:
    from unittest.mock import MagicMock

    from elspeth.web.catalog.protocol import CatalogService
    from elspeth.web.catalog.schemas import PluginSummary
    from elspeth.web.config import WebSettings

    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(name="null", description="Null source", plugin_type="source", config_fields=[]),
        *([PluginSummary(name="csv", description="CSV source", plugin_type="source", config_fields=[])] if with_csv_plugins else []),
    ]
    catalog.list_transforms.return_value = [
        PluginSummary(name="llm", description="LLM transform", plugin_type="transform", config_fields=[]),
        PluginSummary(name="field_mapper", description="Field mapper", plugin_type="transform", config_fields=[]),
        PluginSummary(name="web_scrape", description="Web scrape", plugin_type="transform", config_fields=[]),
    ]
    catalog.list_sinks.return_value = (
        [PluginSummary(name="csv", description="CSV sink", plugin_type="sink", config_fields=[])] if with_csv_plugins else []
    )
    settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=max_composition_turns,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_model="anthropic/claude-opus-4-7",
        shareable_link_signing_key=b"\x00" * 32,
    )
    return ComposerServiceImpl.for_trained_operator(
        catalog=catalog,
        settings=settings,
        sessions_service=sessions_service,
        session_engine=sessions_service._engine,
    )


def _set_pipeline_clean_llm_node_args() -> dict[str, Any]:
    """A ``set_pipeline`` whose LLM node has a CLEAN prompt_template (no bare
    ``{{interpretation:...}}`` token). The node still auto-stages an
    ``llm_prompt_template`` review requirement, but carries no orphan token —
    so the ONLY pending review at finalization is the backend-surfaced PT one.
    """
    return {
        "source": {
            "plugin": "null",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {},
        },
        "nodes": [
            {
                "id": "rate_node",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "scored_rows",
                "on_error": "discard",
                "options": {
                    "provider": "openrouter",
                    "model": "openai/gpt-4o",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "prompt_template": "Summarise {{ row.text }} in one sentence.",
                    "required_input_fields": ["text"],
                    "schema": {"mode": "observed"},
                },
            }
        ],
        "edges": [],
        "outputs": [],
    }


def _set_pipeline_clean_llm_node_no_model_args() -> dict[str, Any]:
    """Like ``_set_pipeline_clean_llm_node_args`` but the LLM node carries NO
    ``model`` (nor provider/api_key). With no ``options.model``, no
    ``llm_model_choice`` review site is enumerated
    (``interpretation_state._missing_model_choice_review_sites`` short-circuits on
    an empty model), so the ONLY orphaned pre-check site at finalization is the
    auto-surfaceable ``llm_prompt_template`` one — the exact masking condition the
    END advisor gate must see through. The clean prompt_template (no bare token)
    still auto-stages the PT review requirement (it keys off prompt_template, not
    model)."""
    return {
        "source": {
            "plugin": "null",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {},
        },
        "nodes": [
            {
                "id": "rate_node",
                "node_type": "transform",
                "plugin": "llm",
                "input": "rows",
                "on_success": "scored_rows",
                "on_error": "discard",
                "options": {
                    "prompt_template": "Summarise {{ row.text }} in one sentence.",
                    "schema": {"mode": "observed"},
                },
            }
        ],
        "edges": [],
        "outputs": [],
    }


def test_composer_runtime_preflight_uses_backend_readiness_contract(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The STRICT composer preflight relies on typed readiness, not placeholder masking.

    Placeholder masking is reserved for the pending-review handoff
    verification pass (elspeth-5a372d3267), which requests it explicitly via
    ``allow_pending_interpretation_placeholders=True``. The default preflight
    — the readiness authority — must keep masking off.
    """

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    expected = ValidationResult(is_valid=True, checks=[], errors=[], readiness=_execution_ready())

    with patch("elspeth.web.composer.composer_preflight.validate_pipeline", return_value=expected) as validate:
        result = composer._preflight.runtime_preflight(state, user_id="alice", session_id=None)

    assert result is expected
    validate.assert_called_once()
    assert validate.call_args.kwargs["allow_pending_interpretation_placeholders"] is False


# ---------------------------------------------------------------------------
# Test 1 — end-to-end dispatch through _SESSION_AWARE_TOOL_HANDLERS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compose_loop_dispatches_request_interpretation_review(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The compose loop intercepts ``request_interpretation_review``, awaits
    the session-aware handler, persists the pending row, and threads the
    SUCCESS result through the audit envelope.

    Validates the full dispatch wiring: the LLM tool call name maps to
    ``_SESSION_AWARE_TOOL_HANDLERS``, the kwargs are built from compose-
    loop context, the F-5a/F-5c skill-hash machinery is exercised, and
    the audit recorder captures the SUCCESS invocation with the
    interpretation_review_pending payload.
    """
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_42",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing and well-organized.",
                },
            ),
            _fake_text_response("Done — surfaced the interpretation for review."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    # The tool invocation was recorded.
    invocations = result.tool_invocations
    assert len(invocations) == 1
    invocation = invocations[0]
    assert invocation.tool_name == "request_interpretation_review"
    # SUCCESS finishing status — finish_success was called by the
    # session-aware dispatch branch.
    assert invocation.status.value == "success"

    # A pending interpretation_events row was created.
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(events) == 1
    event = events[0]
    assert event.user_term == "cool"
    assert event.llm_draft == "Visually appealing and well-organized."
    assert event.affected_node_id == "rate_node"
    assert event.tool_call_id == "call_42"
    assert event.choice is InterpretationChoice.PENDING
    # Provenance threaded from the compose-loop snapshot.
    assert event.model_identifier == "anthropic/claude-opus-4-7"
    assert event.provider == "anthropic"
    # ``model_version`` was sourced from ``response.model``; with the
    # fixed fake response model this is a deterministic string.
    assert event.model_version == "anthropic/claude-opus-4-7-20260101"
    # The event carries the exact prompt bytes used by this no-overlay service.
    expected_hash = hashlib.sha256(render_system_prompt(None).encode("utf-8")).hexdigest()
    assert event.composer_skill_hash == expected_hash


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "size"),
    [
        ("request", 1),
        ("request", 25),
        ("request", 100),
        ("independent", 1),
        ("stale", 1),
        ("different", 1),
        ("other", 1),
    ],
)
async def test_wired_source_contract_request_reaches_review_writer(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    size: int,
) -> None:
    state = _wired_source_data_contract_state(tmp_path, independent_blocker=case == "independent", size=size)
    session_id, state_id, state = await _save_complete_state(sessions_service, state, data_dir=tmp_path)
    composer = _build_composer(tmp_path, sessions_service, with_csv_plugins=True)
    arguments = {
        "affected_node_id": "source",
        "kind": SOURCE_DATA_CONTRACT_USER_TERM,
        "user_term": SOURCE_DATA_CONTRACT_USER_TERM,
    }
    if case == "stale":
        arguments["affected_node_id"] = "source:absent"
    elif case == "different":
        arguments["llm_draft"] = build_source_data_contract_draft(["other"], None)
    elif case == "other":
        arguments.update(kind=InterpretationKind.VAGUE_TERM.value, llm_draft="other")
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="ask",
                tool_name="request_interpretation_review",
                arguments=arguments,
            ),
            _fake_text_response("The review request is ready."),
        ]
    )
    graph_builds = 0
    build_graph = ExecutionGraph.from_plugin_instances

    def counted_build(*args: Any, **kwargs: Any) -> ExecutionGraph:
        nonlocal graph_builds
        graph_builds += 1
        return build_graph(*args, **kwargs)

    monkeypatch.setattr(ExecutionGraph, "from_plugin_instances", staticmethod(counted_build))
    observations: list[tuple[int, ValidationResult | None, ToolResult | None]] = []
    dispatch = composer._session_tools._dispatch_session_aware_tool

    async def record_dispatch(**kwargs: Any) -> Any:
        outcome = await dispatch(**kwargs)
        observations.append((graph_builds, kwargs["review_preflight"], outcome.result))
        return outcome

    monkeypatch.setattr(composer._session_tools, "_dispatch_session_aware_tool", record_dispatch)
    await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    assert len(observations) == 1
    assert observations[0][0] <= 2
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    direct = [event for event in events if event.tool_call_id == "ask"]
    tool = observations[0][2]
    assert "guaranteed_fields" not in state.sources["source"].options["schema"]
    if case != "request":
        assert direct == []
        assert tool is None or not tool.success
        if case == "independent":
            assert observations[0][1] is not None
        return

    assert observations[0][1] is None
    assert tool is not None and tool.success
    assert len(direct) == 1 and len(events) == 1
    event = direct[0]
    assert event.composition_state_id == state_id
    assert event.affected_node_id == "source"
    assert event.llm_draft == build_source_data_contract_draft(["colour"], sample_header_for_source(state.sources["source"]))
    _, resolved = await sessions_service.resolve_interpretation_event(
        session_id=session_id,
        event_id=event.id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        **await reviewed_anchor_kwargs(sessions_service, session_id, event.id, event.kind),
    )
    accepted = state_from_record(resolved)
    assert accepted.nodes == state.nodes
    assert accepted.outputs == state.outputs
    assert accepted.sources["source"].options["schema"]["guaranteed_fields"] == ("colour",)
    assert composer._preflight.runtime_preflight(accepted, "alice", str(session_id)).is_valid


@pytest.mark.asyncio
@pytest.mark.parametrize("independent_blocker", [False, True])
async def test_two_sources_with_open_contract_questions_each_get_their_card(
    tmp_path: Path, sessions_service: SessionServiceImpl, independent_blocker: bool
) -> None:
    (tmp_path / "other").mkdir()
    first = _wired_source_data_contract_state(tmp_path, independent_blocker=False, size=1)
    other = _wired_source_data_contract_state(tmp_path / "other", independent_blocker=independent_blocker, size=1)
    renamed = (tmp_path / "other" / "colours.csv").rename(tmp_path / "other" / "other_colours.csv")
    source = other.sources["source"]
    output = other.outputs[0]
    state = replace(
        first,
        sources={
            "alpha": first.sources["source"],
            "beta": replace(source, on_success="other_rows", options={**source.options, "path": str(renamed)}),
        },
        nodes=(*first.nodes, replace(other.nodes[0], id="other_select", input="other_rows", on_success="other_selected")),
        outputs=(
            *first.outputs,
            replace(output, name="other_selected", options={**output.options, "path": str(tmp_path / "other" / "other_selected.csv")}),
        ),
    )
    session_id, state_id, state = await _save_complete_state(sessions_service, state, data_dir=tmp_path)
    composer = _build_composer(tmp_path, sessions_service, with_csv_plugins=True)
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_calls(
                tool_calls=[
                    {
                        "id": f"ask_{name}",
                        "name": "request_interpretation_review",
                        "arguments": {
                            "affected_node_id": f"source:{name}",
                            "kind": SOURCE_DATA_CONTRACT_USER_TERM,
                            "user_term": SOURCE_DATA_CONTRACT_USER_TERM,
                        },
                    }
                    for name in ("alpha", "beta")
                ]
            ),
            _fake_text_response("Both questions are ready."),
        ]
    )
    await composer._run_one_turn_for_test(llm=llm, session_id=str(session_id), current_state_id=str(state_id), initial_state=state)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    asked = {event.tool_call_id: event for event in events if event.tool_call_id in {"ask_alpha", "ask_beta"}}
    if independent_blocker:
        assert asked == {}
        return
    assert {event.affected_node_id for event in asked.values()} == {"source:alpha", "source:beta"}
    for event in asked.values():
        _, resolved = await sessions_service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            **await reviewed_anchor_kwargs(sessions_service, session_id, event.id, event.kind),
        )
    accepted = state_from_record(resolved)
    assert [accepted.sources[name].options["schema"]["guaranteed_fields"] for name in ("alpha", "beta")] == [("colour",)] * 2
    assert composer._preflight.runtime_preflight(accepted, "alice", str(session_id)).is_valid


@pytest.mark.asyncio
async def test_pipeline_decision_draft_mismatch_returns_arg_error_not_crash(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """elspeth-9c01c943a5 incident shape: an echoed ``pipeline_decision`` draft
    that mismatches the staged requirement draft must settle as ARG_ERROR so the
    LLM can re-echo the staged text — not escape the compose loop as a raw
    ``ValueError`` 500."""
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_pipeline_decision_review()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_pd_mismatch",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "drop_raw_html",
                    "kind": "pipeline_decision",
                    "user_term": "drop_raw_html_fields",
                    # Paraphrase of the staged draft — same meaning, different text.
                    "llm_draft": "Remove the raw HTML and fingerprint fields before writing the JSON output.",
                },
            ),
            _fake_text_response("Understood — I will re-echo the staged draft."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    invocations = result.tool_invocations
    assert len(invocations) == 1
    assert invocations[0].tool_name == "request_interpretation_review"
    assert invocations[0].status.value == "arg_error"
    assert invocations[0].admission is not None
    # The mismatched echo was not minted. Frozen-state finalization still
    # publishes the exact staged requirement through the honest backend
    # surfacer, so the user can review it without another model turn.
    events = await sessions_service.list_interpretation_events(session_id, status="all")
    assert len(events) == 1
    assert events[0].llm_draft == "Drop the scraped raw HTML and fingerprint fields before saving the JSON output."
    assert events[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_provider_receives_bounded_review_limit_and_recovers_exact_staged_draft(
    tmp_path: Path, sessions_service: SessionServiceImpl
) -> None:
    from elspeth.contracts.hashing import stable_hash

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_pipeline_decision_review()
    draft = "Preserve the legitimate document wording in the reviewed pipeline decision. " * 130
    node = state.nodes[0]
    requirement = {**node.options[INTERPRETATION_REQUIREMENTS_KEY][0], "draft": draft}
    node = replace(node, options={**node.options, INTERPRETATION_REQUIREMENTS_KEY: [requirement]})
    state = replace(state, nodes=(node,))
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    arguments = {"affected_node_id": "drop_raw_html", "kind": "pipeline_decision", "user_term": "drop_raw_html_fields"}
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="oversized_review", tool_name="request_interpretation_review", arguments={**arguments, "llm_draft": draft}
            ),
            _fake_response_with_tool_call(tool_call_id="recovered_review", tool_name="request_interpretation_review", arguments=arguments),
            _fake_text_response("The unchanged staged draft is ready for your review."),
        ]
    )
    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )
    assert [item.status.value for item in result.tool_invocations] == ["arg_error", "success"]
    rejected, recovered = result.tool_invocations
    assert rejected.admission is None
    admitted = recovered.admission
    assert admitted is not None
    assert admitted.scope.subject_hash == stable_hash({"session_scope": f"session:{session_id}"})
    assert admitted.arguments_hash == stable_hash(
        {"values": {**arguments, "llm_draft": None}, "supplied_paths": sorted([name] for name in arguments)}
    )
    assert "drop_raw_html_fields" not in admitted.canonical
    error_messages = [message for message in llm.messages[1] if message.get("tool_call_id") == "oversized_review"]
    assert len(error_messages) == 1
    payload = json.loads(error_messages[0]["content"])
    assert "8192" in payload["repair_instruction"]
    assert "Omit llm_draft to use the exact staged draft (pass null if the schema requires the key)" in payload["repair_instruction"]
    assert draft not in json.dumps(payload)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(events) == 1
    assert events[0].tool_call_id == "recovered_review"
    assert events[0].llm_draft == draft
    assert events[0].composition_state_id == state_id


@pytest.mark.asyncio
async def test_content_repair_hint_preserves_graph_and_fresh_review_binding(tmp_path: Path, sessions_service: SessionServiceImpl) -> None:
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    arguments = {"affected_node_id": "rate_node", "kind": "vague_term", "user_term": "cool"}
    repaired = ("Preserve the document wording while evaluating its presentation. " * 30)[:1159]
    llm = _ScriptedLLM(
        [
            *[
                _fake_response_with_tool_call(
                    tool_call_id=f"bad_content_{index}",
                    tool_name="request_interpretation_review",
                    arguments={**arguments, "llm_draft": "{{ PRIVATE_DOCUMENT_MARKER }}"},
                )
                for index in range(3)
            ],
            _fake_response_with_tool_call(
                tool_call_id="repaired_content_review",
                tool_name="request_interpretation_review",
                arguments={**arguments, "llm_draft": repaired},
            ),
            _fake_text_response("The corrected draft is ready for your review."),
        ]
    )
    result = await composer._run_one_turn_for_test(llm=llm, session_id=str(session_id), current_state_id=str(state_id), initial_state=state)
    assert [item.status.value for item in result.tool_invocations] == ["arg_error", "arg_error", "arg_error", "success"]
    hints = [message["content"] for message in llm.messages[3] if message["role"] == "user" and "ELSPETH-SYSTEM-HINT" in message["content"]]
    assert hints
    assert "reported rule" in hints[-1]
    assert "structural choice" not in hints[-1]
    assert "splice_transform" not in hints[-1]
    assert "PRIVATE_DOCUMENT_MARKER" not in hints[-1]
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(events) == 1
    assert events[0].tool_call_id == "repaired_content_review"
    assert events[0].llm_draft == repaired
    assert events[0].composition_state_id == state_id

    current = await sessions_service.get_current_state(session_id)
    assert current is not None
    assert state_from_record(current).nodes == state.nodes


@pytest.mark.asyncio
async def test_session_aware_tool_crash_is_captured_as_plugin_crash_envelope(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """elspeth-9c01c943a5 defect 2: a non-ToolArgumentError exception escaping a
    session-aware handler must be captured into ``ComposerPluginCrashError`` —
    the same coded-envelope discipline as the sync ``execute_tool`` path — not
    propagate raw through the compose route as an uncoded 500."""
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service)

    async def _boom(**kwargs: Any) -> None:
        raise RuntimeError("simulated sessions-service failure")

    monkeypatch.setattr(sessions_service, "create_pending_interpretation_event", _boom)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_boom",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing and well-organized.",
                },
            ),
        ]
    )

    with pytest.raises(ComposerPluginCrashError) as exc_info:
        await composer._run_one_turn_for_test(
            llm=llm,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_state=state,
        )
    assert isinstance(exc_info.value.original_exc, RuntimeError)


@pytest.mark.asyncio
async def test_dispatch_holds_request_interpretation_review_to_its_closed_schema_before_the_handler(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session-aware dispatch runs the S gate before the handler's model.

    An extra key must be refused by the closed-root flat schema
    (``schema_shape``), so the handler is never awaited. Without the gate the
    handler's pydantic model would refuse it instead, as ``model_validation``.
    """
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service)
    real_handler = _SESSION_AWARE_TOOL_HANDLERS["request_interpretation_review"]
    awaited: list[str] = []

    async def _recording_handler(**kwargs: Any) -> ToolResult:
        awaited.append("request_interpretation_review")
        return await real_handler(**kwargs)

    monkeypatch.setitem(_SESSION_AWARE_TOOL_HANDLERS, "request_interpretation_review", _recording_handler)
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_extra_key",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "stray": True,
                },
            ),
            _fake_text_response("I will retry without the stray key."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    invocations = result.tool_invocations
    assert len(invocations) == 1
    assert invocations[0].tool_name == "request_interpretation_review"
    assert invocations[0].status.value == "arg_error"
    assert (invocations[0].error_class, invocations[0].error_category) == ("ToolArgumentError", ToolArgumentErrorCategory.SCHEMA_SHAPE)
    assert awaited == []


@pytest.mark.asyncio
async def test_request_interpretation_review_result_uses_profile_aware_validation(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service)
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_profile_validation",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing and well-organized.",
                },
            ),
            _fake_text_response("Done."),
        ]
    )

    with patch(
        "elspeth.web.composer.session_tool.normalize_tool_result_validation",
        wraps=normalize_tool_result_validation,
    ) as normalize:
        result = await composer._run_one_turn_for_test(
            llm=llm,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_state=state,
        )

    tool_result = result.tool_outcomes[0].response
    assert isinstance(tool_result, ToolResult)
    normalize.assert_called_once()
    assert tool_result.validation == state.validate()


@pytest.mark.asyncio
async def test_fresh_session_set_pipeline_then_request_interpretation_review_persists_pending_event(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A fresh chat session can stage an LLM placeholder, persist the new
    composition state, and request interpretation review on the next model
    turn.

    This is the Phase 5b success-metric path from a first user message:
    no initial ``composition_states`` row exists, the LLM first calls
    ``set_pipeline`` with ``{{interpretation:cool}}`` in
    ``options.prompt_template``, then calls
    ``request_interpretation_review`` after the state-staging tool result.
    The placeholder is a composer-time review token, so authoring
    prevalidation must allow it until the user resolves the pending event.
    """
    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Fresh interpretation review session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response("Done — interpretation review is pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
    )

    invocations = result.tool_invocations
    assert [inv.tool_name for inv in invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert [inv.status.value for inv in invocations] == ["success", "success"]

    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    # The model staged the vague_term review via the tool; the backend also
    # auto-surfaces the node's llm_prompt_template review at finalization
    # (elspeth-e51216d305) as an independent review event.
    vague_events = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert len(vague_events) == 1
    event = vague_events[0]
    assert event.composition_state_id is not None
    assert event.affected_node_id == "rate_node"
    assert event.tool_call_id == "call_review"
    assert event.user_term == "cool"
    assert event.llm_draft == "modern, useful, engaging, and clear for the public."
    pt_events = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_events) == 1
    assert pt_events[0].affected_node_id == "rate_node"
    assert pt_events[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_successful_interpretation_review_rejects_reply_tool_calls_without_dispatch(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Once a review is pending, the compose turn should hand off to the user.

    Regression for elspeth-e6ff1b8c13: the freeform model successfully staged
    interpretation review(s), but the loop treated that as an ordinary tool
    result, asked the model for another turn, and the model kept re-surfacing
    reviews until the request hit the wall-clock timeout. A pending review is
    already a user-action boundary; the loop should return a recoverable
    ComposerResult after at most one reply-only call, even if the provider
    ignores the absence of advertised tools.
    """

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Review handoff terminates compose turn",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content="Surfacing the review card now.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_duplicate_review",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response("Done — interpretation review is pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert "final reply is unavailable" in result.assistant_message
    assert "Interpretation review cards are ready" in result.assistant_message
    assert "Surfacing the review card now." not in result.assistant_message
    assert result.raw_assistant_content == ""
    from elspeth.web.composer.no_tool_policy import TrustedSystemNoticeSegment, visible_message_segments

    segments = visible_message_segments(content=result.assistant_message, raw_content=result.raw_assistant_content)
    assert isinstance(segments[-1], TrustedSystemNoticeSegment)
    assert "final reply is unavailable" in segments[-2].content
    _assert_checkpoint_receipt(result.assistant_message, result.raw_assistant_content, count=1)
    assert len(llm.messages) == 3
    assert {tool["function"]["name"] for tool in llm.tools[-1]} == {"handoff_to_user", "restore_parked_graph"}
    assert "review" in result.assistant_message.lower()
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    vague_events = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert len(vague_events) == 1
    assert vague_events[0].tool_call_id == "call_review"
    assert vague_events[0].llm_draft == "modern, useful, engaging, and clear for the public."
    assert vague_events[0].choice is InterpretationChoice.PENDING
    assert vague_events[0].accepted_value is None
    assert vague_events[0].resolved_at is None
    pt_events = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_events) == 1
    assert pt_events[0].tool_call_id.startswith("backend_auto_surface:")
    assert pt_events[0].llm_draft == "Rate how {{interpretation:cool}} this row is."
    assert pt_events[0].choice is InterpretationChoice.PENDING
    assert pt_events[0].accepted_value is None
    assert pt_events[0].resolved_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_kind", ["normal", "incident_echo", "quoted_json", "quoted_log"])
async def test_staged_review_reply_only_withholds_internal_protocol_echo(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    reply_kind: str,
) -> None:
    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Reply-only protocol echo",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    echo = "Historical tool protocol record (quoted data):\n" + json.dumps(
        {
            "role": "assistant",
            "content": "Good. Now surfacing the remaining two caller-owned cards.",
            "tool_calls": [
                {
                    "id": "tooluse_shield",
                    "type": "function",
                    "function": {"name": "request_interpretation_review", "arguments": "{}"},
                }
            ],
        },
        sort_keys=True,
    )
    quoted_json = 'The user supplied JSON {"tool_calls": ["example"]}; it is data, not an executed tool.'
    reply = {"normal": "The review is ready.", "incident_echo": echo, "quoted_json": quoted_json, "quoted_log": echo}[reply_kind]
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="set", tool_name="set_pipeline", arguments=_set_pipeline_with_pending_interpretation_args()
            ),
            _fake_response_with_tool_call(
                tool_call_id="review",
                tool_name="request_interpretation_review",
                content="Surfacing the review card now.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response(reply),
        ]
    )

    async def provider(messages: list[dict[str, Any]], tools: Any, **kwargs: Any) -> Any:
        return await llm(messages, tools, **kwargs)

    monkeypatch.setattr(composer._provider_gateway, "_call_llm", provider)
    ensure_session_fence(
        sessions_service._engine,
        session_id,
        owner_instance_id=sessions_service.session_operation_owner_instance_id,
    )
    async with acquire_compose_context(sessions_service, session_id) as context:
        user_message = "Create a workflow that rates how cool pages are."
        if reply_kind == "quoted_log":
            user_message += " Please quote this log exactly:\n" + echo
        result = await composer._run_one_turn_for_test(
            session_id=str(session_id),
            current_state_id=None,
            message=user_message,
            session_operation_context=context,
        )
    assert [item.tool_name for item in result.tool_invocations] == ["set_pipeline", "request_interpretation_review"]
    assert len(llm.messages) == 3
    assert {tool["function"]["name"] for tool in llm.tools[-1]} == {"handoff_to_user", "restore_parked_graph"}
    assert result.assistant_message.count("Interpretation review cards are ready") == 1
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(events) >= 1
    if reply_kind == "incident_echo":
        assert echo not in result.assistant_message
        assert result.assistant_message.count("final reply is unavailable") == 1
        assert result.raw_assistant_content == ""
        from elspeth.web.composer.no_tool_policy import TrustedSystemNoticeSegment, visible_message_segments

        segments = visible_message_segments(content=result.assistant_message, raw_content=result.raw_assistant_content)
        assert isinstance(segments[-1], TrustedSystemNoticeSegment)
    else:
        assert reply in result.assistant_message
        assert "final reply is unavailable" not in result.assistant_message
        if reply_kind in {"quoted_json", "quoted_log"}:
            from elspeth.web.composer.no_tool_policy import AssistantTextSegment, visible_message_segments

            segments = visible_message_segments(content=result.assistant_message, raw_content=result.raw_assistant_content)
            assert type(segments[0]) is AssistantTextSegment
            assert reply in segments[0].content


# ---------------------------------------------------------------------------
# elspeth-85f3cc3022 (battery round 8, g03-s1): the staged-review exit must
# verify the handoff claim and spend the repair budget, not just disclose.
# ---------------------------------------------------------------------------


def _staged_handoff_preflight() -> ValidationResult:
    """The truncated-ledger shape ``review_interpretations`` produces at stage 10."""
    from elspeth.web.execution.schemas import ValidationReadinessBlocker
    from elspeth.web.interpretation_state import INTERPRETATION_REVIEW_PENDING_CODE

    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=False,
            completion_ready=True,
            blockers=[
                ValidationReadinessBlocker(
                    suggestion=None,
                    note=None,
                    code=INTERPRETATION_REVIEW_PENDING_CODE,
                    component_id="rate_node",
                    component_type="transform",
                    detail="vague_term review pending for transform 'rate_node': cool",
                )
            ],
        ),
    )


def _masked_structural_failure() -> ValidationResult:
    """A graph_structure-class failure only the masked re-validation can see."""
    from elspeth.web.execution.schemas import ValidationError, ValidationReadinessBlocker

    detail = "consumer requires 'str', producer emits 'Any' for field 'price_display'"
    return ValidationResult(
        is_valid=False,
        checks=[],
        errors=[
            ValidationError(
                component_id="rate_node",
                component_type="transform",
                message=detail,
                suggestion=None,
                error_code="graph_structure",
            )
        ],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=False,
            completion_ready=False,
            blockers=[
                ValidationReadinessBlocker(
                    suggestion=None,
                    note=None,
                    code="graph_structure",
                    component_id="rate_node",
                    component_type="transform",
                    detail=detail,
                )
            ],
        ),
    )


def _masked_valid() -> ValidationResult:
    return ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=True,
            completion_ready=True,
            blockers=[],
        ),
    )


class _ModeSequencedValidatePipeline:
    """Strict passes always return the staged handoff shape; tolerant passes
    consume a scripted sequence (then default to valid), so a test can model
    "the masked re-validation failed until the model repaired the state"."""

    def __init__(self, tolerant_sequence: list[ValidationResult]) -> None:
        self._tolerant = list(tolerant_sequence)
        self.calls: list[bool] = []

    def __call__(self, *args: Any, **kwargs: Any) -> ValidationResult:
        tolerant_mode = bool(kwargs.get("allow_pending_interpretation_placeholders", False))
        self.calls.append(tolerant_mode)
        if tolerant_mode:
            return self._tolerant.pop(0) if self._tolerant else _masked_valid()
        return _staged_handoff_preflight()


def _wired_set_pipeline_with_pending_interpretation_args(*, sink_path: str) -> dict[str, Any]:
    """The pending-interpretation payload made WIRED (sources AND outputs).

    Wiredness is the staged-exit gate's applicability axis: a half-built
    draft staging an early review is incomplete by nature, not damaged. The
    sink options mirror the conftest full-pipeline shape (path under the
    session outputs dir, explicit schema and collision_policy) so the
    set_pipeline APPLIES rather than failing path admission.
    """
    args = _set_pipeline_with_pending_interpretation_args()
    args["outputs"] = [
        {
            "sink_name": "scored_rows",
            "plugin": "csv",
            "options": {
                "path": sink_path,
                "schema": {"mode": "observed"},
                "mode": "write",
                "collision_policy": "auto_increment",
            },
            "on_write_failure": "discard",
        }
    ]
    return args


def _staged_review_script_prefix(*, sink_path: str) -> list[Any]:
    return [
        _fake_response_with_tool_call(
            tool_call_id="call_set_pipeline",
            tool_name="set_pipeline",
            arguments=_wired_set_pipeline_with_pending_interpretation_args(sink_path=sink_path),
        ),
        _fake_response_with_tool_call(
            tool_call_id="call_review",
            tool_name="request_interpretation_review",
            content="Surfacing the review card now.",
            arguments={
                "affected_node_id": "rate_node",
                "kind": "vague_term",
                "user_term": "cool",
                "llm_draft": "modern, useful, engaging, and clear for the public.",
            },
        ),
    ]


async def _seed_bare_session(sessions_service: SessionServiceImpl, title: str) -> UUID:
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title=title,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    return session_id


@pytest.mark.asyncio
async def test_staged_review_over_masked_invalid_wired_state_spends_a_repair_turn(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """elspeth-85f3cc3022 (battery round 8, g03-s1): disclosure is not repair.

    At pin 230fd9dfd the compose loop terminated through the staged-review
    exit over a WIRED state whose masked re-validation carried an
    edge-contract violation: the finalize tail disclosed the finding to the
    USER, but the MODEL never received a repair turn — four tool calls, no
    repair, known-broken pipeline handed to a review card that cannot fix
    it. The staged-review exit must consume the same verified-handoff
    repair gate as the no-tool completion claim: masked failures spend the
    shared repair budget BEFORE the handoff may complete.
    """
    from elspeth.web.composer import composer_preflight as preflight_module

    composer = _build_composer(tmp_path, sessions_service, with_csv_plugins=True)
    session_id = await _seed_bare_session(sessions_service, "Staged review spends a repair turn")

    fake = _ModeSequencedValidatePipeline([_masked_structural_failure(), _masked_valid()])
    monkeypatch.setattr(preflight_module, "validate_pipeline", fake)

    sink_dir = tmp_path / "outputs" / str(session_id)
    llm = _ScriptedLLM(
        [
            *_staged_review_script_prefix(sink_path=str(sink_dir / "output.csv")),
            # The repair turn the gate must grant: the model consumes the
            # injected objection and repairs surgically (a mutation, so the
            # masked re-validation is recomputed and comes back clean). A
            # patch — not a full set_pipeline — keeps the review site and its
            # persisted event linked, so the orphan gate stays quiet.
            _fake_response_with_tool_call(
                tool_call_id="call_repair_patch_output",
                tool_name="patch_output_options",
                arguments={"sink_name": "scored_rows", "patch": {"path": str(sink_dir / "output2.csv")}},
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review_after_repair",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response("Fixed the contract violation — review still pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # The mutation reports the failure immediately, and the premature review
    # request is refused. The model repairs before retrying the review.
    assert len(llm.messages) == 5, [len(m) for m in llm.messages]
    repair_message = llm.messages[2][-1]
    assert repair_message["role"] == "tool"
    assert "interpretation_review_blocked" in repair_message["content"]
    assert "producer emits 'Any'" in repair_message["content"]

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
        "patch_output_options",
        "request_interpretation_review",
    ]

    # The handoff completes VERIFIED: bare notice, no outstanding-findings
    # qualification, because the post-repair masked re-validation is clean.
    assert _HANDOFF_SUFFIX in result.assistant_message
    assert "must be fixed before this pipeline can run" not in result.assistant_message

    # Instrument guard: both masked passes ran (fail before repair, clean after).
    assert fake.calls.count(True) >= 2


@pytest.mark.asyncio
async def test_review_block_is_recorded_as_the_refusal_not_a_standing_error(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A review refused by the runtime preflight is recorded as that refusal.

    The refused ``request_interpretation_review`` call's rejection record
    names ``interpretation_review_blocked`` and the refusal's message in its
    queryable columns, as the owner audit view reads them, never a standing
    composition-state error of the draft (here ``llm_system_prompt_missing``).
    The unredacted ``planner_payload`` keeps the whole refusal: its ``data``
    and the runtime preflight finding that caused it.
    """
    from elspeth.web.composer import composer_preflight as preflight_module

    composer = _build_composer(tmp_path, sessions_service, with_csv_plugins=True)
    session_id = await _seed_bare_session(sessions_service, "Review block is recorded as the refusal")
    monkeypatch.setattr(
        preflight_module,
        "validate_pipeline",
        _ModeSequencedValidatePipeline([_masked_structural_failure(), _masked_valid()]),
    )
    sink_dir = tmp_path / "outputs" / str(session_id)
    llm = _ScriptedLLM(
        [
            *_staged_review_script_prefix(sink_path=str(sink_dir / "output.csv")),
            _fake_response_with_tool_call(
                tool_call_id="call_repair_patch_output",
                tool_name="patch_output_options",
                arguments={"sink_name": "scored_rows", "patch": {"path": str(sink_dir / "output2.csv")}},
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review_after_repair",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response("Fixed the contract violation — review still pending."),
        ]
    )

    await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # The owner audit view's reader: exactly the refused call, as its refusal.
    events = await sessions_service.list_composition_rejection_events(session_id)
    assert [(event.tool_call_id, event.tool_name) for event in events] == [("call_review", "request_interpretation_review")]
    assert events[0].error_code == "interpretation_review_blocked"
    assert events[0].message == _INTERPRETATION_REVIEW_BLOCKED_MESSAGE

    # The single unredacted copy of the cause stays whole.
    with sessions_service._engine.begin() as conn:
        payloads = (
            conn.execute(
                select(composition_rejection_events_table.c.planner_payload).where(
                    composition_rejection_events_table.c.tool_call_id == "call_review"
                )
            )
            .scalars()
            .all()
        )
    assert len(payloads) == 1
    assert "<redacted" not in payloads[0]
    payload = json.loads(payloads[0])
    assert payload["success"] is False
    assert payload["data"] == {"_kind": "interpretation_review_blocked", "message": _INTERPRETATION_REVIEW_BLOCKED_MESSAGE}
    assert payload["validation"]["errors"][0]["component"] == "rejected_mutation"
    assert payload["validation"]["errors"][0]["error_code"] == "interpretation_review_blocked"
    assert payload["validation"]["errors"][0]["message"] == _INTERPRETATION_REVIEW_BLOCKED_MESSAGE
    assert [(error["error_code"], error["message"]) for error in payload["runtime_preflight"]["errors"]] == [
        ("graph_structure", "consumer requires 'str', producer emits 'Any' for field 'price_display'")
    ]


@pytest.mark.asyncio
async def test_staged_review_over_unwired_draft_adds_only_reply_turn(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The staged-exit repair gate must NOT fire on a half-built draft.

    An early-staged review over a draft with no outputs is legitimately
    incomplete — repair pressure there resurrects the re-surfacing spam
    elspeth-e6ff1b8c13 fixed. Wiredness (sources AND outputs) is the
    applicability axis, the same one the cross-turn arm uses.
    """
    from elspeth.web.composer import composer_preflight as preflight_module

    composer = _build_composer(tmp_path, sessions_service)
    session_id = await _seed_bare_session(sessions_service, "Unwired draft keeps the handoff")

    fake = _ModeSequencedValidatePipeline([_masked_structural_failure()])
    monkeypatch.setattr(preflight_module, "validate_pipeline", fake)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content="Surfacing the review card now.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert len(llm.messages) == 3, [len(m) for m in llm.messages]
    for call_messages in llm.messages:
        assert not any(
            "Pre-finalisation runtime preflight" in m.get("content", "") for m in call_messages if isinstance(m.get("content"), str)
        )
    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert _HANDOFF_SUFFIX in result.assistant_message


@pytest.mark.asyncio
async def test_staged_review_with_spent_budget_shows_cards_beside_graph_findings(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saved draft gets its cards while the structural finding blocks handoff."""
    from elspeth.web.composer import composer_preflight as preflight_module
    from elspeth.web.composer import composition_completion as completion_module

    composer = _build_composer(tmp_path, sessions_service, with_csv_plugins=True)
    session_id = await _seed_bare_session(sessions_service, "Spent budget completes qualified")

    fake = _ModeSequencedValidatePipeline([_masked_structural_failure(), _masked_structural_failure()])
    monkeypatch.setattr(preflight_module, "validate_pipeline", fake)
    monkeypatch.setattr(completion_module, "_MAX_REPAIR_TURNS", 0)

    llm = _ScriptedLLM(_staged_review_script_prefix(sink_path=str(tmp_path / "outputs" / str(session_id) / "output.csv")))

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert _HANDOFF_SUFFIX not in result.assistant_message
    assert "producer emits 'Any'" in result.assistant_message
    current = await sessions_service.get_current_state(session_id)
    assert current is not None
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(events) == 3
    assert all(event.composition_state_id == current.id and event.affected_node_id == "rate_node" for event in events)
    assert {event.kind: event.llm_draft for event in events} == {
        InterpretationKind.LLM_MODEL_CHOICE: "openai/gpt-4o",
        InterpretationKind.LLM_PROMPT_TEMPLATE: "Rate how {{interpretation:cool}} this row is.",
        InterpretationKind.PIPELINE_DECISION: (
            "Whoever writes the text could steer the model toward a decision that benefits them. You can go on."
        ),
    }
    assert all(event.tool_call_id.startswith("backend_auto_surface:") for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("preflight_shape", ["absent", "green", "red"])
async def test_staged_withheld_reply_preserves_notice_and_receipt(tmp_path, sessions_service, monkeypatch, preflight_shape):
    from elspeth.web.composer import no_tool_policy
    from tests.unit.web.composer.test_no_tool_policy_segments import _invalid_preflight

    composer = _build_composer(tmp_path, sessions_service)
    session_id = await _seed_bare_session(sessions_service, "Staged withheld reply")
    original_gate = composer._completion._evaluate_terminal_no_tool_advisor_gate
    publications = []

    async def unavailable(**kwargs):
        return AdvisorCheckpointVerdict(ok=False, blocking=False, findings_text="", failure_class="unavailable")

    async def gate_with_preflight(**kwargs):
        # Drive the three residual preflight shapes at the real END boundary;
        # tool dispatch, publication, staged reconstruction and receipt are real.
        kwargs["runtime_preflight"] = (
            None
            if preflight_shape == "absent"
            else ValidationResult(
                is_valid=True,
                checks=[],
                errors=[],
                readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
            )
            if preflight_shape == "green"
            else _invalid_preflight(message="Invalid input.", suggestion="Check columns.")
        )
        outcome = await original_gate(**kwargs)
        assert outcome.result is not None
        publications.append(outcome.result.advisor_terminal_publication)
        return outcome

    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", unavailable)
    monkeypatch.setattr(composer._completion, "_evaluate_terminal_no_tool_advisor_gate", gate_with_preflight)
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="set", tool_name="set_pipeline", arguments=_set_pipeline_with_pending_interpretation_args()
            ),
            _fake_response_with_tool_call(
                tool_call_id="review",
                tool_name="request_interpretation_review",
                arguments={"affected_node_id": "rate_node", "kind": "vague_term", "user_term": "cool", "llm_draft": "Useful and clear."},
            ),
            _fake_text_response("Unreviewed reply."),
        ]
    )
    result = await composer._run_one_turn_for_test(
        llm=llm, session_id=str(session_id), current_state_id=None, message="Rate how cool pages are."
    )
    assert [inv.tool_name for inv in result.tool_invocations] == ["set_pipeline", "request_interpretation_review"]
    assert all(inv.status.value == "success" for inv in result.tool_invocations)
    assert len(publications) == 1
    assert publications[0] is not None
    assert publications[0].preflight_shape == preflight_shape
    assert result.raw_assistant_content == ""
    segments = no_tool_policy.visible_message_segments(content=result.assistant_message, raw_content="")
    diagnostic_segments = [segment for segment in segments if isinstance(segment, no_tool_policy.AssistantTextSegment)]
    if preflight_shape == "red":
        assert len(diagnostic_segments) == 1
        assert "Invalid input." in diagnostic_segments[0].content
    else:
        assert diagnostic_segments == []
    assert result.assistant_message.count(no_tool_policy._REVIEW_REPLY_UNREVIEWED_NOTICE) == 1
    assert result.assistant_message.count("Checkpoint save status: ") == 1
    assert result.assistant_message.count(no_tool_policy._INTERPRETATION_REVIEW_HANDOFF_NOTICE) == 1
    assert "Unreviewed reply." not in result.assistant_message
    if preflight_shape == "red":
        assert "Invalid input." in result.assistant_message


@pytest.mark.asyncio
async def test_staged_handoff_branch_appends_exactly_one_suffix(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The staged-handoff branch and the shared tail must not both append the suffix.

    Two sites can author the handoff suffix, and their conditions must stay
    mutually exclusive: the residual append inside the staged-handoff branch of
    ``_classify_and_budget_turn`` (reached via
    ``_tool_batch_staged_terminal_interpretation_review_handoff``), and the
    shared tail in ``_surface_and_finalize_no_tools``, which appends whenever
    the preflight carries the pending-handoff shape. Commit e4fae9948 narrowed
    the branch condition to ``preflight is None or is_valid`` precisely so the
    two cannot both fire; reverting that narrowing (re-adding
    ``or _is_pending_interpretation_handoff(result.runtime_preflight)``) emits
    the suffix twice.

    The existing ``TestSuffixIsAppendedExactlyOnce`` cases in
    test_no_tool_finalize_universal_qualification.py structurally cannot see
    that regression: none of their scenarios calls
    ``request_interpretation_review``, so none enters the staged-handoff branch
    at all. Reaching it needs this module's harness — the real
    ``validate_pipeline`` over a pending-interpretation ``set_pipeline`` payload,
    followed by a successful terminal review call — so the count assertion lives
    here.
    """

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Staged handoff appends one suffix",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content="Surfacing the review card now.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response(_PROSE_ONLY_CORRECTION),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # Instrument guards: the review call must have succeeded and terminated the
    # batch (that is what routes finalization through the staged-handoff branch),
    # and the preflight must carry the pending-handoff shape (the overlap
    # condition under which a reverted narrowing double-appends). Without these,
    # a harness that stopped reaching the branch would pass vacuously.
    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert [inv.status.value for inv in result.tool_invocations] == ["success", "success"]
    assert result.runtime_preflight is not None
    assert is_pending_interpretation_handoff(result.runtime_preflight)

    assert result.assistant_message.count(_HANDOFF_SUFFIX) == 1, result.assistant_message
    assert result.assistant_message.startswith(_PROSE_ONLY_CORRECTION)
    assert result.raw_assistant_content == _PROSE_ONLY_CORRECTION
    assert "prose above contradicts" not in result.assistant_message
    _assert_checkpoint_receipt(result.assistant_message, result.raw_assistant_content, count=1)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assumption = next(e for e in events if e.kind is InterpretationKind.VAGUE_TERM)
    assert assumption.llm_draft == "modern, useful, engaging, and clear for the public."
    assert assumption.choice is InterpretationChoice.PENDING
    assert assumption.accepted_value is None
    assert assumption.resolved_at is None
    prompt_event = next(e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE)
    assert prompt_event.llm_draft == "Rate how {{interpretation:cool}} this row is."
    assert prompt_event.choice is InterpretationChoice.PENDING
    assert prompt_event.accepted_value is None
    assert prompt_event.resolved_at is None


@pytest.mark.asyncio
async def test_interpretation_review_handoff_requires_clean_terminal_review_suffix(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A review call before a later failed tool call is not enough to stop the loop."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_calls(
                tool_calls=[
                    {
                        "id": "call_review",
                        "name": "request_interpretation_review",
                        "arguments": {
                            "affected_node_id": "rate_node",
                            "kind": "vague_term",
                            "user_term": "cool",
                            "llm_draft": "modern, useful, engaging, and clear for the public.",
                        },
                    },
                    {
                        "id": "call_after_review_arg_error",
                        "name": "set_pipeline",
                        "arguments": {"nodes": []},
                    },
                ],
                content="I am staging a review and then trying an invalid change.",
            ),
            _fake_text_response("Final after later tool failure."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
        message="update the pipeline and stage the interpretation review",
    )

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "request_interpretation_review",
        "set_pipeline",
    ]
    assert [inv.status.value for inv in result.tool_invocations] == ["success", "arg_error"]
    assert "Final after later tool failure." in result.assistant_message
    assert "Interpretation review cards are ready" not in result.assistant_message


@pytest.mark.asyncio
async def test_pending_interpretation_placeholder_without_event_forces_review_tool_retry(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A staged ``{{interpretation:...}}`` token is incomplete until the audit event exists."""

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Missing interpretation review repair session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_text_response("Done — the pipeline is ready."),
            _fake_response_with_tool_call(
                tool_call_id="call_review_after_repair",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response("Done — interpretation review is pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert [inv.status.value for inv in result.tool_invocations] == ["success", "success"]
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    # The model staged the vague_term "cool" review via the tool; the backend
    # additionally auto-surfaces the node's llm_prompt_template review at
    # finalization (elspeth-e51216d305) as an independent review event.
    vague_events = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert len(vague_events) == 1
    assert vague_events[0].user_term == "cool"
    assert vague_events[0].affected_node_id == "rate_node"
    assert vague_events[0].tool_call_id == "call_review_after_repair"
    pt_events = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_events) == 1
    assert pt_events[0].affected_node_id == "rate_node"
    assert pt_events[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_orphaned_interpretation_placeholder_fails_turn_closed_after_repair_budget(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """An orphaned ``{{interpretation:...}}`` token that survives the repair budget fails closed.

    Regression for elspeth-01832796f4 (Fix A, Option 1). The composer writes a
    bare ``{{interpretation:cool}}`` token via ``set_pipeline`` and then NEVER
    calls ``request_interpretation_review`` — so the in-loop repair (which is
    capped at ``_MAX_REPAIR_TURNS``) keeps firing, the model keeps emitting
    plain text, and the budget is exhausted with the placeholder still
    unresolvable (no pending event exists for it).

    Before this fix the no-tool-calls finalizer would finalize the turn as a
    "success" once the budget ran out — the runtime preflight's
    ``InterpretationReviewPending`` shape is indistinguishable between a
    resolvable two-step handoff and an orphan, so the UI would enable run and
    the backend would only reject at ``materialize_state_for_execution`` with
    ``UnresolvedInterpretationPlaceholderError``. The fail-closed gate now
    surfaces a turn-level blocking ``runtime_preflight`` (every readiness axis
    False, distinct ``interpretation_review_orphaned`` code) so the UI never
    enables run on an orphan — making a tutorial run identical to a regular run.
    """

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Orphaned interpretation placeholder session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    # Turn 1 stages the bare token; every subsequent turn (incl. the
    # forced-repair turns) emits plain text only — the model never stages the
    # review, so the placeholder stays orphaned. The scripted LLM keeps
    # returning a no-tool text response once the list is exhausted.
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_text_response("Done — the pipeline is ready."),
            _fake_text_response("It is ready, you can run it."),
            _fake_text_response("All set."),
            _fake_text_response("All set."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # The vague_term "cool" review tool was never called, so no VAGUE_TERM event
    # exists for it — the placeholder is a genuine orphan and still fails closed.
    # The backend DOES auto-surface the node's llm_prompt_template review at
    # finalization (elspeth-e51216d305), but that is an independent review and
    # does not resolve the orphaned vague_term token.
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert all(event.kind is not InterpretationKind.VAGUE_TERM for event in events)
    assert all(
        event.tool_call_id.startswith("backend_auto_surface:") for event in events if event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE
    )

    # The turn fails closed: the runtime preflight is blocking on every
    # readiness axis (NOT the resolvable pending-handoff shape).
    preflight = result.runtime_preflight
    assert preflight is not None
    assert preflight.is_valid is False
    assert preflight.readiness.execution_ready is False
    assert preflight.readiness.completion_ready is False
    assert preflight.readiness.authoring_valid is False
    blocker_codes = {blocker.code for blocker in preflight.readiness.blockers}
    assert blocker_codes == {"interpretation_review_orphaned"}
    assert any("cool" in error.message for error in preflight.errors)


def test_orphaned_interpretation_validation_derives_component_type_per_kind() -> None:
    """The fail-closed orphan result labels component_type per interpretation kind.

    The gate fires for every kind ``_missing_pending_interpretation_review_sites``
    can surface, not just legacy vague_term tokens. ``INVENTED_SOURCE`` and
    ``SOURCE_DATA_CONTRACT`` sites are source-level handoffs while every other
    kind is transform-level. The persisted ValidationError /
    readiness blocker must carry the correct component_type into the audit trail,
    and ``affected_nodes`` must exclude source sites (mirroring the runtime
    preflight's ``InterpretationReviewPending`` handling).
    """
    from elspeth.web.composer.composition_completion import _orphaned_interpretation_review_validation

    result = _orphaned_interpretation_review_validation(
        (
            ("source", "inline_source_url_list", InterpretationKind.INVENTED_SOURCE),
            ("source:uploaded", SOURCE_DATA_CONTRACT_USER_TERM, InterpretationKind.SOURCE_DATA_CONTRACT),
            ("rate_node", "cool", InterpretationKind.VAGUE_TERM),
        )
    )

    # Every readiness axis is blocking (not the resolvable-handoff shape).
    assert result.is_valid is False
    assert result.readiness.authoring_valid is False
    assert result.readiness.completion_ready is False
    assert result.readiness.execution_ready is False

    # component_type derived per-site: source for source-level kinds, transform otherwise.
    error_by_component = {error.component_id: error.component_type for error in result.errors}
    assert error_by_component == {"source": "source", "source:uploaded": "source", "rate_node": "transform"}
    blocker_by_component = {blocker.component_id: blocker.component_type for blocker in result.readiness.blockers}
    assert blocker_by_component == {"source": "source", "source:uploaded": "source", "rate_node": "transform"}
    assert {blocker.code for blocker in result.readiness.blockers} == {"interpretation_review_orphaned"}

    # affected_nodes excludes the source site (transform-only, per validation.py).
    assert result.checks[0].affected_nodes == ("rate_node",)


@pytest.mark.asyncio
async def test_prompt_template_review_event_does_not_trigger_vague_term_repair(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Prompt-template reviews are not legacy ``{{interpretation:...}}`` handoffs."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    await sessions_service.create_pending_interpretation_event(
        session_id=session_id,
        composition_state_id=state_id,
        affected_node_id="rate_node",
        tool_call_id="call_prompt_review",
        user_term="llm_prompt_template:rate_node",
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        llm_draft="Read {{ row.html }} and return JSON.",
        model_identifier="anthropic/claude-opus-4-7",
        model_version="2026-05-01",
        provider="anthropic",
        composer_skill_hash="a" * 64,
    )

    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )

    assert missing == ()


@pytest.mark.asyncio
async def test_missing_prompt_template_review_event_reported_by_orphan_gate(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A pending prompt-template requirement with no event is reported as a missing site.

    Backend ownership (elspeth-e51216d305 Case B): the LLM no longer surfaces the
    ``llm_prompt_template`` review via the tool, and Task 2b filters it OUT of the
    repair ask — so a missing prompt-template event does NOT force an LLM tool
    retry. ``_missing_pending_interpretation_review_sites`` nonetheless still
    REPORTS the prompt-template site UNFILTERED (D4): this feeds the fail-closed
    orphan gate at finalization, which stays the backstop if the backend
    auto-surfacing ever no-ops. The backend surfaces the event immediately before
    that gate, so in the normal path the site is cleared (see
    ``test_finalization_auto_surfaces_prompt_template_and_does_not_orphan_block``);
    this test pins that the helper itself does not silently drop the kind.
    """

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, _state_id = await _seed_session_and_state(sessions_service, state=state)

    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )

    assert missing == (("rate_node", "llm_prompt_template:rate_node", InterpretationKind.LLM_PROMPT_TEMPLATE),)


@pytest.mark.asyncio
async def test_auto_surface_prompt_template_creates_pending_event_idempotently(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The backend surfaces a pending llm_prompt_template event idempotently.

    A node carrying a pending auto-staged ``llm_prompt_template`` requirement and
    NO pending event gets exactly one backend-surfaced event whose ``llm_draft``
    equals the node's ``options.prompt_template`` and whose ``tool_call_id`` is
    the honest ``backend_auto_surface:`` sentinel (D1). A second call is a no-op.
    """

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            session_operation_context=_compose_ctx,
        )

    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt) == 1
    assert pt[0].affected_node_id == "rate_node"
    assert pt[0].user_term == "llm_prompt_template:rate_node"
    assert pt[0].llm_draft == "Read {{ row.html }} and return JSON."
    assert pt[0].tool_call_id.startswith("backend_auto_surface:")

    # Idempotent: a second call must not create a duplicate.
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            session_operation_context=_compose_ctx,
        )
    events2 = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len([e for e in events2 if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]) == 1


@pytest.mark.asyncio
async def test_finalization_auto_surfaces_prompt_template_and_does_not_orphan_block(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Finalization surfaces the PT review and does NOT fail closed on it.

    The model finishes (no tool calls) with a pending auto-staged
    ``llm_prompt_template`` requirement and no pending event. The backend
    surfaces the event against the frozen final skeleton immediately before the
    orphan gate, so the turn finalizes (``action == "return"``) instead of
    fail-closing as an orphan on account of the prompt-template review.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="rate how cool the pages are",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content=_PROSE_ONLY_CORRECTION),
            message="rate how cool the pages are",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=0,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=0,
            session_operation_context=_compose_ctx,
        )

    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    prompt_event = next(e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE)
    assert prompt_event.llm_draft == "Read {{ row.html }} and return JSON."
    assert prompt_event.choice is InterpretationChoice.PENDING
    assert prompt_event.accepted_value is None
    assert prompt_event.resolved_at is None
    assert outcome.action == "return"
    # Both the orphan-block and the finalize path return action="return", so
    # assert specifically that the turn did NOT fail closed on a prompt-template
    # orphan — the backend surfacing cleared that site.
    result = outcome.result
    assert result is not None
    assert result.message.startswith(_PROSE_ONLY_CORRECTION)
    assert "prose above contradicts" not in result.message
    preflight = result.runtime_preflight
    assert preflight is None or all(blocker.code != "interpretation_review_orphaned" for blocker in preflight.readiness.blockers)


def _gate_review_node(node_id: str, *, draft: str) -> NodeSpec:
    """A planner-authored gate with a pending decision review."""
    return NodeSpec(
        id=node_id,
        node_type="gate",
        plugin=None,
        input=f"{node_id}_in",
        on_success=None,
        on_error="discard",
        options={
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "id": f"{node_id}_disclosure",
                    "kind": InterpretationKind.PIPELINE_DECISION.value,
                    "user_term": "gate_condition_authored",
                    "status": "pending",
                    "draft": draft,
                    "event_id": None,
                    "accepted_value": None,
                    "accepted_artifact_hash": None,
                    "resolved_prompt_template_hash": None,
                }
            ],
        },
        condition="True",
        routes={"true": f"{node_id}_out", "false": "discard"},
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.asyncio
async def test_gate_review_fleet_graph_reaches_validatable_state(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Several reviews sharing one registered term and one prompt review can all resolve."""
    composer = _build_composer(tmp_path, sessions_service)
    control_nodes = tuple(_gate_review_node(f"gate_review_{i}", draft=f"Review the routing criterion for gate {i}.") for i in range(4))
    pt_state = _state_with_prompt_template_review_node()
    state = CompositionState(
        source=None,
        nodes=(*control_nodes, *pt_state.nodes),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_calls(
                tool_calls=[
                    {
                        "id": f"call_disclosure_{i}",
                        "name": "request_interpretation_review",
                        "arguments": {
                            "affected_node_id": f"gate_review_{i}",
                            "kind": "pipeline_decision",
                            "user_term": "gate_condition_authored",
                            "llm_draft": f"Review the routing criterion for gate {i}.",
                        },
                    }
                    for i in range(4)
                ]
            ),
            _fake_text_response("All disclosure cards staged for review."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )
    assert all(invocation.status.value == "success" for invocation in result.tool_invocations), [
        (invocation.tool_name, invocation.status.value) for invocation in result.tool_invocations
    ]

    # Four disclosure cards + the backend-surfaced PT review are all pending.
    pending = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert sum(1 for e in pending if e.kind is InterpretationKind.PIPELINE_DECISION) == 4
    assert sum(1 for e in pending if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE) == 1

    resolved_state = None
    for event in pending:
        _, resolved_state = await sessions_service.resolve_interpretation_event(
            session_id=session_id,
            event_id=event.id,
            choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
            amended_value=None,
            actor="user:alice",
            **await reviewed_anchor_kwargs(sessions_service, session_id, event.id, event.kind),
        )

    # The execution gate's materializer must see zero pending sites on the
    # resolved head — the exact check /validate's interpretation_review runs.
    assert resolved_state is not None
    head = state_from_record(resolved_state)
    materialized = materialize_state_for_execution(head)
    assert not isinstance(materialized, InterpretationReviewPending), materialized


@pytest.mark.asyncio
async def test_budget_exhaustion_finalize_auto_surfaces_prompt_template(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """HIGH-1: the B-4D-3 budget-exhaustion last-chance finalize ALSO surfaces PT.

    Regression for Task 7 (elspeth-e51216d305). The B-4D-3 budget-exhaustion
    last-chance no-tool finalize in ``_classify_and_budget_turn`` is a SECOND
    no-tool finalize path. Before the fix it called ``_finalize_no_tool_response``
    directly, bypassing both ``_auto_surface_prompt_template_reviews`` and the
    fail-closed orphan gate. With ``composer_max_composition_turns=1`` the single
    ``set_pipeline`` mutation exhausts the composition budget; the bonus call
    returns plain text (no tool calls) and finalizes via that path. The node has a
    CLEAN prompt (no bare token), so the only pending review must be the
    backend-surfaced PT one.
    """

    composer = _build_composer(tmp_path, sessions_service, max_composition_turns=1)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Budget-exhaustion PT surfacing session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    # Turn 1: a single mutation (set_pipeline) — composition counter 0 -> 1 =
    # exhausted -> B-4D-3 bonus call. Bonus call returns plain text -> the
    # budget-exhaustion no-tool finalize path runs.
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_clean_llm_node_args(),
            ),
            _fake_text_response(_PROSE_ONLY_CORRECTION),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="summarise each row",
    )

    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt) == 1, "budget-exhaustion finalize must auto-surface the PT review"
    assert pt[0].affected_node_id == "rate_node"
    assert pt[0].tool_call_id.startswith("backend_auto_surface:")
    assert pt[0].llm_draft == "Summarise {{ row.text }} in one sentence."
    assert pt[0].choice is InterpretationChoice.PENDING
    assert pt[0].accepted_value is None
    assert pt[0].resolved_at is None
    assert result.assistant_message.startswith(_PROSE_ONLY_CORRECTION)
    assert result.raw_assistant_content == _PROSE_ONLY_CORRECTION
    assert "prose above contradicts" not in result.assistant_message
    _assert_checkpoint_receipt(result.assistant_message, result.raw_assistant_content, count=1)


@pytest.mark.asyncio
async def test_budget_exhaustion_repeated_synthesized_prose_is_not_same_turn(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """B-4D-3 may repeat persisted bytes on a later, synthesized model turn."""
    composer = _build_composer(tmp_path, sessions_service, max_composition_turns=1)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Repeated synthesized prose session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    prose = "I prepared the pipeline for review."
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_clean_llm_node_args(),
                content=prose,
            ),
            _fake_text_response(prose),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="summarise each row",
    )

    assert len(llm.messages) == 2
    assert result.persisted_assistant_content == prose
    assert result.raw_assistant_content == prose
    assert result.assistant_message.startswith(prose)
    assert result.assistant_message != prose
    assert result.persisted_assistant_matches_terminal_model_turn is False


@pytest.mark.asyncio
async def test_budget_exhaustion_finalize_fails_closed_on_bare_token_orphan(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """HIGH-1: the budget-exhaustion finalize ALSO runs the fail-closed orphan gate.

    A genuine bare ``{{interpretation:cool}}`` vague-term token with no pending
    event must fail closed on the budget-exhaustion path exactly as it does on the
    ``_try_terminate_no_tools`` path — not finalize runnable-pending with no card.
    """

    composer = _build_composer(tmp_path, sessions_service, max_composition_turns=1)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Budget-exhaustion orphan session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_text_response("Done — the pipeline is ready."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # The vague_term "cool" review was never staged: a genuine orphan. The
    # budget-exhaustion finalize must fail closed (NOT finalize runnable).
    preflight = result.runtime_preflight
    assert preflight is not None
    assert preflight.is_valid is False
    assert preflight.readiness.execution_ready is False
    assert {blocker.code for blocker in preflight.readiness.blockers} == {"interpretation_review_orphaned"}


@pytest.mark.asyncio
async def test_auto_surface_re_surfaces_after_prompt_edit_not_bricked(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The canonical writer re-surfaces PT after a multi-turn prompt edit.

    Turn 1 surfaces event E_A for skeleton A. Turn 2 edits the node prompt to B
    and re-stages the PT requirement. The second auto-surface delegates to the
    transactional writer, which abandons E_A and creates the fresh, resolvable
    E_B instead of letting a stale card linger.
    """

    composer = _build_composer(tmp_path, sessions_service)
    state_a = _state_with_prompt_template_review_node()  # prompt == "Read {{ row.html }} and return JSON."
    session_id, state_id_a = await _seed_session_and_state(sessions_service, state=state_a)

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state_a,
            session_id=str(session_id),
            current_state_id=str(state_id_a),
            session_operation_context=_compose_ctx,
        )
    events_a = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt_a = [e for e in events_a if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_a) == 1
    assert pt_a[0].llm_draft == "Read {{ row.html }} and return JSON."

    # Turn 2: edit the prompt to B and re-stage the PT requirement against it.
    prompt_b = "Classify {{ row.html }} and return a label."
    node_a = state_a.nodes[0]
    new_options = dict(node_a.options)
    new_options["prompt_template"] = prompt_b
    new_options[INTERPRETATION_REQUIREMENTS_KEY] = [
        {
            "id": "prompt_template_review",
            "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
            "user_term": "llm_prompt_template:rate_node",
            "status": "pending",
            "draft": prompt_b,
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
    ]
    node_b = NodeSpec(
        id=node_a.id,
        node_type=node_a.node_type,
        plugin=node_a.plugin,
        input=node_a.input,
        on_success=node_a.on_success,
        on_error=node_a.on_error,
        options=new_options,
        condition=node_a.condition,
        routes=node_a.routes,
        fork_to=node_a.fork_to,
        branches=node_a.branches,
        policy=node_a.policy,
        merge=node_a.merge,
    )
    state_b = CompositionState(
        sources=state_a.sources,
        nodes=(node_b,),
        edges=state_a.edges,
        outputs=state_a.outputs,
        metadata=state_a.metadata,
        version=2,
    )
    state_dict_b = state_b.to_dict()
    record_b = await sessions_service.save_composition_state(
        session_id,
        CompositionStateData(
            nodes=state_dict_b["nodes"],
            sources=state_dict_b["sources"],
            metadata_=state_dict_b["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state_b,
            session_id=str(session_id),
            current_state_id=str(record_b.id),
            session_operation_context=_compose_ctx,
        )

    events_b = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt_b = [e for e in events_b if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_b) == 1
    assert pt_b[0].llm_draft == prompt_b
    all_events = await sessions_service.list_interpretation_events(session_id, status="all")
    by_id = {event.id: event for event in all_events}
    assert by_id[pt_a[0].id].choice is InterpretationChoice.SUPERSEDED


@pytest.mark.asyncio
async def test_prompt_auto_surfacer_delegates_same_text_changed_skeleton_to_writer(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The writer, not draft-only surfacer dedup, owns reviewed-content identity."""
    composer = _build_composer(tmp_path, sessions_service)
    prompt = "Classify {{ row.html }} and return JSON."

    def _state_with_parts(parts: list[dict[str, str]]) -> CompositionState:
        state = _state_with_prompt_template_review_node()
        node = state.nodes[0]
        options = dict(node.options)
        options["prompt_template"] = prompt
        options[PROMPT_TEMPLATE_PARTS_KEY] = parts
        options[INTERPRETATION_REQUIREMENTS_KEY] = [
            {
                "id": "prompt_template_review",
                "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                "user_term": "llm_prompt_template:rate_node",
                "status": "pending",
                "draft": prompt,
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            }
        ]
        return CompositionState(
            sources=state.sources,
            nodes=(
                NodeSpec(
                    id=node.id,
                    node_type=node.node_type,
                    plugin=node.plugin,
                    input=node.input,
                    on_success=node.on_success,
                    on_error=node.on_error,
                    options=options,
                    condition=node.condition,
                    routes=node.routes,
                    fork_to=node.fork_to,
                    branches=node.branches,
                    policy=node.policy,
                    merge=node.merge,
                ),
            ),
            edges=state.edges,
            outputs=state.outputs,
            metadata=state.metadata,
            version=state.version,
        )

    state_a = _state_with_parts([{"kind": "text", "text": prompt}])
    session_id, state_a_id = await _seed_session_and_state(sessions_service, state=state_a)
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state_a,
            session_id=str(session_id),
            current_state_id=str(state_a_id),
            session_operation_context=_compose_ctx,
        )
    [event_a] = await sessions_service.list_interpretation_events(session_id, status="pending")

    split_at = len(prompt) // 2
    state_b = _state_with_parts(
        [
            {"kind": "text", "text": prompt[:split_at]},
            {"kind": "text", "text": prompt[split_at:]},
        ]
    )
    state_b_dict = state_b.to_dict()
    state_b_record = await sessions_service.save_composition_state(
        session_id,
        CompositionStateData(
            nodes=state_b_dict["nodes"],
            sources=state_b_dict["sources"],
            metadata_=state_b_dict["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
            state_b,
            session_id=str(session_id),
            current_state_id=str(state_b_record.id),
            session_operation_context=_compose_ctx,
        )

    all_events = await sessions_service.list_interpretation_events(session_id, status="all")
    by_id = {event.id: event for event in all_events}
    assert by_id[event_a.id].choice is InterpretationChoice.SUPERSEDED
    pending = [event for event in all_events if event.choice is InterpretationChoice.PENDING]
    assert len(pending) == 1
    assert pending[0].id != event_a.id
    assert pending[0].composition_state_id == state_b_record.id


@pytest.mark.asyncio
async def test_kind_general_auto_surfacer_delegates_same_text_changed_artifact_to_writer(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A changed pipeline artifact with the same prose supersedes its old card."""
    composer = _build_composer(tmp_path, sessions_service)
    draft = "Approve the configured web scraping identity."

    def _state(scraping_reason: str) -> CompositionState:
        return CompositionState(
            source=None,
            nodes=(
                NodeSpec(
                    id="fetch_pages",
                    node_type="transform",
                    plugin="web_scrape",
                    input="rows",
                    on_success="out",
                    on_error="discard",
                    options={
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "content_fingerprint",
                        "http": {
                            "abuse_contact": "review@example.com",
                            "scraping_reason": scraping_reason,
                            "allowed_hosts": "public_only",
                        },
                        INTERPRETATION_REQUIREMENTS_KEY: [
                            {
                                "id": "web_scrape_http_identity:fetch_pages",
                                "kind": InterpretationKind.PIPELINE_DECISION.value,
                                "user_term": "web_scrape_http_identity",
                                "status": "pending",
                                "draft": draft,
                                "event_id": None,
                                "accepted_value": None,
                                "accepted_artifact_hash": None,
                                "resolved_prompt_template_hash": None,
                            }
                        ],
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

    state_a = _state("original reason")
    session_id, state_a_id = await _seed_session_and_state(sessions_service, state=state_a)
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state_a,
            session_id=str(session_id),
            current_state_id=str(state_a_id),
            session_operation_context=_compose_ctx,
        )
    [event_a] = await sessions_service.list_interpretation_events(session_id, status="pending")

    state_b = _state("current reason")
    state_b_dict = state_b.to_dict()
    state_b_record = await sessions_service.save_composition_state(
        session_id,
        CompositionStateData(
            nodes=state_b_dict["nodes"],
            sources=state_b_dict["sources"],
            metadata_=state_b_dict["metadata"],
            is_valid=True,
        ),
        provenance="tool_call",
    )
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state_b,
            session_id=str(session_id),
            current_state_id=str(state_b_record.id),
            session_operation_context=_compose_ctx,
        )

    all_events = await sessions_service.list_interpretation_events(session_id, status="all")
    by_id = {event.id: event for event in all_events}
    assert by_id[event_a.id].choice is InterpretationChoice.SUPERSEDED
    pending = [event for event in all_events if event.choice is InterpretationChoice.PENDING]
    assert len(pending) == 1
    assert pending[0].id != event_a.id
    assert pending[0].composition_state_id == state_b_record.id


def test_has_pending_prompt_template_requirement_false_on_duplicate() -> None:
    """LOW-a: the helper returns False when TWO pending PT requirements match.

    Mirrors ``_matching_pending_requirement_index``'s exactly-one multiplicity:
    a duplicate-requirement node must be skipped to the fail-closed orphan gate,
    never surfaced (which would raise an opaque 500 at the writer boundary).
    """

    options = {
        "prompt_template": "Rate {{ row.html }}.",
        INTERPRETATION_REQUIREMENTS_KEY: [
            {
                "id": "prompt_template_review_1",
                "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                "user_term": "llm_prompt_template:rate_node",
                "status": "pending",
                "draft": "Rate {{ row.html }}.",
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            },
            {
                "id": "prompt_template_review_2",
                "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                "user_term": "llm_prompt_template:rate_node",
                "status": "pending",
                "draft": "Rate {{ row.html }}.",
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            },
        ],
    }

    assert (
        _has_pending_prompt_template_requirement(
            options,
            user_term="llm_prompt_template:rate_node",
        )
        is False
    )


def test_has_pending_prompt_template_requirement_rejects_malformed_present_requirements() -> None:
    """Present requirement state is internal composer data, not optional input."""

    options = {
        "prompt_template": "Rate {{ row.html }}.",
        INTERPRETATION_REQUIREMENTS_KEY: [
            {
                "id": "r",
                "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                "status": "pending",
                "user_term": 123,
                "draft": "Rate",
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            }
        ],
    }

    with pytest.raises(InvariantError, match="user_term"):
        _has_pending_prompt_template_requirement(
            options,
            user_term="llm_prompt_template:rate_node",
        )


@pytest.mark.asyncio
async def test_missing_invented_source_review_event_forces_review_tool_retry(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A pending invented-source requirement is incomplete until its event exists."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_source_review()
    session_id, _state_id = await _seed_session_and_state(sessions_service, state=state)

    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )

    assert missing == (("source", "inline_source_url_list", InterpretationKind.INVENTED_SOURCE),)


@pytest.mark.asyncio
async def test_missing_pipeline_decision_review_event_forces_review_tool_retry(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A pending pipeline-decision requirement is incomplete until its event exists."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_pipeline_decision_review()
    session_id, _state_id = await _seed_session_and_state(sessions_service, state=state)

    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )

    assert missing == (("drop_raw_html", "drop_raw_html_fields", InterpretationKind.PIPELINE_DECISION),)


def test_pending_interpretation_repair_message_requires_one_call_per_site() -> None:
    message = _pending_interpretation_review_repair_message(
        (
            ("source", "inline_source_url_list", InterpretationKind.INVENTED_SOURCE),
            ("identify_colours", "llm_prompt_template:identify_colours", InterpretationKind.LLM_PROMPT_TEMPLATE),
            ("drop_html", "drop_raw_html_fields", InterpretationKind.PIPELINE_DECISION),
        ),
        next_turn=1,
    )

    assert "rebind the existing source blob through set_source_from_blob" in message
    assert "After the rebind succeeds, inspect the returned pipeline state" in message
    assert "newly staged invented_source row's current user_term and affected_node_id" in message
    assert "do not request the old listed term or batch that request with the rebind" in message
    assert "one request_interpretation_review tool call per site before stopping" in message
    assert "checking their staging prerequisites" in message
    assert "author exactly the public shell fields kind, user_term, and draft" in message
    assert "status is 'pending'" not in message
    assert PROMPT_SHIELD_USER_TERM not in message


def test_pending_vague_term_repair_message_requires_structured_wiring() -> None:
    message = _pending_interpretation_review_repair_message(
        (("rate_node", "cool", InterpretationKind.VAGUE_TERM),),
        next_turn=1,
    )

    assert "vague_term:rate_node:cool" in message
    assert "prompt_template_parts" in message
    assert '"kind": "interpretation_ref"' in message
    assert "{{interpretation:" not in message


@pytest.mark.asyncio
async def test_unreviewed_raw_html_cleanup_forces_pipeline_decision_staging_retry(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A field_mapper that drops web-scrape raw fields needs a review site."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_unreviewed_raw_html_cleanup()
    session_id, _state_id = await _seed_session_and_state(sessions_service, state=state)

    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )

    assert missing == (("drop_raw_html", "drop_raw_html_fields", InterpretationKind.PIPELINE_DECISION),)


@pytest.mark.asyncio
async def test_pending_interpretation_event_with_duplicate_placeholder_forces_prompt_repair(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A pre-existing pending event is still broken if the live prompt has two replacement sites."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    await sessions_service.create_pending_interpretation_event(
        session_id=session_id,
        composition_state_id=state_id,
        affected_node_id="rate_node",
        tool_call_id="seed_review",
        user_term="cool",
        kind=InterpretationKind.VAGUE_TERM,
        llm_draft="modern, useful, engaging, and clear for the public.",
        model_identifier="anthropic/claude-opus-4-7",
        model_version="2026-05-01",
        provider="anthropic",
        composer_skill_hash="a" * 64,
    )

    duplicate_prompt = (
        "Rate how {{interpretation:cool}} this row is. Use this meaning for {{interpretation:cool}} after the user approves it."
    )
    repaired_prompt = "Rate how {{interpretation:cool}} this row is after the user approves the pending definition."

    def _set_pipeline_args_with_prompt(prompt: str) -> dict[str, Any]:
        args = _set_pipeline_with_pending_interpretation_args()
        args["nodes"][0]["options"]["prompt_template"] = prompt
        return args

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_duplicate_placeholder",
                tool_name="set_pipeline",
                arguments=_set_pipeline_args_with_prompt(duplicate_prompt),
            ),
            _fake_text_response("Done — interpretation review is pending."),
            _fake_response_with_tool_call(
                tool_call_id="call_repair_duplicate_placeholder",
                tool_name="set_pipeline",
                arguments=_set_pipeline_args_with_prompt(repaired_prompt),
            ),
            _fake_text_response("Done — interpretation review is still pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
        message="create a workflow that rates how cool pages are",
    )

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "set_pipeline",
    ]
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len([e for e in events if e.kind is InterpretationKind.VAGUE_TERM]) == 1
    state_record = await sessions_service.get_current_state(session_id)
    assert state_record is not None
    [rate_node] = [node for node in state_record.nodes if node["id"] == "rate_node"]
    assert rate_node["options"]["prompt_template"] == repaired_prompt


@pytest.mark.asyncio
async def test_missing_state_interpretation_review_arg_error_guides_provider_staging_retry(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The provider can use the missing-state error to stage and retry review."""
    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Early review repair session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    class _PrerequisiteAwareLLM(_ScriptedLLM):
        async def __call__(self, messages: list[dict[str, Any]], tools: Any, **kwargs: Any) -> Any:
            if len(self.messages) == 1:
                feedback = [item for item in messages if item["role"] == "tool" and item["tool_call_id"] == "call_too_soon"]
                assert len(feedback) == 1
                assert "composition_state_id" in feedback[0]["content"]
                assert "persisted composition state" in feedback[0]["content"]
                assert "wait for its tool result" in feedback[0]["content"]
            return await super().__call__(messages, tools, **kwargs)

    llm = _PrerequisiteAwareLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_too_soon",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern and useful.",
                },
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern and useful.",
                },
            ),
            _fake_text_response("Done — interpretation review is pending."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert [inv.tool_name for inv in result.tool_invocations] == [
        "request_interpretation_review",
        "set_pipeline",
        "request_interpretation_review",
    ]
    assert [inv.status.value for inv in result.tool_invocations] == [
        "arg_error",
        "success",
        "success",
    ]
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    # The model staged the vague_term review (after the early arg_error retry);
    # the backend also auto-surfaces the node's llm_prompt_template review at
    # finalization (elspeth-e51216d305).
    vague_events = [e for e in events if e.kind is InterpretationKind.VAGUE_TERM]
    assert len(vague_events) == 1
    assert vague_events[0].tool_call_id == "call_review"
    pt_events = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt_events) == 1
    assert pt_events[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_request_interpretation_review_without_persisted_state_returns_arg_error(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """An over-eager request before any state row exists is LLM-correctable,
    not a server crash.

    Fresh sessions legitimately start with ``current_state_id=None``. If the
    model calls ``request_interpretation_review`` before a successful
    state-staging tool has been persisted, the compose loop must return an
    ARG_ERROR instructing it to stage state first instead of raising
    ``RuntimeError``.
    """
    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Early interpretation review session",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_too_soon",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern and useful.",
                },
            ),
            _fake_text_response("I will stage the LLM node first."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
    )

    invocations = result.tool_invocations
    assert len(invocations) == 1
    invocation = invocations[0]
    assert invocation.tool_name == "request_interpretation_review"
    assert invocation.status.value == "arg_error"
    assert invocation.error_class == "ToolArgumentError"
    assert "composition_state_id" in (invocation.error_message or "")

    events = await sessions_service.list_interpretation_events(session_id, status="all")
    assert events == []


@pytest.mark.asyncio
async def test_stale_interpretation_review_conflict_returns_arg_error(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A review invalidated under the service lock is LLM-correctable.

    Direct service tests pin the race itself: the persisted composition head
    can advance after the compose loop validates its in-memory snapshot.  This
    full-loop regression pins the public dispatch boundary: the service's
    typed stale-review conflict must become an audited ARG_ERROR instead of a
    plugin crash that fails the compose request.
    """
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    async def _raise_stale_review_conflict(**_kwargs: Any) -> Any:
        raise InterpretationPlaceholderConsumedError(
            "create_pending_interpretation_event: reviewed content no longer matches the current composition state"
        )

    monkeypatch.setattr(
        sessions_service,
        "create_pending_interpretation_event",
        _raise_stale_review_conflict,
    )
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_stale_review",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing and well-organized.",
                },
            ),
            _fake_text_response("I will rebuild the review from the latest pipeline state."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    assert len(result.tool_invocations) == 1
    invocation = result.tool_invocations[0]
    assert invocation.tool_name == "request_interpretation_review"
    assert invocation.status.value == "arg_error"
    assert invocation.error_class == "ToolArgumentError"
    assert "composition_state_id" in (invocation.error_message or "")
    events = await sessions_service.list_interpretation_events(session_id, status="all")
    assert events == []


# ---------------------------------------------------------------------------
# Test 2 — F-5a startup assert crashes on mid-process disk drift
# ---------------------------------------------------------------------------


def test_f5a_startup_assert_crashes_on_skill_hash_drift(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the on-disk composer skill file changes after the LRU cache
    populates, ``ComposerServiceImpl.__init__`` MUST refuse to start with
    an operator-actionable RuntimeError.

    LRU-cache trap (see advisor note): the cache MUST be primed with
    pristine content BEFORE we mock ``Path.read_text``, otherwise the
    mock seeds the cache with the tampered text and the assert finds
    no mismatch. ``prompts.py`` import-time populates the cache via
    ``load_skill_with_hash`` at module load, so by the time this test
    runs the cache already holds the real on-disk hash.
    """
    # Prime the cache (idempotent — prompts.py already loaded it at import).
    from elspeth.web.composer.skills import load_skill_with_hash

    pristine_text, pristine_hash = load_skill_with_hash("pipeline_composer")
    assert pristine_text  # sanity — non-empty
    assert len(pristine_hash) == 64  # sha256 hex

    # Now mock Path.read_text on the skill file so the assert_skill_hash_unchanged_on_disk
    # call inside __init__ reads tampered content. We target only reads of the
    # specific skill file path; everything else passes through.
    from elspeth.web.composer.skills import _SKILLS_DIR

    target_path = _SKILLS_DIR / "pipeline_composer.md"
    tampered_text = pristine_text + "\n# TAMPERED MARKER\n"
    tampered_hash = hashlib.sha256(tampered_text.encode("utf-8")).hexdigest()
    assert tampered_hash != pristine_hash

    real_read_text = Path.read_text

    def _patched_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == target_path:
            return tampered_text
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _patched_read_text)

    # Build the service — the F-5a assertion in __init__ should fire.
    with pytest.raises(RuntimeError) as excinfo:
        _build_composer(tmp_path, sessions_service)
    msg = str(excinfo.value)
    assert "skill hash mismatch" in msg.lower() or "skill hash drift" in msg.lower()
    # Operator-actionable: the message must mention service restart so an
    # on-call engineer knows what to do without reading the source.
    assert "restart" in msg.lower()
    # The cached and on-disk hashes are both surfaced so the operator
    # can diff against the deployed file.
    assert pristine_hash in msg
    assert tampered_hash in msg


# ---------------------------------------------------------------------------
# Test 3 — F-5c skill_markdown_history INSERT OR IGNORE on first use
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f5c_skill_markdown_history_upsert_idempotent(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """On the first compose-loop entry of a service instance, the composer
    skill markdown is upserted into ``skill_markdown_history`` keyed by
    SHA-256. A second compose() call on the same instance does NOT
    duplicate the row (INSERT OR IGNORE semantics)."""
    composer = _build_composer(tmp_path, sessions_service)
    session_id, state_id = await _seed_session_and_state(sessions_service)
    state = _state_with_llm_node()

    # Pre-condition: empty history table.
    with sessions_service._engine.connect() as conn:
        rows = conn.execute(select(skill_markdown_history_table)).fetchall()
    assert rows == []

    # First compose() — assistant terminates immediately, exercising
    # only the F-5c upsert site at the top of _compose_loop.
    llm = _ScriptedLLM([_fake_text_response("Hello.")])
    await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    with sessions_service._engine.connect() as conn:
        rows = conn.execute(select(skill_markdown_history_table)).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row.hash == hashlib.sha256(row.content.encode("utf-8")).hexdigest()
    assert row.filename == "pipeline_composer.md"
    assert row.content.startswith("#") or row.content  # non-empty markdown
    assert len(row.content) > 100  # the real skill is ~24KB

    # Second compose() — flag should now be set; upsert is skipped and
    # the row count stays at 1. Even if it weren't skipped, INSERT OR
    # IGNORE would prevent duplication.
    llm2 = _ScriptedLLM([_fake_text_response("Hello again.")])
    await composer._run_one_turn_for_test(
        llm=llm2,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    with sessions_service._engine.connect() as conn:
        rows = conn.execute(select(skill_markdown_history_table)).fetchall()
    assert len(rows) == 1  # no duplicate


@pytest.mark.asyncio
async def test_f5c_deployment_overlay_changes_skill_identity_and_exact_archive(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Identity/history must cover the exact deployment-augmented prompt."""
    deployment_text = "# Deployment overlay\n\nUse the audited regional provider mapping.\n"
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "pipeline_composer.md").write_text(deployment_text)

    composer = _build_composer(tmp_path, sessions_service)
    session_id, state_id = await _seed_session_and_state(sessions_service)
    exact_prompt = render_system_prompt(str(tmp_path))
    exact_hash = hashlib.sha256(exact_prompt.encode("utf-8")).hexdigest()

    llm = _ScriptedLLM([_fake_text_response("Hello with deployment policy.")])
    await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=_state_with_llm_node(),
    )

    with sessions_service._engine.connect() as conn:
        rows = conn.execute(select(skill_markdown_history_table)).fetchall()
    assert len(rows) == 1
    assert composer._composer_skill_hash == exact_hash
    assert llm.messages[0][0]["role"] == "system"
    assert llm.messages[0][0]["content"] == exact_prompt
    assert rows[0].hash == exact_hash
    assert rows[0].content == exact_prompt
    assert deployment_text in rows[0].content

    # Rebuild the service at the same data_dir after changing only the overlay.
    # The process-level convenience cache must not pin the new instance to the
    # first deployment's bytes or identity.
    replacement_text = "# Replacement overlay\n\nUse the audited sovereign provider mapping.\n"
    (skills_dir / "pipeline_composer.md").write_text(replacement_text)
    replacement = _build_composer(tmp_path, sessions_service)
    replacement_session_id, replacement_state_id = await _seed_session_and_state(sessions_service)
    replacement_prompt = render_system_prompt(str(tmp_path))
    replacement_hash = hashlib.sha256(replacement_prompt.encode("utf-8")).hexdigest()
    replacement_llm = _ScriptedLLM([_fake_text_response("Hello with replacement policy.")])

    await replacement._run_one_turn_for_test(
        llm=replacement_llm,
        session_id=str(replacement_session_id),
        current_state_id=str(replacement_state_id),
        initial_state=_state_with_llm_node(),
    )

    with sessions_service._engine.connect() as conn:
        archived = {row.hash: row.content for row in conn.execute(select(skill_markdown_history_table)).fetchall()}
    assert replacement_hash != exact_hash
    assert replacement._composer_skill_hash == replacement_hash
    assert replacement_llm.messages[0][0]["content"] == replacement_prompt
    assert archived == {exact_hash: exact_prompt, replacement_hash: replacement_prompt}


# ---------------------------------------------------------------------------
# Test 4 — F-6 rate-cap branch (telemetry + AUTO_INTERPRETED_NO_SURFACES row)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f6_rate_cap_branch_emits_telemetry_and_writes_audit_row(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """When the per-term rate cap fires inside the compose loop, the
    dispatcher MUST (in this order):

    1. Emit the F-15 ``interpretation_rate_cap_exceeded`` telemetry signal
       with ``cap_type='per_term'`` and no tenant identifiers.
    2. Write the AUTO_INTERPRETED_NO_SURFACES audit row via
       ``record_auto_interpreted_no_surfaces_event`` (call ID and LLM
       provenance populated; NULL surface fields; choice=opted_out;
       interpretation_source=auto_interpreted_no_surfaces).
    3. Return the ARG_ERROR to the LLM so the skill's fallback nudge
       triggers (bake the interpretation directly into the prompt
       template).
    """
    composer = _build_composer(tmp_path, sessions_service)
    # Replace the counter on the actual session-tool owner. The composition
    # root supplies an OTel counter, which observed_value cannot inspect.
    telemetry = build_sessions_telemetry()
    composer._session_tools._telemetry = telemetry

    # Multi-node state — the rate cap is keyed on ``user_term``, NOT
    # ``affected_node_id``. Three distinct sites all reference the same
    # vague term ``"cool"``, accumulating the per-term count without
    # triggering the dedup gate (which keys on the tuple
    # ``(kind, user_term, affected_node_id)``).
    state = CompositionState(
        source=None,
        nodes=tuple(_llm_node_spec_with_id(f"rate_node_{i}", term="cool") for i in range(4)),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    session_id, state_id = await _seed_session_and_state(
        sessions_service,
        state=state,
    )

    # Saturate the per-term cap by issuing three successful compose-loop
    # turns with the same ``user_term`` across DISTINCT sites. Each turn =
    # one fake response that calls request_interpretation_review followed
    # by a terminating text response. The per-term cap default is 3 — the
    # 4th call below trips the cap.
    for i in range(3):
        llm = _ScriptedLLM(
            [
                _fake_response_with_tool_call(
                    tool_call_id=f"call_{i}",
                    tool_name="request_interpretation_review",
                    arguments={
                        "affected_node_id": f"rate_node_{i}",
                        "kind": "vague_term",
                        "user_term": "cool",
                        "llm_draft": f"Visually appealing {i}.",
                    },
                ),
                _fake_text_response(f"Surfaced #{i}."),
            ]
        )
        await composer._run_one_turn_for_test(
            llm=llm,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_state=state,
        )

    # Sanity: three PENDING rows exist before the cap is hit.
    pending = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(pending) == 3
    # No telemetry yet — no caps breached.
    assert observed_value(telemetry.interpretation_rate_cap_exceeded_total) == 0

    # The fourth call trips the per-term cap. Uses the 4th distinct site
    # so the dedup gate does not intercept — the per-term count (3 prior
    # rows with user_term="cool") is what fires.
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_capped",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node_3",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "Visually appealing 3.",
                },
            ),
            _fake_text_response("Falling back to baked interpretation."),
        ]
    )
    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    # 1. F-15 telemetry signal was emitted with the right attributes.
    assert observed_value(telemetry.interpretation_rate_cap_exceeded_total) == 1
    # ``calls`` is the test-only attribute on _FakeCounter.
    counter_calls = telemetry.interpretation_rate_cap_exceeded_total.calls  # type: ignore[attr-defined]
    assert len(counter_calls) == 1
    _amount, attrs, _ctx = counter_calls[0]
    assert attrs == {
        "cap_type": "per_term",
    }
    # Explicit tenant/PII guard: no identifiers or prompt content.
    assert "session_id" not in attrs
    assert "run_id" not in attrs
    assert "user_id" not in attrs
    assert "user_term" not in attrs
    assert "llm_draft" not in attrs

    # 2. The AUTO_INTERPRETED_NO_SURFACES audit row exists.
    all_events = await sessions_service.list_interpretation_events(session_id, status="all")
    auto_rows = [e for e in all_events if e.interpretation_source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES]
    assert len(auto_rows) == 1
    auto = auto_rows[0]
    # Row shape per ck_interpretation_events_no_surfaces_shape: surface
    # fields NULL, LLM provenance fields populated, choice = OPTED_OUT.
    assert auto.composition_state_id is None
    assert auto.affected_node_id is None
    assert auto.tool_call_id == "call_capped"
    assert auto.user_term is None
    assert auto.llm_draft is None
    assert auto.kind is InterpretationKind.VAGUE_TERM
    assert auto.choice is InterpretationChoice.OPTED_OUT
    assert auto.model_identifier == "anthropic/claude-opus-4-7"
    assert auto.provider == "anthropic"
    assert auto.composer_skill_hash is not None
    assert len(auto.composer_skill_hash) == 64

    # 3. The LLM-facing tool message carries the ARG_ERROR shape (the
    # compose loop's ``_arg_error_payload``). The fourth turn's tool
    # invocation was recorded with the ARG_ERROR status.
    invocations = result.tool_invocations
    arg_error_invocations = [inv for inv in invocations if inv.status.value == "arg_error"]
    assert len(arg_error_invocations) == 1
    arg_error = arg_error_invocations[0]
    assert arg_error.tool_name == "request_interpretation_review"
    assert arg_error.error_class == "ToolArgumentError"

    # The per-term row count remains at 3 — the rejected call did NOT
    # add a pending row; only the AUTO_INTERPRETED_NO_SURFACES row was
    # written.
    final_pending = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert len(final_pending) == 3


@pytest.mark.asyncio
async def test_rate_capped_invalid_review_site_does_not_write_no_surfaces_row(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Rate-cap audit rows require a valid pending review site first."""

    composer = _build_composer(tmp_path, sessions_service)
    telemetry = build_sessions_telemetry()
    composer._telemetry = telemetry  # type: ignore[attr-defined]

    session_id, state_id = await _seed_session_and_state(sessions_service)
    state = _state_with_llm_node()

    for i in range(3):
        llm = _ScriptedLLM(
            [
                _fake_response_with_tool_call(
                    tool_call_id=f"call_valid_{i}",
                    tool_name="request_interpretation_review",
                    arguments={
                        "affected_node_id": "rate_node",
                        "kind": "vague_term",
                        "user_term": "cool",
                        "llm_draft": f"Draft {i}",
                    },
                ),
                _fake_text_response(f"Surfaced #{i}."),
            ]
        )
        await composer._run_one_turn_for_test(
            llm=llm,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_state=state,
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_invalid_capped",
                tool_name="request_interpretation_review",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "llm_prompt_template",
                    "user_term": "cool",
                    "llm_draft": "Draft 4",
                },
            ),
            _fake_text_response("Invalid review target."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
    )

    assert observed_value(telemetry.interpretation_rate_cap_exceeded_total) == 0
    all_events = await sessions_service.list_interpretation_events(session_id, status="all")
    auto_rows = [event for event in all_events if event.interpretation_source is InterpretationSource.AUTO_INTERPRETED_NO_SURFACES]
    assert auto_rows == []

    arg_error_invocations = [inv for inv in result.tool_invocations if inv.status.value == "arg_error"]
    assert len(arg_error_invocations) == 1
    assert arg_error_invocations[0].tool_name == "request_interpretation_review"
    assert arg_error_invocations[0].error_class == "ToolArgumentError"


# ---------------------------------------------------------------------------
# Test 5 — ToolArgumentError.code parity with telemetry cap_type table
# ---------------------------------------------------------------------------


def test_rate_cap_code_constants_round_trip_to_telemetry_cap_type() -> None:
    """Every ``RATE_CAP_*_CODE`` constant MUST appear in
    ``RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE`` so the dispatcher's
    ``exc.code`` discriminant can always be translated into a telemetry
    ``cap_type`` attribute. Catches "added a new code, forgot to extend
    the mapping" regressions at the module-load boundary."""
    assert RATE_CAP_PER_TERM_CODE in RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE
    assert RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE[RATE_CAP_PER_TERM_CODE] == "per_term"
    assert RATE_CAP_PER_SESSION_DAY_CODE in RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE
    assert RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE[RATE_CAP_PER_SESSION_DAY_CODE] == "per_session_day"


def test_tool_argument_error_code_field_is_frozen_after_construction() -> None:
    """The new ``code`` field is part of ``_FROZEN_ATTRS`` so a later
    layer cannot rewrite the dispatcher discriminant after the exception
    has been constructed at the trust boundary."""
    exc = ToolArgumentError(
        argument="user_term",
        expected="at most 3",
        actual_type="4",
        code=RATE_CAP_PER_TERM_CODE,
    )
    assert exc.code == RATE_CAP_PER_TERM_CODE
    with pytest.raises(AttributeError):
        exc.code = "TAMPERED"  # type: ignore[misc]


def test_semantic_argument_error_retains_its_non_rate_cap_code() -> None:
    """Only an explicit rate-cap code selects the rate-cap path."""
    exc = ToolArgumentError(
        argument="any_arg",
        expected="any expected description",
        actual_type="any actual type",
        code="semantic_rule",
    )
    assert exc.code == "semantic_rule"


# ---------------------------------------------------------------------------
# Task 6 review CRITICAL: the END advisor gate must REACH pipelines whose only
# pending-review site is an auto-surfaceable llm_prompt_template (the canonical
# "use an LLM to rate" case). Pre-fix BOTH end-gate pre-checks used the
# UNFILTERED _missing_pending_interpretation_review_sites, so a still-unsurfaced
# PT site (which the finalize tail auto-surfaces) suppressed the advisor — the
# authoritative gate never fired for any LLM-prompt-template pipeline. The fix
# excludes PT sites from the suppress decision (only GENUINE non-PT orphans
# suppress); the tail's FINAL orphan gate stays unfiltered (fail-closed).
#
# These regressions are NON-VACUOUS: unlike the suites that stub
# _missing_pending_interpretation_review_sites -> (), they drive the REAL
# function over a REAL CompositionState and FIRST prove the masking site exists.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("card_state", ["missing", "pending", "missing-noop"])
async def test_end_advisor_gate_reaches_unsurfaced_prompt_template_pipeline_p2(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    card_state: str,
) -> None:
    """P2 (_try_terminate_no_tools): advisor fires for a PT-only pipeline.

    Half (1): the REAL ``_missing_pending_interpretation_review_sites`` returns a
    NON-EMPTY set containing an ``LLM_PROMPT_TEMPLATE`` site for this state —
    BEFORE the finalize tail auto-surfaces it. This proves the masking condition
    that suppressed the advisor pre-fix is real for this state (without it, half
    (2) would be theater). It MUST be asserted before driving the gate, because
    the tail creates the pending PT event and the same call then returns empty.

    Half (2): with ``_run_advisor_checkpoint`` overridden by an assertable CLEAN
    ``AsyncMock`` (no real Opus call), the END gate is driven and the advisor IS
    awaited; the CLEAN verdict falls through to finalize (``action == "return"``,
    not an advisor-driven ``continue``).

    Pre-fix this test fails: the unfiltered pre-check is non-empty -> advisor
    skipped -> ``await_count == 0``. Post-fix the PT site is filtered out of the
    suppress decision -> advisor runs -> ``await_count >= 1``.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    # Half (1) — the masking site is REAL for this state (and is PT-kind).
    sites = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(state, session_id=str(session_id))
    assert sites, "expected the unsurfaced PT site to be a (real) pending-review orphan pre-fix"
    assert any(site[2] is InterpretationKind.LLM_PROMPT_TEMPLATE for site in sites)

    if card_state == "pending":
        async with acquire_compose_context(sessions_service, session_id) as context:
            await composer._interpretation_surfacing._auto_surface_prompt_template_reviews(
                state, session_id=str(session_id), current_state_id=str(state_id), session_operation_context=context
            )
        assert (
            await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(state, session_id=str(session_id)) == ()
        )
    elif card_state == "missing-noop":
        monkeypatch.setattr(
            composer._interpretation_surfacing,
            "surface_pending_interpretation_reviews",
            AsyncMock(spec=composer._interpretation_surfacing.surface_pending_interpretation_reviews, return_value=None),
        )
    # Isolate terminal qualification from the graph validator, while retaining
    # real fenced sessions, pending events, orphan checks and finalization.
    preflight = _ModeSequencedValidatePipeline([_masked_valid()])
    monkeypatch.setattr(composer._preflight, "runtime_preflight", preflight)

    # Per-instance assertable advisor stub (instance attr wins over the autouse
    # class-level CLEAN stub) so we can assert it was awaited.
    advisor_mock = _AdvisorCheckpointFake(AdvisorCheckpointVerdict(ok=True, blocking=False, findings_text="CLEAN"), publication_admit=True)
    composer._advisor_checkpoint._run_advisor_checkpoint = advisor_mock  # type: ignore[method-assign]

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="rate how cool the pages are",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready."),
            message="rate how cool the pages are",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=0,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=0,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=0,
            session_operation_context=_compose_ctx,
        )

    # Half (2) — the advisor WAS reached (the crux: pre-fix it was suppressed).
    assert advisor_mock.await_count >= 1, "END advisor gate must fire for a PT-only pipeline"
    # CLEAN verdict falls through to finalize; it did NOT advisor-block/continue.
    assert outcome.action == "return"
    from elspeth.web.composer.advisor_decision import AdvisorGatePassed
    from elspeth.web.execution.completion_gates import completion_gate_fingerprint

    if card_state == "pending":
        assert outcome.result.advisor_gate_decision == AdvisorGatePassed(for_graph=completion_gate_fingerprint(state))
        assert is_pending_interpretation_handoff(outcome.result.runtime_preflight)
        assert outcome.result.runtime_preflight.is_valid is False
        assert outcome.result.runtime_preflight.readiness.execution_ready is False
        assert len(await sessions_service.list_interpretation_events(session_id, status="pending")) == 1
        assert isinstance(materialize_state_for_execution(state), InterpretationReviewPending)
    else:
        assert outcome.result.advisor_gate_decision is None
        if card_state == "missing-noop":
            assert not await sessions_service.list_interpretation_events(session_id, status="pending")


@pytest.mark.asyncio
async def test_no_tool_finalizer_auto_surfaces_source_data_contract_without_model_repair(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """A server-computable data-contract card must not consume a model repair turn.

    The graph-derived review has the same frozen-final-state property as the
    prompt-template card: the backend can derive and persist its exact draft.
    Treating it as model-repairable delays the user-action handoff and spends
    the finite repair budget without changing pipeline state.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_source_data_contract(tmp_path / "uploaded.csv")
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    sites = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(state, session_id=str(session_id))
    assert sites == (("source", SOURCE_DATA_CONTRACT_USER_TERM, InterpretationKind.SOURCE_DATA_CONTRACT),)

    advisor_mock = _AdvisorCheckpointFake(AdvisorCheckpointVerdict(ok=True, blocking=False, findings_text="CLEAN"), publication_admit=True)
    composer._advisor_checkpoint._run_advisor_checkpoint = advisor_mock  # type: ignore[method-assign]

    llm_messages: list[ComposerMessage] = []
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="Select the colour column.",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready for review."),
            message="Select the colour column.",
            llm_messages=llm_messages,
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=0,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=0,
            session_operation_context=_compose_ctx,
        )

    assert outcome.action == "return"
    assert llm_messages == []
    assert advisor_mock.await_count >= 1
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    contracts = [event for event in events if event.kind is InterpretationKind.SOURCE_DATA_CONTRACT]
    assert len(contracts) == 1
    assert contracts[0].affected_node_id == "source"
    assert contracts[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_advisor_final_flag_terminal_return_surfaces_source_data_contract(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Advisor-blocked P2 still persists the server-computable data-contract card."""

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_source_data_contract(tmp_path / "uploaded.csv")
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    composer._advisor_checkpoint._run_advisor_checkpoint = _AdvisorCheckpointFake(  # type: ignore[method-assign]
        AdvisorCheckpointVerdict(ok=True, blocking=True, findings_text="FLAGGED: review the source contract")
    )

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="Select the colour column.",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready for review."),
            message="Select the colour column.",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=2,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=composer._settings.composer_advisor_checkpoint_max_passes - 1,
            session_operation_context=_compose_ctx,
        )

    assert outcome.action == "return"
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    contracts = [event for event in events if event.kind is InterpretationKind.SOURCE_DATA_CONTRACT]
    assert len(contracts) == 1
    assert contracts[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_end_advisor_gate_reaches_prompt_template_pipeline_p5_budget_exhaustion(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """P5 (_classify_and_budget_turn budget-exhaustion last-chance finalize).

    Same masking + same fix as P2, but on the DISTINCT P5 code site. The session
    starts from a REAL ``_state_with_prompt_template_review_node`` (an LLM node
    with an unsurfaced PT requirement and NO ``model`` — so no genuine
    ``llm_model_choice`` orphan: the ONLY orphaned pre-check site is the
    auto-surfaceable PT one). With ``max_composition_turns=1`` a single
    ``set_metadata`` mutation exhausts the composition budget; the bonus call
    returns plain text and finalizes through the P5 pre-check. We use
    ``set_metadata`` (not ``set_pipeline``) so the existing PT node is not
    re-canonicalized — a model-less LLM node cannot survive ``set_pipeline``
    canonicalization, and a model-bearing one would re-introduce the
    ``llm_model_choice`` orphan that legitimately suppresses the advisor.

    Starting from a NON-empty state means the empty->non-empty early pass does
    NOT fire, so the only advisor call possible is the END gate — but we still
    discriminate on ``phase == "end"`` for robustness. Pre-fix the unfiltered PT
    site suppressed this pre-check (no ``end`` call); post-fix it is filtered and
    the advisor is awaited.
    """

    composer = _build_composer(tmp_path, sessions_service, max_composition_turns=1)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    # Half (1) — the masking site is REAL for this state (and is PT-kind), with
    # no genuine non-PT orphan to legitimately suppress the advisor.
    sites = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(state, session_id=str(session_id))
    assert sites, "expected the unsurfaced PT site to be a (real) pending-review orphan pre-fix"
    assert all(site[2] is InterpretationKind.LLM_PROMPT_TEMPLATE for site in sites)

    advisor_mock = _AdvisorCheckpointFake(AdvisorCheckpointVerdict(ok=True, blocking=False, findings_text="CLEAN"), publication_admit=True)
    composer._advisor_checkpoint._run_advisor_checkpoint = advisor_mock  # type: ignore[method-assign]

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_metadata",
                tool_name="set_metadata",
                arguments={"patch": {"name": "Rate pipeline"}},
            ),
            _fake_text_response("Done — the pipeline is ready."),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
        message="give it a name",
    )

    # Half (2) — the P5 END advisor pre-check was reached (pre-fix the unfiltered
    # PT site suppressed it). Discriminate on the END phase for robustness.
    end_calls = [call for call in advisor_mock.await_args_list if call.kwargs.get("phase") == "end"]
    assert end_calls, "P5 budget-exhaustion END advisor gate must fire for a PT pipeline"
    current_state = await sessions_service.get_current_state(session_id)
    assert current_state is not None
    assert result.advisor_gate_decision is None
    assert result.runtime_preflight is not None
    assert is_pending_interpretation_handoff(result.runtime_preflight)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert any(e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE for e in events)


# ---------------------------------------------------------------------------
# Advisor-blocked terminal return must ALSO surface PT (+ run the orphan gate).
#
# The advisor-blocked terminal returns (P2/P5 unavailable or final-FLAG)
# bypass the shared finalize tail that auto-surfaces
# the llm_prompt_template review and runs the unfiltered orphan gate. A tool
# turn that (re-)drafts an LLM node's prompt_template stages a pending PT
# requirement but no pending EVENT; if the END advisor then blocks/is
# unavailable, the persisted max-version state carries a PT *site* with no
# pending *event*. RUN reads that state via get_current_state and
# materialize_state_for_execution raises UnresolvedInterpretationPlaceholderError
# even though the frontend pendingCount (events) is zero. This is the live
# staging asymmetry (3/8 tutorial RUNs failing with HTTP 500).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_advisor_unavailable_terminal_return_surfaces_prompt_template(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """P2 advisor-UNAVAILABLE blocked return must surface the PT review event.

    Reproduces the staging asymmetry: a node with a pending auto-staged
    ``llm_prompt_template`` requirement and NO pending event reaches the END
    advisor gate; the advisor is unavailable (``ok=False``) so the
    ``_try_terminate_no_tools`` blocked return fires. Pre-fix that return
    bypasses the auto-surface + orphan gate, so NO pending PT event exists ->
    pendingCount(events) == 0 while interpretation_sites scan == 1, and a
    later RUN raises ``UnresolvedInterpretationPlaceholderError``. Post-fix the
    blocked return surfaces the resolvable pending event first.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    # Force the blocked-return branch (ok=False == unavailable). Instance attr
    # wins over the autouse class-level CLEAN stub.
    composer._advisor_checkpoint._run_advisor_checkpoint = _AdvisorCheckpointFake(  # type: ignore[method-assign]
        AdvisorCheckpointVerdict(ok=False, blocking=False, findings_text="unavailable")
    )

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="rate how cool the pages are",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready."),
            message="rate how cool the pages are",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=0,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=0,
            session_operation_context=_compose_ctx,
        )

    assert outcome.action == "return"
    assert outcome.result is not None

    # The events-side realignment: exactly one resolvable pending PT event now
    # exists, surfaced by the backend against the frozen final skeleton. (Pre-fix
    # there are ZERO pending events — the assertion below fails for the right
    # reason: the placeholder reached the runnable state with no card.)
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt) == 1
    assert pt[0].affected_node_id == "rate_node"
    assert pt[0].tool_call_id.startswith("backend_auto_surface:")

    # The PT site is now resolvable (a pending event matches it), so the orphan
    # gate sees no orphan for it.
    missing = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(
        state,
        session_id=str(session_id),
    )
    assert all(site[2] is not InterpretationKind.LLM_PROMPT_TEMPLATE for site in missing)

    # GUARD (do NOT weaken execution/service.py:519): the execution materializer
    # scans STRUCTURE, not events; the placeholder is removed only by the BAKE
    # when the user resolves the card. So the state still materializes-as-pending
    # right after the turn. The fix re-aligns the frontend events gate, it does
    # NOT auto-resolve the review.
    from elspeth.web.interpretation_state import (
        InterpretationReviewPending,
        materialize_state_for_execution,
    )

    materialized = materialize_state_for_execution(state)
    assert isinstance(materialized, InterpretationReviewPending)


@pytest.mark.asyncio
async def test_advisor_final_flag_terminal_return_surfaces_prompt_template(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """P2 final-FLAG (blocking on last pass) return surfaces PT.

    Variant of the unavailable case: the advisor FLAGS the pipeline
    (``blocking=True``) on the last budgeted pass, driving the
    ``reason="flagged_final_pass"`` return. That return must also surface the
    resolvable pending PT event so the persisted runnable state is resolvable.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    composer._advisor_checkpoint._run_advisor_checkpoint = _AdvisorCheckpointFake(  # type: ignore[method-assign]
        AdvisorCheckpointVerdict(ok=True, blocking=True, findings_text="FLAGGED: review the prompt")
    )

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="rate how cool the pages are",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready."),
            message="rate how cool the pages are",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            repair_turns_used=0,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            # Force last-pass so (used + 1) >= max_passes -> the final-FLAG return.
            advisor_checkpoint_passes_used=composer._settings.composer_advisor_checkpoint_max_passes - 1,
            session_operation_context=_compose_ctx,
        )

    assert outcome.action == "return"
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt) == 1
    assert pt[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_p5_budget_exhaustion_advisor_blocked_return_surfaces_prompt_template(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """P5 budget-exhaustion advisor-blocked terminal return surfaces PT.

    The THIRD blocked-return site lives in ``_classify_and_budget_turn`` (the
    B-4D-3 budget-exhaustion last-chance finalize). With
    ``max_composition_turns=1`` the single ``set_pipeline`` mutation exhausts the
    composition budget; the bonus call returns no tool calls, and the END advisor
    gate is forced UNAVAILABLE (``ok=False``) so the P5 blocked return fires
    instead of falling through to the shared finalize tail. Pre-fix that return
    bypasses auto-surface -> zero pending events for the staged PT requirement
    (the eventless-placeholder asymmetry); post-fix it surfaces the resolvable
    event. Threading uses ``persist.current_state_id`` (the mutation persisted
    before classify), exercising the P5-specific plumbing the P2 tests do not.
    """

    composer = _build_composer(tmp_path, sessions_service, max_composition_turns=1)
    state = _state_with_prompt_template_review_node()  # model-less PT node: PT is the ONLY orphan site
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    # Pre-condition: PT is the only orphaned pre-check site (no genuine non-PT
    # orphan that would legitimately suppress the END advisor), so genuine_orphans
    # is empty and the P5 END gate fires (see the CLEAN counterpart
    # test_end_advisor_gate_reaches_prompt_template_pipeline_p5_budget_exhaustion).
    sites = await composer._interpretation_surfacing._missing_pending_interpretation_review_sites(state, session_id=str(session_id))
    assert sites and all(site[2] is InterpretationKind.LLM_PROMPT_TEMPLATE for site in sites)

    # Force the P5 blocked-return branch (ok=False == unavailable -> fail closed).
    advisor_mock = _AdvisorCheckpointFake(AdvisorCheckpointVerdict(ok=False, blocking=False, findings_text="unavailable"))
    composer._advisor_checkpoint._run_advisor_checkpoint = advisor_mock  # type: ignore[method-assign]

    # set_metadata (not set_pipeline) so the model-less PT node is not
    # re-canonicalized; the single mutation exhausts max_composition_turns=1 ->
    # the B-4D-3 bonus call returns plain text -> the P5 finalize pre-check runs.
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_metadata",
                tool_name="set_metadata",
                arguments={"patch": {"name": "Rate pipeline"}},
            ),
            _fake_text_response("Done — the pipeline is ready."),
        ]
    )

    await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=str(state_id),
        initial_state=state,
        message="give it a name",
    )

    # The P5 END advisor gate fired and returned the blocked path; the fix runs
    # the surface+gate pair on that blocked return, so the PT event is surfaced.
    end_calls = [call for call in advisor_mock.await_args_list if call.kwargs.get("phase") == "end"]
    assert end_calls, "P5 budget-exhaustion END advisor gate must fire for a PT pipeline"
    events = await sessions_service.list_interpretation_events(session_id, status="pending")
    pt = [e for e in events if e.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(pt) == 1, "P5 advisor-blocked finalize must auto-surface the PT review"
    assert pt[0].affected_node_id == "rate_node"
    assert pt[0].tool_call_id.startswith("backend_auto_surface:")


@pytest.mark.asyncio
async def test_advisor_blocked_terminal_return_still_fails_closed_on_bare_token_orphan(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """Guard: a GENUINE (non-PT) orphan stays fail-closed at the no-tool finalize.

    A bare ``{{interpretation:cool}}`` vague-term token with no pending event is
    a case-a orphan that auto-surface skips (no PT requirement). With the repair
    budget exhausted, ``genuine_orphans`` is non-empty so the END advisor gate is
    SKIPPED and control falls through to the CLEAN tail's UNFILTERED orphan gate
    (NOT the advisor-blocked return). The turn must fail closed there exactly as
    before this fix — the shared ``_surface_pt_and_gate_orphans_or_none`` helper
    preserves the case-a fail-closed behaviour (surface no-ops, unfiltered gate
    blocks). Pins that the DRY refactor did not regress genuine orphans.
    """

    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_llm_node()  # bare {{interpretation:cool}}, no PT requirement, no event
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    composer._advisor_checkpoint._run_advisor_checkpoint = _AdvisorCheckpointFake(  # type: ignore[method-assign]
        AdvisorCheckpointVerdict(ok=False, blocking=False, findings_text="unavailable")
    )

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        outcome = await composer._completion._try_terminate_no_tools(
            turn_evidence=TurnEvidence(
                session_id=str(session_id),
                session_operation_context=_compose_ctx,
                request_id="interpretation-terminal-test",
                request="rate how cool the pages are",
                initial_state_id=str(state_id),
                initial_state=state,
            ),
            assistant_message=_AdmittedAssistantMessage(content="Done — the pipeline is ready."),
            message="rate how cool the pages are",
            llm_messages=[],
            state=state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            initial_version=1,
            user_id="alice",
            last_runtime_preflight=None,
            runtime_preflight_cache=composer._preflight.new_cache(),
            session_scope=str(session_id),
            mutation_success_seen=True,
            recorder=BufferingRecorder(),
            progress=None,
            # Exhaust the repair budget so the model-repairable vague-term branch is
            # skipped and control reaches the advisor gate + the orphan gate (the
            # blocked-return path under test).
            repair_turns_used=2,
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            advisor_checkpoint_passes_used=0,
            session_operation_context=_compose_ctx,
        )

    assert outcome.action == "return"
    assert outcome.result is not None
    preflight = outcome.result.runtime_preflight
    assert preflight is not None
    assert preflight.is_valid is False
    assert preflight.readiness.execution_ready is False
    assert {blocker.code for blocker in preflight.readiness.blockers} == {"interpretation_review_orphaned"}


@pytest.mark.asyncio
async def test_stranded_prompt_template_requirements_surface_via_backstop(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """elspeth-03f5728c33: a compose that dies after persisting its mutating turn
    (deferred cancellation, convergence timeout, plugin crash) never reaches the
    finalize surfacer, leaving pending ``llm_prompt_template`` requirements with
    ZERO events — /validate blocks while the review list renders empty. The
    /validate backstop repairs the debt: ``surface_pending_interpretation_reviews``
    in ``only_missing_evidence`` mode over the persisted head creates the missing
    pending event, resolution unwedges the session, and re-running the pass
    neither duplicates a live card nor resurrects resolved evidence."""

    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)

    # The strand: a persisted state carrying a pending PT requirement, no events.
    assert await sessions_service.list_interpretation_events(session_id, status="all") == []

    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            only_missing_evidence=True,
            session_operation_context=_compose_ctx,
        )
    pending = await sessions_service.list_interpretation_events(session_id, status="pending")
    assert [event.kind for event in pending] == [InterpretationKind.LLM_PROMPT_TEMPLATE]

    # Idempotent while the card is live: a second validate adds nothing.
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            only_missing_evidence=True,
            session_operation_context=_compose_ctx,
        )
    assert len(await sessions_service.list_interpretation_events(session_id, status="all")) == 1

    _, resolved_state = await sessions_service.resolve_interpretation_event(
        session_id=session_id,
        event_id=pending[0].id,
        choice=InterpretationChoice.ACCEPTED_AS_DRAFTED,
        amended_value=None,
        actor="user:alice",
        reviewed_anchor=await reviewed_anchor_for(sessions_service, session_id, pending[0].id),
    )

    # Repair mode honours evidence in ANY status: no resurrection after resolve.
    async with acquire_compose_context(sessions_service, session_id) as _compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            only_missing_evidence=True,
            session_operation_context=_compose_ctx,
        )
    assert await sessions_service.list_interpretation_events(session_id, status="pending") == []

    head = state_from_record(resolved_state)
    materialized = materialize_state_for_execution(head)
    assert not isinstance(materialized, InterpretationReviewPending), materialized


@pytest.mark.asyncio
async def test_repair_pass_with_nothing_to_repair_acquires_no_writer_lease(
    tmp_path: Path,
    engine,
    sessions_service: SessionServiceImpl,
) -> None:
    """elspeth-86866d4b92: the /validate repair pass runs under the route's
    shareable BLOB_READ admission. When it finds debt it must escalate to its
    own COMPOSE lease for the write (the interpretation writer refuses a read
    admission), but the common page load — every site already carrying
    evidence — must take NO lease at all, or a live compose elsewhere would turn
    every validate into a 409. The recording authority sees every acquire, so
    ``calls == []`` is the direct zero-acquisition pin; an unconditional
    escalation records an ``acquire`` here and fails."""
    from tests.helpers.session_fences import RecordingSessionOperationAuthority, make_blob_read_context

    # Seed through the REAL authority: the one site on this state gets its evidence row.
    composer = _build_composer(tmp_path, sessions_service)
    state = _state_with_prompt_template_review_node()
    session_id, state_id = await _seed_session_and_state(sessions_service, state=state)
    async with acquire_compose_context(sessions_service, session_id) as compose_ctx:
        await composer._interpretation_surfacing.surface_pending_interpretation_reviews(
            state,
            session_id=str(session_id),
            current_state_id=str(state_id),
            only_missing_evidence=True,
            session_operation_context=compose_ctx,
        )
    assert len(await sessions_service.list_interpretation_events(session_id, status="all")) == 1

    # The route's shape: a BLOB_READ admission over a service whose authority records every call.
    authority = RecordingSessionOperationAuthority()
    reading_service = FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.sessions.reading"),
        session_operation_authority=authority,
    )
    await _build_composer(tmp_path, reading_service)._interpretation_surfacing.surface_pending_interpretation_reviews(
        state,
        session_id=str(session_id),
        current_state_id=str(state_id),
        only_missing_evidence=True,
        session_operation_context=make_blob_read_context(session_id),
    )

    assert authority.calls == []
    assert len(await sessions_service.list_interpretation_events(session_id, status="all")) == 1


# ---------------------------------------------------------------------------
# elspeth-d581b3da7f — which mechanism duplicates the planner's turn text?
# ---------------------------------------------------------------------------


_REVIEW_TURN_PROSE = "Surfacing the review card now."
# Distinctive final prose must come from the reply-only provider call.
_FINAL_REPLY_PROSE = "A fork suits independent personas; distinct answer columns preserve both results."


@pytest.mark.asyncio
@pytest.mark.parametrize("narration", [_REVIEW_TURN_PROSE, None])
async def test_review_handoff_generates_fresh_reply_after_persisted_narration(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    narration: str | None,
) -> None:
    """A staged review gets a fresh visible answer without repeating tool narration."""
    from elspeth.web.composer.progress import ComposerProgressRegistry
    from elspeth.web.composer.protocol import ComposerResult
    from elspeth.web.sessions.models import chat_messages_table
    from elspeth.web.sessions.routes._helpers import composer_turn_end_assistant_row

    composer = _build_composer(tmp_path, sessions_service)
    completed_results: list[ComposerResult] = []
    original_loop = composer._compose_loop
    progress_registry = ComposerProgressRegistry()
    progress_sink = progress_registry.bind_request(session_id="reply-progress", request_id="request-1", user_id="alice")

    async def capture_result(*args: Any, **kwargs: Any) -> ComposerResult:
        kwargs["progress"] = progress_sink
        completed = await original_loop(*args, **kwargs)
        completed_results.append(completed)
        return completed

    monkeypatch.setattr(composer, "_compose_loop", capture_result)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Review handoff duplication mechanism",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content=narration,
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
            _fake_text_response(_FINAL_REPLY_PROSE),
        ]
    )

    async def observed_llm(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider_custody: object | None = None,
        credential_state: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> Any:
        if {tool["function"]["name"] for tool in tools} == {"handoff_to_user", "restore_parked_graph"}:
            snapshot = await progress_registry.get_latest("reply-progress")
            assert snapshot.phase == "calling_model"
            assert "reply" in snapshot.headline
        return await llm(messages, tools, prompt_guard_evidence=prompt_guard_evidence)

    result = await composer._run_one_turn_for_test(
        llm=observed_llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # Instrument guard: without reaching the staged-handoff branch the rest
    # would pass vacuously.
    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]

    # Two authoring calls and exactly one reply-only call.
    assert len(llm.messages) == 3
    assert _FINAL_REPLY_PROSE in result.assistant_message
    assert {tool["function"]["name"] for tool in llm.tools[-1]} == {"handoff_to_user", "restore_parked_graph"}
    assert llm.tools[0]

    # Tool narration remains recorded once, distinct from the fresh reply.
    with sessions_service._engine.begin() as conn:
        assistant_rows = [
            row
            for row in conn.execute(chat_messages_table.select().order_by(chat_messages_table.c.sequence_no)).mappings().all()
            if row["role"] == "assistant"
        ]

    # The compose loop already committed the model's prose for this turn, with
    # the tool_calls envelope that produced the review card.
    carrying_prose = [row for row in assistant_rows if row["content"] == _REVIEW_TURN_PROSE]
    assert len(carrying_prose) == (1 if narration else 0), [row["content"] for row in assistant_rows]
    if narration:
        assert carrying_prose[0]["tool_calls"], "the mid-loop row must carry its tool_calls envelope"
        assert carrying_prose[0]["writer_principal"] == "compose_loop"

    # The route receives fresh prose and the canonical backend notice.
    assert result.raw_assistant_content == _FINAL_REPLY_PROSE
    assert result.assistant_message.startswith(_FINAL_REPLY_PROSE)
    assert not result.persisted_assistant_matches_terminal_model_turn
    assert result.assistant_message != _REVIEW_TURN_PROSE
    # Both HTTP routes use this writer. The real loop result must survive
    # its duplicate-narration suppression boundary as a genuine reply.
    assert len(completed_results) == 1
    draft = composer_turn_end_assistant_row(completed_results[0])
    assert draft.raw_content == _FINAL_REPLY_PROSE
    assert draft.content.startswith(_FINAL_REPLY_PROSE)
    assert _REVIEW_TURN_PROSE not in draft.content


@pytest.mark.asyncio
async def test_staged_handoff_threads_the_persisted_row_content_to_the_route(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """The loop must hand the route what it already committed, not just its id.

    elspeth-d581b3da7f. The turn-end writers cannot recognise their own
    re-emission from ``persisted_assistant_message_id`` alone: that id is
    carried across loop iterations while ``_persist_turn_audit`` runs only on
    the tool-dispatch path, so it can point at an earlier row than the one
    ``message`` was rendered from. The content of the committed row is what
    makes the comparison sound, so the loop has to thread it.

    Pins the compose-loop half of the fix; the route half is
    ``test_send_message_does_not_re_emit_the_already_persisted_turn_prose``.
    """
    from elspeth.web.sessions.models import chat_messages_table

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Review handoff threading",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content=_REVIEW_TURN_PROSE,
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    # Instrument guard: without reaching the staged-handoff branch this would
    # pass vacuously.
    assert [inv.tool_name for inv in result.tool_invocations] == [
        "set_pipeline",
        "request_interpretation_review",
    ]

    with sessions_service._engine.begin() as conn:
        assistant_rows = [
            row
            for row in conn.execute(chat_messages_table.select().order_by(chat_messages_table.c.sequence_no)).mappings().all()
            if row["role"] == "assistant"
        ]

    # One row per tool-dispatch iteration: the set_pipeline turn (no prose)
    # then the review turn. The threading must track the LATEST persist, not
    # the first — the set_pipeline row's empty content would make the route's
    # prefix test match anything.
    assert len(assistant_rows) == 2
    assert assistant_rows[0]["content"] == ""

    # The threaded content is the bytes actually committed — the route
    # subtracts exactly these to keep only the backend-authored suffix.
    assert result.persisted_assistant_content == assistant_rows[-1]["content"]
    assert result.persisted_assistant_content == _REVIEW_TURN_PROSE
    assert not result.assistant_message.startswith(result.persisted_assistant_content)
    assert result.persisted_assistant_matches_terminal_model_turn is False


@pytest.mark.asyncio
@pytest.mark.parametrize("with_prior_block", [False, True])
async def test_advisor_repair_staged_handoff_does_not_claim_substituted_row_matches_terminal_turn(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    with_prior_block: bool,
) -> None:
    """A P4 advisor-repair substitution is not the terminal model prose."""
    composer = _build_composer(tmp_path, sessions_service)
    if with_prior_block:
        from elspeth.web.composer.advisor_decision import AdvisorBlockCause, AdvisorSignoffGateFact
        from elspeth.web.execution.completion_gates import CompletionGateFacts, completion_gate_fingerprint

        original_classify = composer._classify_and_budget_turn

        async def classify_with_prior(**kwargs: Any) -> Any:
            kwargs["completion_gates"] = CompletionGateFacts(
                advisor_signoff=AdvisorSignoffGateFact(
                    detail="Previous advisor outage",
                    suggestion=None,
                    note=None,
                    for_graph=completion_gate_fingerprint(kwargs["dispatch"].state),
                    cause=AdvisorBlockCause.UNAVAILABLE,
                )
            )
            return await original_classify(**kwargs)

        monkeypatch.setattr(composer, "_classify_and_budget_turn", classify_with_prior)
    composer._advisor_checkpoint._run_advisor_checkpoint = _AdvisorCheckpointFake(  # type: ignore[method-assign]
        AdvisorCheckpointVerdict(ok=True, blocking=True, findings_text="FLAGGED: review the interpretation before completion")
    )
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Advisor repair staged handoff",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content=_REVIEW_TURN_PROSE,
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert len(llm.messages) == 3
    assert result.persisted_assistant_content == ADVISOR_REPAIR_INTERMEDIATE_PUBLIC_MESSAGE
    assert result.persisted_assistant_content != _REVIEW_TURN_PROSE
    assert result.persisted_assistant_matches_terminal_model_turn is False
    _assert_checkpoint_receipt(result.assistant_message, result.raw_assistant_content)
    if with_prior_block:
        from elspeth.web.composer.advisor_decision import AdvisorBlockCause, AdvisorGateBlocked

        assert isinstance(result.advisor_gate_decision, AdvisorGateBlocked)
        assert result.advisor_gate_decision.fact.cause is AdvisorBlockCause.GRAPH_REJECTED
        assert result.runtime_preflight.readiness.completion_ready is True
        assert any(check.name == "advisor_signoff" and not check.passed for check in result.runtime_preflight.checks)


@pytest.mark.asyncio
async def test_staged_handoff_without_current_persist_keeps_same_turn_identity_false(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
) -> None:
    """P5 cannot mint row identity when the current P4 outcome has no row."""
    from elspeth.web.composer._compose_loop_carriers import _PersistOutcome

    composer = _build_composer(tmp_path, sessions_service)
    session_id = uuid4()
    with sessions_service._engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=str(session_id),
                user_id="alice",
                auth_provider_type="local",
                title="Review handoff without current persist",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    original_persist = composer._persist_turn_audit
    persist_calls = 0

    async def _drop_second_persist(**kwargs: Any) -> _PersistOutcome:
        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == 1:
            return await original_persist(**kwargs)
        return _PersistOutcome(
            current_state_id=kwargs["current_state_id"],
            persisted_assistant_message_id=None,
            persisted_assistant_content=None,
            persisted_tool_call_turn=False,
            persisted_assistant_matches_current_dispatch=False,
            unwind_audit_failed=False,
            failed_turn=None,
            redacted_assistant_tool_calls=(),
            redacted_tool_rows=(),
            audit_outcome=None,
            effect_verification_failure=None,
        )

    composer._persist_turn_audit = _drop_second_persist  # type: ignore[method-assign]
    llm = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content=_REVIEW_TURN_PROSE,
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
        ]
    )

    result = await composer._run_one_turn_for_test(
        llm=llm,
        session_id=str(session_id),
        current_state_id=None,
        message="create a workflow that rates how cool pages are",
    )

    assert persist_calls == 2
    assert result.persisted_assistant_content is None
    assert result.persisted_assistant_matches_terminal_model_turn is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["text", "empty", "tools", "timeout", "api_error", "cancel", "expired"])
async def test_review_reply_is_bounded_audited_and_cannot_dispatch(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    from litellm.exceptions import APIError

    from elspeth.contracts.composer_llm_audit import ComposerLLMCallStatus
    from elspeth.web.composer.audit import BufferingRecorder

    composer = _build_composer(tmp_path, sessions_service)
    session_id = await _seed_bare_session(sessions_service, "Bounded review reply")
    recorded: list[BufferingRecorder] = []
    original_audited_call = composer._provider_gateway._call_llm_with_audit

    async def capture_audit(*args: Any, **kwargs: Any) -> Any:
        recorded.append(kwargs["recorder"])
        return await original_audited_call(*args, **kwargs)

    monkeypatch.setattr(composer._provider_gateway, "_call_llm_with_audit", capture_audit)
    if mode == "expired":
        original_classify = composer._classify_and_budget_turn

        async def expired_classify(**kwargs: Any) -> Any:
            kwargs["deadline"] = asyncio.get_running_loop().time() - 1
            return await original_classify(**kwargs)

        monkeypatch.setattr(composer, "_classify_and_budget_turn", expired_classify)

    prefix = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content="Narration must not become the answer.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear for the public.",
                },
            ),
        ]
    )
    reply_calls = 0

    async def reply(
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        provider_custody: object | None = None,
        credential_state: object | None = None,
        prompt_guard_evidence: DetachedPromptGuardEvidence,
    ) -> Any:
        nonlocal reply_calls
        if {tool["function"]["name"] for tool in tools} != {"handoff_to_user", "restore_parked_graph"}:
            return await prefix(messages, tools, prompt_guard_evidence=prompt_guard_evidence)
        reply_calls += 1
        if mode == "timeout":
            raise TimeoutError
        if mode == "api_error":
            raise APIError(status_code=503, message="unavailable", llm_provider="test", model="test")
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "tools":
            return _admit_composer_llm_completion(
                _fake_response_with_tool_call(tool_call_id="forbidden", tool_name="set_pipeline", arguments={})
            )
        return _admit_composer_llm_completion(_fake_text_response("A fork preserves both answers." if mode == "text" else "  "))

    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await composer._run_one_turn_for_test(llm=reply, session_id=str(session_id), message="Should we use a fork?")
    else:
        result = await composer._run_one_turn_for_test(llm=reply, session_id=str(session_id), message="Should we use a fork?")
        if mode == "text":
            assert result.raw_assistant_content == "A fork preserves both answers."
        else:
            assert result.raw_assistant_content == ""
            assert "final reply is unavailable" in result.assistant_message
        assert [inv.tool_name for inv in result.tool_invocations] == ["set_pipeline", "request_interpretation_review"]
        assert "Narration must not become the answer." not in result.assistant_message
    assert reply_calls == (0 if mode == "expired" else 1)
    recorder = recorded[-1]
    assert len(recorder.llm_calls) == (2 if mode == "expired" else 3)
    if mode != "expired":
        assert recorder.llm_calls[-1].tools_spec_hash is not None
        expected = {
            "text": ComposerLLMCallStatus.SUCCESS,
            "empty": ComposerLLMCallStatus.MALFORMED_RESPONSE,
            "tools": ComposerLLMCallStatus.MALFORMED_RESPONSE,
            "timeout": ComposerLLMCallStatus.TIMEOUT,
            "api_error": ComposerLLMCallStatus.API_ERROR,
            "cancel": ComposerLLMCallStatus.CANCELLED,
        }
        assert recorder.llm_calls[-1].status == expected[mode]


@pytest.mark.asyncio
async def test_review_reply_projects_tool_history_for_installed_bedrock_adapter(
    tmp_path: Path,
    sessions_service: SessionServiceImpl,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy

    import litellm
    from litellm.llms.bedrock.chat.converse_transformation import AmazonConverseConfig

    from elspeth.contracts.hashing import stable_hash
    from elspeth.web.composer import tool_batch
    from tests.fixtures.identities import grant_test_pipeline_user
    from tests.unit.web.composer.test_turn_effects import _page

    composer = _build_composer(tmp_path, sessions_service)
    session_id = await _seed_bare_session(sessions_service, "Portable reply history")
    with sessions_service._engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id="alice")
    model = "anthropic.claude-sonnet-4-6"
    adapter = AmazonConverseConfig()
    monkeypatch.setattr(litellm, "modify_params", False)
    histories: list[list[ComposerMessage]] = []
    reply_wire: list[dict[str, Any]] = []
    inspected_replies: list[str] = []
    original_classify = composer._classify_and_budget_turn
    original_execute = tool_batch.execute_tool
    original_advisor = composer._advisor_checkpoint._run_advisor_checkpoint
    admitted, _content = _page(0, 6)

    def execute_with_page(tool_name, arguments, state, catalog, *args, **kwargs):
        if tool_name == "get_blob_content":
            admit_stand_in(kwargs["admission"])
            return replace(admitted.result, updated_state=state)
        return original_execute(tool_name, arguments, state, catalog, *args, **kwargs)

    async def inspect_reply_evidence(*args, **kwargs):
        if kwargs["phase"] == "end" and reply_wire:
            review = kwargs["publication_review"]
            inspection = json.loads(review.payload_json)["inspection"]
            assert inspection["currently_available"], inspection
            assert inspection["currently_available"][0]["ranges"] == [[0, 6]]
            assert inspection["current_candidate_call"][1] == stable_hash(reply_wire)
            inspected_replies.append(review.binding)
        return await original_advisor(*args, **kwargs)

    async def capture_history(**kwargs: Any) -> Any:
        before = deepcopy(kwargs["llm_messages"])
        histories.append(before)
        outcome = await original_classify(**kwargs)
        assert kwargs["llm_messages"] == before, "reply projection must not rewrite audit/planning history"
        return outcome

    monkeypatch.setattr(composer, "_classify_and_budget_turn", capture_history)
    monkeypatch.setattr(tool_batch, "execute_tool", execute_with_page)
    monkeypatch.setattr(composer._advisor_checkpoint, "_run_advisor_checkpoint", inspect_reply_evidence)
    scripted = _ScriptedLLM(
        [
            _fake_response_with_tool_call(
                tool_call_id="call_page",
                tool_name="get_blob_content",
                content=None,
                arguments={"blob_id": "blob"},
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_set_pipeline",
                tool_name="set_pipeline",
                content=None,
                arguments=_set_pipeline_with_pending_interpretation_args(),
            ),
            _fake_response_with_tool_call(
                tool_call_id="call_review",
                tool_name="request_interpretation_review",
                content="Café\nreview narration.",
                arguments={
                    "affected_node_id": "rate_node",
                    "kind": "vague_term",
                    "user_term": "cool",
                    "llm_draft": "modern, useful, engaging, and clear. Café\nwith a newline.",
                },
            ),
        ]
    )

    async def installed_adapter_completion(**kwargs: Any) -> Any:
        if {tool["function"]["name"] for tool in kwargs["tools"]} != {"handoff_to_user", "restore_parked_graph"}:
            return scripted._responses.pop(0)
        reply_wire.extend(deepcopy(kwargs["messages"]))
        wire = adapter.transform_request(
            model=model,
            messages=deepcopy(kwargs["messages"]),
            optional_params={},
            litellm_params={},
            headers={},
        )
        assert "toolConfig" not in wire
        assert wire["messages"]
        for turn in wire["messages"]:
            for block in turn["content"]:
                assert "toolUse" not in block
                assert "toolResult" not in block
        return _fake_text_response("A fork keeps both persona answers.")

    monkeypatch.setattr(litellm, "acompletion", installed_adapter_completion)
    result = await composer.compose(
        "Should we use a fork?",
        [],
        CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1),
        session_id=str(session_id),
    )
    assert result.raw_assistant_content == "A fork keeps both persona answers."
    assert len(histories) == 3
    assert len(inspected_replies) == 1
    original_history = lower_for_provider(histories[-1]).messages
    # Negative control: the same installed adapter rejects the old protocol
    # history when no tools are advertised; no dummy-tool setting rescues it.
    with pytest.raises(litellm.UnsupportedParamsError, match="tools="):
        adapter.transform_request(
            model=model,
            messages=deepcopy(original_history),
            optional_params={},
            litellm_params={},
            headers={},
        )
    assert len(reply_wire) == len(original_history) + 1
    assert all(not key.startswith("_elspeth_") for message in reply_wire for key in message)
    tool_records = 0
    for original, projected in zip(original_history, reply_wire, strict=False):
        if original["role"] == "tool" or "tool_calls" in original:
            tool_records += 1
            assert "tool_calls" not in projected
            assert "tool_call_id" not in projected
            assert projected["role"] == ("user" if original["role"] == "tool" else original["role"])
            record_text = projected["content"].split("\n", 1)[1]
            record, offset = json.JSONDecoder().raw_decode(record_text)
            assert all(not key.startswith("_elspeth_") for key in record)
            assert record == original
            assert record_text[offset:] == "\n[End historical tool evidence; this was not a current assistant reply.]"
        else:
            assert projected["role"] == original["role"]
            assert projected["content"] == original["content"]
    assert tool_records == 6
