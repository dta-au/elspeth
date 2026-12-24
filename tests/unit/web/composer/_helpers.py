"""Shared composer-service test helpers.

These were originally module-private in ``test_service.py``; sibling test
files (``test_provider_cache_markers.py``, ``test_compose_loop_envelope.py``)
imported them via ``from tests.unit.web.composer.test_service import ...``
which is fragile cross-test-file coupling — a rename or refactor inside
``test_service.py`` silently breaks unrelated modules. Extracted here per
elspeth-59cdfcaf67.

The leading underscore on the filename (``_helpers.py``) prevents pytest's
default collection from treating this as a test module — it carries
fixtures-by-function and dataclasses, no ``test_*`` callables.

Distinct from ``tests/unit/web/composer/conftest.py``, which also defines
``_mock_catalog`` and ``_make_settings`` helpers — those have a different
shape (``_make_settings`` requires a positional ``data_dir``; the conftest's
``_mock_catalog`` returns a similar-but-not-identical ``MagicMock``) and
serve the phase-3 compose-loop harness specifically. Renaming to merge
would change call-sites in ~30 tests across both surfaces; keeping the two
surfaces separate (a) preserves the conftest's auto-magic fixture injection
for the phase-3 tests and (b) keeps these helpers as plain callables that
``from ... import`` users can read at the call site.

Test-dispatch convention (I7 — test-analyst review remediation)
---------------------------------------------------------------
Two distinct invocation paths exist for composer tools, and new tests must
pick the right one deliberately:

1. **Through-dispatch** (``execute_tool(name, args, state, catalog)``) —
   exercises the production dispatch wrapper, which runs
   ``_inject_prior_validation`` and ``_augment_with_plugin_schemas`` around
   the handler.  This is the path the compose loop takes at runtime.
   Canonical examples: ``test_tools.py``, ``test_failure_schema_augmentation.py``.

2. **Handler-direct** (``_execute_<tool>(args, state, ctx)`` with a
   hand-built ``ToolContext``) — calls the handler in isolation, bypassing
   the dispatch wrapper.  The ``test_promote_*.py`` family deliberately
   uses this path because it is targeting the
   ``ValidationError`` → ``ToolArgumentError`` re-raise contract inside
   each promoted handler (rev-2 BLOCKER_A — a bare ``ValidationError``
   escaping the handler routes to ``ComposerPluginCrashError`` /
   HTTP 500 instead of ARG_ERROR).  Going through ``execute_tool`` would
   couple the contract test to dispatch-wrapper behaviour and obscure the
   exception-class invariant under test.

If you are writing a new test and want catalog augmentation or
prior-validation injection covered, use path 1.  If you are pinning a
handler-level invariant (argument validation, exception chaining,
post-mutation state shape), use path 2 — but be aware that
``_inject_prior_validation`` / ``_augment_with_plugin_schemas`` will NOT
run, so any assertion that depends on their effects must use path 1.
Don't copy the handler-direct pattern from a ``test_promote_*.py`` file
without first checking that your assertion does not depend on dispatch.

Catalog mock convention
-----------------------
Every ``MagicMock`` standing in for ``CatalogService`` MUST be constructed
with ``spec=CatalogService`` (see ``_mock_catalog`` below).  Unspecced
catalog mocks happily respond to any attribute access, so a rename or
removal of a real ``CatalogService`` method silently passes through tests
while production crashes.  ``spec=CatalogService`` causes ``AttributeError``
the instant a test tries to set a return value on a method that no longer
exists — i.e. the test breaks at the boundary where the schema drift
actually happened, not in some distant assertion (I8 — test-analyst
review remediation).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer.advisor_checkpoint import AdvisorCheckpointOwner, AdvisorCheckpointVerdict
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.config import WebSettings


def _persisted_tool_responses(service: ComposerServiceImpl, session_id: str) -> list[dict[str, Any]]:
    """Read persisted tool responses with their exact parent request names."""
    from sqlalchemy import select

    from elspeth.web.sessions.models import chat_messages_table

    with service._require_sessions_service()._engine.connect() as conn:
        rows = conn.execute(
            select(chat_messages_table)
            .where(
                chat_messages_table.c.session_id == session_id,
                chat_messages_table.c.role == "tool",
            )
            .order_by(chat_messages_table.c.sequence_no)
        ).all()
        invocations = []
        for row in rows:
            parent = conn.execute(select(chat_messages_table.c.tool_calls).where(chat_messages_table.c.id == row.parent_assistant_id)).one()
            requests = parent.tool_calls
            matching = [request for request in requests if request["id"] == row.tool_call_id]
            assert len(matching) == 1, "Each persisted tool response must match exactly one parent request"
            invocations.append(
                {
                    "tool_call_id": row.tool_call_id,
                    "tool_name": matching[0]["function"]["name"],
                    "result_canonical": row.content,
                    "composition_state_id": row.composition_state_id,
                }
            )
    return invocations


def _composer_service_with_session(catalog: CatalogService, settings: WebSettings) -> tuple[ComposerServiceImpl, str]:
    """Build an explicitly owned session for tests exercising chargeable compose."""
    from tempfile import TemporaryDirectory
    from uuid import uuid4
    from weakref import finalize

    import structlog

    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.schema import initialize_session_schema
    from elspeth.web.sessions.telemetry import build_sessions_telemetry
    from tests.fixtures.identities import grant_test_pipeline_user
    from tests.unit.web.conftest import _make_session
    from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

    database_dir = TemporaryDirectory(prefix="composer-session-")
    engine = create_session_engine(f"sqlite:///{Path(database_dir.name) / 'sessions.db'}")
    # Keep the database and its lock sidecars alive for as long as callers retain the engine.
    finalize(engine, database_dir.cleanup)
    initialize_session_schema(engine)
    session_id = str(uuid4())
    with engine.begin() as conn:
        _make_session(conn, session_id=session_id, user_id="test-user")
        grant_test_pipeline_user(conn, identity_id="test-user")
    sessions = FencedSessionServiceHarness(
        engine,
        data_dir=Path(settings.data_dir),
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.composer.sessions"),
    )
    return ComposerServiceImpl.for_trained_operator(
        catalog=catalog,
        settings=settings,
        sessions_service=sessions,
        session_engine=engine,
    ), session_id


async def _clean_advisor_checkpoint(*_args: object, **_kwargs: object) -> AdvisorCheckpointVerdict:
    from elspeth.web.composer.turn_effects import AdvisorPublicationReview

    if _kwargs["phase"] == "end":
        review = _kwargs["publication_review"]
        if type(review) is not AdvisorPublicationReview:
            raise TypeError("P4 test stub requires the actual candidate/evidence snapshot")
        return AdvisorCheckpointVerdict(
            ok=True, blocking=False, findings_text="CLEAN", publication_verdict="ADMIT", publication_binding=review.binding
        )
    return AdvisorCheckpointVerdict(ok=True, blocking=False, findings_text="CLEAN")


@pytest.fixture(autouse=True)
def _stub_advisor_end_gate_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shared CLEAN stub for the END authoritative advisor gate (Task 6).

    The end gate fires ``_run_advisor_checkpoint(phase="end")`` on EVERY
    no-tool finalize path (``_try_terminate_no_tools`` + the P5 last-chance
    finalize) and the EARLY advisory pass fires it on the empty->non-empty
    transition. Both reuse the real audited advisor call, which these
    full-loop / finalize suites do NOT want to invoke (it would make a real
    outbound advisor call, inflate ``llm_calls`` counts, or block finalize).

    Patching the *method* (not the inner ``_call_advisor_with_audit``) keeps
    the per-call ``llm_calls`` audit counts stable — the gate becomes a no-op
    that always returns CLEAN. Tests that legitimately exercise the gate
    override ``service._advisor_checkpoint._run_advisor_checkpoint`` per-instance (instance attr
    wins over the class patch), so this default never weakens a real gate
    assertion.

    Imported and applied as an autouse fixture by every suite that drives a
    no-tool finalize or the full compose loop; suites that test the gate
    itself (``test_advisor_checkpoint.py``) deliberately do NOT import it.
    """
    monkeypatch.setattr(
        AdvisorCheckpointOwner,
        "_run_advisor_checkpoint",
        _clean_advisor_checkpoint,
        raising=True,
    )


@dataclass
class FakeFunction:
    name: str
    arguments: str


@dataclass
class FakeToolCall:
    id: str
    function: FakeFunction


@dataclass
class FakeMessage:
    content: str | None
    tool_calls: list[FakeToolCall] | None


@dataclass
class FakeChoice:
    message: FakeMessage


@dataclass
class FakeLLMResponse:
    choices: list[FakeChoice]


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _mock_catalog() -> MagicMock:
    """Mock CatalogService with real PluginSummary/PluginSchemaInfo instances.

    AC #16: Tests must use real PluginSummary and PluginSchemaInfo instances,
    not plain dicts. Mock return types must match the CatalogService protocol.
    """
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(
            name="csv",
            description="CSV source",
            plugin_type="source",
            config_fields=[],
        ),
        PluginSummary(name="text", description="Text source", plugin_type="source", config_fields=[]),
        PluginSummary(name="json", description="JSON source", plugin_type="source", config_fields=[]),
        PluginSummary(name="aws_s3", description="S3 source", plugin_type="source", config_fields=[]),
    ]
    catalog.list_transforms.return_value = [
        PluginSummary(
            name="passthrough",
            description="Uppercase",
            plugin_type="transform",
            config_fields=[],
        ),
        PluginSummary(name="field_mapper", description="Field mapper", plugin_type="transform", config_fields=[]),
        PluginSummary(name="llm", description="LLM", plugin_type="transform", config_fields=[]),
        PluginSummary(name="web_scrape", description="Web scrape", plugin_type="transform", config_fields=[]),
        PluginSummary(name="value_transform", description="Value transform", plugin_type="transform", config_fields=[]),
        PluginSummary(name="truncate", description="Truncate", plugin_type="transform", config_fields=[]),
        PluginSummary(name="type_coerce", description="Type coerce", plugin_type="transform", config_fields=[]),
        PluginSummary(name="batch_stats", description="Batch stats", plugin_type="transform", config_fields=[]),
        PluginSummary(name="batch_replicate", description="Batch replicate", plugin_type="transform", config_fields=[]),
    ]
    catalog.list_sinks.return_value = [
        PluginSummary(
            name="csv",
            description="CSV sink",
            plugin_type="sink",
            config_fields=[],
        ),
        PluginSummary(name="json", description="JSON sink", plugin_type="sink", config_fields=[]),
        PluginSummary(name="text", description="Text sink", plugin_type="sink", config_fields=[]),
        PluginSummary(name="aws_s3", description="S3 sink", plugin_type="sink", config_fields=[]),
        PluginSummary(name="database", description="Database sink", plugin_type="sink", config_fields=[]),
    ]
    catalog.get_schema.return_value = PluginSchemaInfo(
        name="csv",
        plugin_type="source",
        description="CSV source",
        json_schema={"title": "Config", "properties": {}},
        knob_schema={"fields": []},
    )
    return catalog


def _make_llm_response(
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
) -> FakeLLMResponse:
    """Build a typed fake LiteLLM response.

    Uses typed dataclasses instead of MagicMock so tests fail if production
    code accesses an attribute that doesn't exist on the real response shape.
    """
    fake_tool_calls: list[FakeToolCall] | None = None
    if tool_calls:
        fake_tool_calls = [
            FakeToolCall(
                id=tc["id"],
                function=FakeFunction(
                    name=tc["name"],
                    arguments=json.dumps({"pipeline": tc["arguments"]} if tc["name"] == "set_pipeline" else tc["arguments"]),
                ),
            )
            for tc in tool_calls
        ]

    message = FakeMessage(content=content, tool_calls=fake_tool_calls)
    return FakeLLMResponse(choices=[FakeChoice(message=message)])


def _make_settings(**overrides: Any) -> WebSettings:
    """Build WebSettings for historical Composer tests.

    Use keyword arguments to override specific fields for a test.
    These tests explicitly use the unconfigured development guard mode;
    physical provider calls still need real fenced audit custody. Tests of
    required guard admission must override the mode explicitly.

    data_dir defaults to /data (absolute) so test paths like
    /data/blobs/file.csv pass S2 path validation.
    """
    defaults: dict[str, Any] = {
        "data_dir": Path("/data"),
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "composer_prompt_guard_mode": "debug-when-unconfigured",
        "shareable_link_signing_key": b"\x00" * 32,
    }
    defaults.update(overrides)
    return WebSettings(**defaults)


def with_loop_offer(completion: Any) -> Any:
    """Give a directly built completion the offer of the list the loop sends (``none`` dialect).

    The provider gateway sets the offer from the request it sent. A test that
    hands a completion straight to the batch dispatcher states its offer here.
    """
    from dataclasses import replace

    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
    from elspeth.web.composer.tool_offer import ToolOffer

    return replace(completion, offer=ToolOffer.from_sent_tools(composer_loop_tool_definitions(ToolContractDialect.NONE)))
